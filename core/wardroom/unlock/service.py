"""What the unlock service does: requests, signatures, the log outside, opening and closing access, and telling people.

Every act that matters is signed with a security key over the act itself (webauthn.py), and is in the log outside
(outlog.py) before it takes effect. The order is always: check, log, write the notices, open, then mail. If the log does not
confirm an entry, or a notice cannot be written, nothing opens; a notice already written then says that it did not.

    request         an administrator asks for one namespace or one thread, 15 minutes to 8 hours (1 hour unless said),
                    with a reason; optionally an export, which has to be named here; optionally a delay of the notice for
                    a legal hold, with a case reference, up to 90 days
    approve         another administrator, who is not the requester and not a member of the namespace, within 24 hours. If
                    somebody concerned (a member, or an administrator) was disabled in the last DISABLED_DAYS, the approval
                    names them and covers that too
    approve-hold    the delay's own approval, by such an administrator, as a second signature
    emergency       one administrator alone, for up to an hour, never with a delay, and not while anybody concerned was
                    disabled lately. Every administrator is alerted at once, whatever their status. Another reviews it within
                    three days; until then there is no further emergency unlock (an index of the database makes that hold)
    renew           a delay goes on for up to another 90 days, asked by one and approved by another, over that very renewal
    view            the requester signs once more to see what was approved, for as long as it is open
    vouch-key       a new security key signs nothing until another administrator's key vouches for it, or for a further key
                    of one's own, one's own key; the first two administrators at set-up excepted. Every registration is
                    announced to every administrator

Members of the namespace are told in Wardroom (a row of `access_notices` in the main database, the only table this service
writes there) and by email, whatever their status, when access opens and, with what was read and how many searches, when it
ends. Names and addresses are those of the moment each person signed. The log says who was told and how.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .. import mail as mail_module
from ..crypto import CryptoError, Keyring
from ..crypto.keyring import PERSONAL
from ..sessions import ABSOLUTE_SECONDS, IDLE_SECONDS, SKEW_SECONDS
from ..upgrade import ADMIN_UNLOCK
from . import webauthn
from .outlog import NotRecorded, Sink
from .store import Store
from .view import PAGE, ScopedView

log = logging.getLogger("wardroom")
MIN_MINUTES, DEFAULT_MINUTES, MAX_MINUTES, EMERGENCY_MINUTES = 15, 60, 480, 60
LAPSE_SECONDS = 24 * 3600
HOLD_DAYS = 90
REVIEW_SECONDS = 3 * 86_400
DRAFT_SECONDS = 600
QUIET_SECONDS = 72 * 3600      # a key vouched for signs nothing for this long after everybody was told of it
DISABLED_DAYS = 14              # somebody concerned disabled within this long: an emergency is refused, an approval has to name them
TICKET_SECONDS = 60
INSTALL, ADMINS = "@install", "@admin"
AGAIN = "set-up-again"         # a fact: which two administrators may register keys as at set-up, until when (`set_up_again`)
SET_UP = "set-up-done"          # a fact: two administrators had keys once. From then on every new key has to be vouched for


class Refused(ValueError):
    """A sentence for the administrator: why nothing was done."""


def stamp(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def hashed(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass
class Place:
    """Where the page is, which every signature is checked against: the unlock service's own origin, not Wardroom's."""
    origin: str
    rp_id: str


# What the connection that writes notices may do in the main database: read, and write access_notices. SQLite cannot give one
# table to one process, so this narrows what this code can do there, not what a process holding the file could.
_READING = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_TRANSACTION}


def _only_notices(action: int, arg1: Any, arg2: Any, dbname: Any, source: Any) -> int:
    if action in _READING or (action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE) and arg1 == "access_notices"):
        return sqlite3.SQLITE_OK
    if (action, arg1) == (sqlite3.SQLITE_INSERT, "wr_changed") and source in ("wr_access_notices_insert", "wr_access_notices_update"):
        return sqlite3.SQLITE_OK           # on an install that keeps its data on a server, the note that this row is to be saved there (saving.py)
    return sqlite3.SQLITE_DENY


class Unlock:
    def __init__(self, db_path: Path, store: Store, ring: Keyring, sink: Sink, place: Place, mailer: mail_module.Mailer | None,
                 public_url: str, clock: Callable[[], float] = time.time):
        self.db_path, self.store, self.ring, self.sink, self.place, self.mailer = db_path, store, ring, sink, place, mailer
        self.public_url, self.clock = public_url, clock
        self._views: dict[str, ScopedView] = {}
        self._main, self._file = None, None
        version = self.main.execute("PRAGMA user_version").fetchone()[0]
        if version < ADMIN_UNLOCK or not self._main_one("SELECT 1 FROM sqlite_master WHERE name='access_notices'"):
            raise RuntimeError("The main database is older than this unlock service. Start Wardroom of the same version once, then this.")
        self._sending = asyncio.Lock()
        self._mailing: set[str] = set()
        self.recover()

    def close(self) -> None:
        for v in self._views.values():
            v.close()
        if self._main:
            self._main.close()

    def recover(self) -> None:
        """After a stop in the middle of opening: a request that never reached the log failed, and a notice written for access
        that never opened says so. Only `kind` changes, which needs no key."""
        self.store.run("UPDATE requests SET status='failed' WHERE status='logging'")
        shut = [r["id"] for r in self.store.all("SELECT id FROM requests WHERE status NOT IN ('open','ended')")]
        if shut:
            conn = self._notices_conn()
            try:
                conn.execute(f"UPDATE access_notices SET kind='not opened' WHERE kind IN ('open','emergency') AND grant_id IN ({','.join('?' * len(shut))})", shut)
            finally:
                conn.close()

    # ------------------------------------------------------------------ the main database, read-only
    @property
    def main(self) -> sqlite3.Connection:
        """The database as it is now. Where it is a copy of one on a server, Wardroom may have made it again (saving.py), and whoever kept the
        earlier file open would go by who was an administrator then."""
        try:
            at = self.db_path.stat()
        except FileNotFoundError:
            raise RuntimeError("The main database is not there. Start Wardroom first.") from None
        if self._main is None or (at.st_dev, at.st_ino) != self._file:
            made = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None, check_same_thread=False)
            made.row_factory = sqlite3.Row
            made.execute("PRAGMA busy_timeout=5000")
            made.execute("PRAGMA query_only=ON")
            for view in self._views.values():               # made again, over this file, when next asked for
                view.close()
            self._views.clear()
            if self._main:
                self._main.close()
            self._main, self._file = made, (at.st_dev, at.st_ino)
        return self._main

    def _main_all(self, sql: str, *params: Any) -> list[dict]:
        return [dict(r) for r in self.main.execute(sql, params).fetchall()]

    def _main_one(self, sql: str, *params: Any) -> dict | None:
        row = self.main.execute(sql, params).fetchone()
        return dict(row) if row else None

    def _notices_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=10)
        conn.set_authorizer(_only_notices)
        return conn

    def person(self, user_id: str) -> dict:
        """As the person is now: for what is about to be signed, and kept from then on (`_keep_people`)."""
        row = self._main_one("SELECT name, email FROM users WHERE id=?", user_id) or {}
        return {"id": user_id, "name": row.get("name") or user_id, "email": row.get("email") or ""}

    def _keep_people(self, request_id: str, *user_ids: str) -> None:
        req = self._request(request_id)
        people = json.loads(req["people"])
        for u in user_ids:
            people.setdefault(u, self.person(u))
        self.store.run("UPDATE requests SET people=? WHERE id=?", json.dumps(people, sort_keys=True), request_id)

    def named(self, req: dict, user_id: str | None) -> dict | None:
        """A person as they were when they signed this request (names change, and are read later)."""
        if not user_id:
            return None
        return json.loads(req["people"]).get(user_id) or self.person(user_id)

    def people(self) -> dict:
        """Whom there is to choose from. Names of namespaces are encrypted and not shown: people are, and who is in what."""
        users = self._main_all("SELECT id, name, email, role, status FROM users ORDER BY name")
        spaces = self._main_all("SELECT n.id, n.kind, n.created_at, group_concat(m.user_id) AS members FROM namespaces n "
                                "LEFT JOIN members m ON m.namespace_id=n.id GROUP BY n.id ORDER BY n.kind, n.created_at")
        for s in spaces:
            s["members"] = sorted((s["members"] or "").split(",")) if s["members"] else []
        return {"people": users, "namespaces": spaces}

    def members(self, namespace_id: str) -> list[dict]:
        """Every member, disabled or not: somebody who was disabled to keep them from hearing of it is told all the same."""
        return self._main_all("SELECT u.id, u.name, u.email, u.status FROM members m JOIN users u ON u.id=m.user_id WHERE m.namespace_id=?", namespace_id)

    def admins(self) -> list[dict]:
        return self._main_all("SELECT id, name, email, status FROM users WHERE role='admin'")

    def disabled_lately(self, namespace_id: str, requester: str) -> list[dict]:
        """Who might have been put out of the way, and is disabled now: members of the namespace disabled within DISABLED_DAYS by
        anybody, and administrators whom the requester disabled within that time (people_log). An administrator off-boarded by
        somebody else blocks nothing."""
        since = self.clock() - DISABLED_DAYS * 86_400
        out = {}

        def recent(text: str | None) -> bool:
            try:
                return bool(text) and datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() >= since
            except ValueError:
                return True
        for p in self._main_all("SELECT u.id, u.name, u.email, u.disabled_at FROM users u JOIN members m ON m.user_id=u.id AND m.namespace_id=? "
                                "WHERE u.status='disabled'", namespace_id):
            if recent(p["disabled_at"]):
                out[p["id"]] = p
        for p in self._main_all("SELECT u.id, u.name, u.email, l.at FROM people_log l JOIN users u ON u.id=l.about_id WHERE l.what='disabled' AND l.by_id=? "
                                "AND u.role='admin' AND u.status='disabled'", requester):
            if recent(p["at"]):
                out[p["id"]] = p
        return sorted(({"id": p["id"], "name": p["name"] or p["id"], "email": p["email"] or ""} for p in out.values()), key=lambda p: (p["name"], p["id"]))

    # ------------------------------------------------------------------ this service's own sign-in
    def hand_over(self, ticket: str, nonce: str) -> str:
        """A ticket that Wardroom made for a signed-in administrator (shared.py, /auth/unlock), for a session of this origin. Once only, and
        only in the browser that began the hand-over here (`nonce` is from its cookie)."""
        h = hashed(str(ticket or ""))
        found = self._main_one("SELECT user_id, expires, nonce, session FROM unlock_tickets WHERE hash=?", h)
        if found and (not nonce or hashed(nonce) != found["nonce"]):
            raise PermissionError("That hand-over was begun in another browser. Open the unlock service from Wardroom, in this browser.")
        if not found or found["expires"] < self.clock():
            raise PermissionError("That hand-over from Wardroom is not valid, or more than a minute old. Open the unlock service from Wardroom again.")
        try:
            self.store.run("INSERT INTO tickets_used (hash, at) VALUES (?, ?)", h, self.clock())
        except sqlite3.IntegrityError:
            raise PermissionError("That hand-over from Wardroom was used already. Open the unlock service from Wardroom again.") from None
        user = self._main_one("SELECT id, role FROM users WHERE id=? AND status='active'", found["user_id"])
        if not user or user["role"] != "admin":
            raise PermissionError("Only an administrator can use the unlock service.")
        session = secrets.token_urlsafe(32)
        now = self.clock()
        self.store.run("DELETE FROM sessions WHERE created_at<=? OR last_used_at<=?", now - ABSOLUTE_SECONDS, now - IDLE_SECONDS)
        self.store.run("INSERT INTO sessions (id_hash, user_id, created_at, last_used_at, main_session) VALUES (?, ?, ?, ?, ?)", hashed(session), user["id"],
                       now, now, found["session"])
        return session

    def who(self, session_id: str) -> dict | None:
        """The person whose session of this service this is, if it is good now and they are still active in Wardroom."""
        row = self.store.one("SELECT * FROM sessions WHERE id_hash=?", hashed(session_id or "x"))
        now = self.clock()
        if not row or now - row["created_at"] >= ABSOLUTE_SECONDS or now - row["last_used_at"] >= IDLE_SECONDS or \
                max(row["created_at"], row["last_used_at"]) - now > SKEW_SECONDS:
            return None
        user = self._main_one("SELECT u.id, u.name, u.email, u.role FROM users u JOIN sessions s ON s.user_id=u.id AND s.id_hash=? WHERE u.id=? AND u.status='active'",
                              row["main_session"], row["user_id"])
        if not user:                     # disabled, or signed out of Wardroom (or that session ran out): this one ends with it
            return None
        if now - row["last_used_at"] >= 60:
            self.store.run("UPDATE sessions SET last_used_at=? WHERE id_hash=?", now, row["id_hash"])
        return {"id": user["id"], "name": user["name"] or "", "email": user["email"] or "", "role": user["role"]}

    def sign_out(self, session_id: str) -> None:
        self.store.run("DELETE FROM sessions WHERE id_hash=?", hashed(session_id or "x"))

    # ------------------------------------------------------------------ the log outside
    async def record(self, entry: dict) -> str:
        """Adds an entry to the chain and has the log confirm it, and everything before it that it has not. NotRecorded: it did
        not, and whatever waits for this does not happen. The entry stays in the chain all the same, and goes out first next time."""
        entry = {**entry, "at": stamp(self.clock())}
        async with self._sending:
            mine = self.store.append(webauthn.canonical(entry), self.clock())
            await self._send_pending()
            receipt = self.store.val("SELECT receipt FROM chain WHERE seq=? AND recorded_at IS NOT NULL", mine["seq"])
        if receipt is None:
            raise NotRecorded("the log outside Wardroom did not confirm it")
        return receipt

    async def record_later(self, entry: dict) -> None:
        """For what has happened already and only has to be on record: it goes out now if it can, and before anything new if not."""
        try:
            await self.record(entry)
        except NotRecorded:
            pass

    async def _send_pending(self) -> None:
        for e in self.store.unrecorded():
            try:
                receipt = await self.sink.record(e["seq"], e["prev"], e["hash"], e["body"])
            except NotRecorded as why:
                log.warning("the unlock log did not confirm entry %d: %s", e["seq"], why)
                return
            self.store.recorded(e["seq"], receipt, self.clock())

    async def catch_up(self) -> None:
        async with self._sending:
            await self._send_pending()

    # ------------------------------------------------------------------ security keys
    def keys_of(self, user_id: str, state: str | None = None) -> list[dict]:
        return self.store.all("SELECT credential_id, label, alg, added_at, state, key_hash FROM keys WHERE user_id=? AND state=COALESCE(?, state) ORDER BY added_at, rowid",
                              user_id, state)

    def _admin(self, me: dict | None) -> dict:
        if not me:
            raise PermissionError("Not signed in.")
        if me["role"] != "admin":
            raise PermissionError("Only an administrator can use the unlock service.")
        return me

    def begin_key(self, me: dict, label: str) -> dict:
        """What the page passes to navigator.credentials.create()."""
        self._admin(me)
        label = " ".join(str(label or "").split())[:60] or "Security key"
        cid, challenge = "ch_" + secrets.token_hex(12), secrets.token_bytes(32)
        self.store.run("INSERT INTO challenges (id, user_id, challenge, expires, data) VALUES (?, ?, ?, ?, ?)", cid, me["id"], challenge,
                       self.clock() + DRAFT_SECONDS, json.dumps({"label": label, "register": True}))
        return {"draft": cid, "create": {
            "challenge": webauthn.b64u(challenge), "rp": {"id": self.place.rp_id, "name": "Wardroom unlock"},
            "user": {"id": webauthn.b64u(me["id"].encode()), "name": me["email"] or me["id"], "displayName": me["name"] or me["id"]},
            "pubKeyCredParams": [{"type": "public-key", "alg": a} for a in webauthn.ALGORITHMS], "attestation": "none", "timeout": 120_000,
            "authenticatorSelection": {"authenticatorAttachment": "cross-platform", "userVerification": "required", "residentKey": "discouraged"},
            "excludeCredentials": [{"type": "public-key", "id": k["credential_id"]} for k in self.keys_of(me["id"])]}}

    def _get_options(self, user_id: str, challenge: bytes) -> dict:
        return {"challenge": webauthn.b64u(challenge), "rpId": self.place.rp_id, "userVerification": "required", "timeout": 120_000,
                "allowCredentials": [{"type": "public-key", "id": k["credential_id"]} for k in self.keys_of(user_id, "active")]}

    async def finish_key(self, me: dict, draft: str, answer: dict) -> dict:
        """The key is registered, and every administrator told. It signs nothing until it is vouched for, except while the install is
        being set up: until two administrators have a key, theirs are taken as they come."""
        self._admin(me)
        found = self._draft(me, draft)
        if not json.loads(found["data"]).get("register"):
            raise Refused("That is not a registration. Start again.")
        made = webauthn.register(answer, found["challenge"], self.place.rp_id, self.place.origin)
        cid, key_hash = webauthn.b64u(made.credential_id), hashlib.sha256(made.key.der).hexdigest()
        if self.store.val("SELECT 1 FROM keys WHERE credential_id=? OR key_hash=?", cid, key_hash):
            raise Refused("This security key is registered already, to you or to somebody else.")
        label = json.loads(found["data"])["label"]
        again = json.loads(self.store.val("SELECT value FROM facts WHERE name=?", AGAIN) or "null")
        setting_up = not self.keys_of(me["id"], "active") and (
            (not self.store.val("SELECT value FROM facts WHERE name=?", SET_UP) and self.store.val("SELECT COUNT(DISTINCT user_id) FROM keys WHERE state='active'") < 2)
            or bool(again and again["until"] > self.clock() and me["id"] in again["people"]))
        state = "active" if setting_up else "pending"
        again_now = bool(again and again["until"] > self.clock() and me["id"] in again["people"])
        usable = self.clock() + QUIET_SECONDS if again_now and not again.get("at_once") else 0
        await self.record({"what": "security key added", "by": self.person(me["id"]), "credential": cid, "key": key_hash, "label": label, "state": state})
        self.store.run("DELETE FROM challenges WHERE id=?", draft)
        self.store.run("INSERT INTO keys (credential_id, user_id, label, alg, public_key, key_hash, count, added_at, state, usable_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       cid, me["id"], label, made.key.alg, made.key.der, key_hash, made.count, self.clock(), state, usable if setting_up else 0)
        if self.store.val("SELECT COUNT(DISTINCT user_id) FROM keys WHERE state='active'") >= 2:
            self.store.run("INSERT OR IGNORE INTO facts (name, value) VALUES (?, ?)", SET_UP, stamp(self.clock()))
        if again and all(self.keys_of(u, "active") for u in again["people"]):
            self.store.run("DELETE FROM facts WHERE name=?", AGAIN)
        who = self.person(me["id"])
        await self._alert("key:" + cid, "key", {"what": "security key added", "by": who, "label": label, "state": state},
                          "A security key was registered in Wardroom's unlock service",
                          f"{who['name']} ({who['email']}) registered a security key named “{label}” in the unlock service, at {stamp(self.clock())} (UTC).\n\n"
                          + ("It was taken as it came, because the install is being set up.\n" if setting_up else
                             "It can sign nothing until another administrator's key vouches for it (or, for a further key, one of their own).\n")
                          + "If this was not them, tell the people who run Wardroom at once.\n")
        return {"credential_id": cid, "label": label, "state": state}

    async def forget_keys(self, user_id: str, reason: str) -> int:
        """For whoever runs this service, when somebody lost their keys: from the command line, never from a page. Their next key has
        to be vouched for by another administrator."""
        who = self.person(user_id)
        await self.record({"what": "security keys forgotten", "about": who, "reason": reason})
        with self.store.tx():            # a key that goes takes its first vouches with it
            self.store.run("DELETE FROM pending_vouches WHERE credential_id IN (SELECT credential_id FROM keys WHERE user_id=?) OR user_id=?", user_id, user_id)
            gone = self.store.run("DELETE FROM keys WHERE user_id=?", user_id).rowcount
        await self._alert(f"forgot:{user_id}:{int(self.clock())}", "keys forgotten", {"what": "security keys forgotten", "by": who, "reason": reason},
                          "Security keys were forgotten in Wardroom's unlock service",
                          f"The {gone} security keys of {who['name']} ({who['email']}) were forgotten by whoever runs the unlock service, at {stamp(self.clock())} (UTC).\n\n"
                          f"The reason given: {reason}\n\nA new key of theirs signs nothing until another administrator vouches for it.\n")
        return gone

    async def unlink(self, voucher: str, account: str, reason: str) -> None:
        """For whoever runs this service: a link by vouching that was made by mistake, which would keep two people from approving each other
        for good. On record, and told to every administrator."""
        reason = " ".join(str(reason or "").split())[:500]
        if len(reason) < 10:
            raise Refused("Give the reason, in a sentence that every administrator will read.")
        if not self.store.val("SELECT 1 FROM vouches WHERE voucher_id=? AND account_id=?", voucher, account):
            raise Refused("There is no such link: that administrator never vouched for that account's keys.")
        a, b = self.person(voucher), self.person(account)
        await self.record({"what": "link by vouching removed", "voucher": a, "account": b, "reason": reason})
        self.store.run("DELETE FROM vouches WHERE voucher_id=? AND account_id=?", voucher, account)
        await self._alert(f"unlink:{voucher}:{account}:{int(self.clock())}", "keys forgotten", {"what": "link by vouching removed", "by": a, "for": b, "reason": reason},
                          "A link between administrators was removed in Wardroom's unlock service",
                          f"Whoever runs the unlock service removed the record that {a['name']} ({a['email']}) vouched for a key of {b['name']} ({b['email']}). "
                          f"They can approve each other's requests again.\n\nThe reason given: {reason}\n\nIf this is not right, tell the people who run Wardroom at once.\n")

    async def set_up_again(self, people: list[str], reason: str, at_once: bool = False) -> dict:
        """For whoever runs this service, when no administrator has a key that signs any more, so that nobody can vouch: the two
        administrators named, and nobody else, may register a key each within a day that is taken as at set-up. Refused while any key
        signs. On record, and told to every administrator."""
        if self.store.val("SELECT 1 FROM keys WHERE state='active'"):
            raise Refused("Some administrator still has a security key that signs. They vouch for the others' new keys; this is not needed.")
        named = [self._main_one("SELECT id, name, email FROM users WHERE id=? AND role='admin' AND status='active'", u) for u in people]
        if len(set(people)) != 2 or not all(named):
            raise Refused("Name two different administrators who are active in Wardroom, and who will register their keys today.")
        if self.linked(*people):
            raise Refused("Those two are linked by vouching, so they would count as one person. Name two who are not.")
        reason = " ".join(str(reason or "").split())[:500]
        if len(reason) < 10:
            raise Refused("Give the reason, in a sentence that every administrator will read.")
        until = self.clock() + 86_400
        await self.record({"what": "set-up opened again", "people": named, "reason": reason, "until": stamp(until),
                           "keys_sign": "at once, as the person who ran it asked" if at_once else "after 72 hours"})
        self.store.run("INSERT INTO facts (name, value) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", AGAIN,
                       json.dumps({"people": people, "until": until, "at_once": at_once}))
        await self._alert(f"again:{int(self.clock())}", "keys forgotten", {"what": "set-up opened again", "by": named[0], "reason": reason},
                          "Security keys in Wardroom's unlock service are being set up again",
                          f"No administrator had a security key that signs, so whoever runs the unlock service let {named[0]['name']} ({named[0]['email']}) and "
                          f"{named[1]['name']} ({named[1]['email']}) register one each, until {stamp(until)} (UTC). "
                          + ("They sign at once, because whoever ran it said so." if at_once else "They sign 72 hours after they are registered.")
                          + f"\n\nThe reason given: {reason}\n\n"
                          "If this is not right, tell the people who run Wardroom at once.\n")
        return {"people": named, "until": stamp(until), "at_once": at_once}

    # ------------------------------------------------------------------ signing
    def _draft(self, me: dict, draft: str) -> dict:
        found = self.store.one("SELECT * FROM challenges WHERE id=?", str(draft))
        if not found or found["user_id"] != me["id"]:
            raise Refused("That is not something you were asked to sign, or it was carried out already. Start again.")
        if found["expires"] < self.clock():
            self.store.run("DELETE FROM challenges WHERE id=?", draft)
            raise Refused("More than ten minutes passed since this was prepared. Start again.")
        return found

    def _verify(self, me: dict, act: dict, answer: dict, draft: str) -> dict:
        """Whether `me` signed exactly `act` with one of their active keys. The signature is kept and the draft used up before
        anything waits, so that the same signature sent twice at once is carried out once. Returns the key's row."""
        if not isinstance(answer, dict):
            raise Refused("There is no signature.")
        key = self.store.one("SELECT * FROM keys WHERE credential_id=?", str(answer.get("id")))
        if not key or key["user_id"] != me["id"]:
            raise Refused("That security key is not registered to you here.")
        if key["state"] != "active":
            raise Refused("That security key waits for another administrator to vouch for it, and signs nothing until then.")
        if key["usable_at"] > self.clock():
            raise Refused(f"That security key was vouched for lately, and signs from {stamp(key['usable_at'])[:16].replace('T', ' ')} UTC: every administrator "
                          "was told, and has until then to say it is not right.")
        challenge = webauthn.digest(act)
        try:
            count = webauthn.check(answer, challenge, self.place.rp_id, self.place.origin, webauthn.PublicKey(key["alg"], key["public_key"]), key["count"])
        except webauthn.Refused as e:
            raise Refused(str(e)) from None
        with self.store.lock:
            if self.store.run("DELETE FROM challenges WHERE id=? AND user_id=?", draft, me["id"]).rowcount == 0:
                raise Refused("This was signed and carried out once already.")
            try:
                self.store.run("INSERT INTO signatures (digest, act, user_id, credential_id, answer, at) VALUES (?, ?, ?, ?, ?, ?)", challenge.hex(),
                               webauthn.canonical(act), me["id"], key["credential_id"], json.dumps(answer, sort_keys=True), self.clock())
            except sqlite3.IntegrityError:
                raise Refused("This was signed and carried out once already.") from None
            self.store.run("UPDATE keys SET count=? WHERE credential_id=?", count, key["credential_id"])
        key["digest"] = challenge.hex()
        return key

    def prepare(self, me: dict, what: dict) -> dict:
        """An act for `me` to sign, kept for ten minutes: {draft, act, sign}, where `sign` is for navigator.credentials.get()."""
        self._admin(me)
        if not self.keys_of(me["id"], "active"):
            raise Refused("Register a security key first, and have it vouched for.")
        self.tick_now()
        kind = what.get("act")
        draft = "dr_" + secrets.token_hex(12)
        if kind == "request":
            act = self._request_act(me, what, draft)
        elif kind == "vouch-key":
            key = self.store.one("SELECT * FROM keys WHERE credential_id=?", str(what.get("credential")))
            if not key or key["state"] != "pending":
                raise Refused("There is no security key waiting to be vouched for by that id.")
            if key["user_id"] == me["id"] and not self.keys_of(me["id"], "active"):
                raise Refused("Your first key has to be vouched for by two other administrators.")
            if key["user_id"] != me["id"] and self.keys_of(key["user_id"], "active"):
                raise Refused("A further key is vouched for by its owner's own key, not by anybody else: a link made that way would stay for good.")
            act = {"act": "vouch-key", "credential": key["credential_id"], "key": key["key_hash"], "for": self.person(key["user_id"]), "label": key["label"],
                   "by": me["id"], "draft": draft}
        elif kind == "lift-block":
            namespace = str(what.get("namespace_id") or "")
            if not self._main_one("SELECT 1 FROM namespaces WHERE id=?", namespace):
                raise Refused("There is no such namespace.")
            people = [p for p in self._main_all("SELECT id, name, email FROM users WHERE status='disabled'") if p["id"] in set(what.get("people") or [])]
            if not people:
                raise Refused("Name the people who were disabled, whom an emergency unlock may go ahead without.")
            act = {"act": "lift-block", "namespace": namespace, "people": sorted(people, key=lambda p: p["id"]), "by": me["id"], "draft": draft}
        elif kind in ("approve", "approve-hold", "review", "view", "approve-renewal", "renew"):
            req = self._request(str(what.get("request")))
            act = {"act": kind, "request": req["id"], "digest": req["digest"], "by": me["id"], "draft": draft}
            if kind == "review":
                act["note"] = " ".join(str(what.get("note") or "").split())[:2000]
                if not act["note"]:
                    raise Refused("Say what the review found.")
            if kind == "approve":
                act["disabled_lately"] = self.disabled_lately(req["namespace_id"], req["by_id"])         # what the approver sees and signs for, too
            if kind == "approve-renewal":
                r = self._renewal(req)
                act["renewal"] = {"id": r["row"]["id"], "digest": r["row"]["digest"], "case": r["case"], "days": r["days"]}
            if kind == "renew":
                if req["kind"] != "access" or req["held_until"] is None or req["told_at"]:
                    raise Refused("Only a notice that is being delayed can have its delay renewed.")
                act.update(self._hold(what))
            self._may(me, kind, req)
        else:
            raise Refused("There is no such act.")
        self.store.run("INSERT INTO challenges (id, user_id, challenge, expires, data) VALUES (?, ?, ?, ?, ?)", draft, me["id"],
                       webauthn.digest(act), self.clock() + DRAFT_SECONDS, webauthn.canonical(act))
        return {"draft": draft, "act": act, "sign": self._get_options(me["id"], webauthn.digest(act))}

    def _hold(self, what: dict) -> dict:
        case = " ".join(str(what.get("case") or "").split())[:200]
        try:
            days = int(what.get("days") or 0)
        except (TypeError, ValueError):
            days = 0
        if not case:
            raise Refused("A delay of the notice needs the reference of the legal case.")
        if not 1 <= days <= HOLD_DAYS:
            raise Refused(f"A delay of the notice is from 1 to {HOLD_DAYS} days.")
        return {"case": case, "days": days}

    def _request_act(self, me: dict, what: dict, draft: str) -> dict:
        emergency = bool(what.get("emergency"))
        try:
            minutes = int(what.get("minutes") or DEFAULT_MINUTES)
        except (TypeError, ValueError):
            raise Refused("Say for how many minutes.") from None
        if not MIN_MINUTES <= minutes <= (EMERGENCY_MINUTES if emergency else MAX_MINUTES):
            raise Refused(f"An emergency unlock lasts up to {EMERGENCY_MINUTES} minutes." if emergency else
                          f"Access lasts from {MIN_MINUTES} minutes to {MAX_MINUTES // 60} hours.")
        reason = " ".join(str(what.get("reason") or "").split())[:2000]
        if len(reason) < 10:
            raise Refused("Give the reason, in a sentence that the people concerned will read.")
        thread = str(what.get("thread_id") or "").strip() or None
        namespace = str(what.get("namespace_id") or "").strip() or None
        if thread:
            found = self._main_one("SELECT namespace_id FROM threads WHERE id=?", thread)
            if not found or (namespace and namespace != found["namespace_id"]):
                raise Refused("There is no such thread.")
            namespace = found["namespace_id"]
        if not namespace or not self._main_one("SELECT 1 FROM namespaces WHERE id=?", namespace):
            raise Refused("Choose one namespace, or one thread. There is no way to ask for more at once.")
        hold = self._hold(what["hold"]) if what.get("hold") else None
        if hold and emergency:
            raise Refused("An emergency unlock is always told to the people concerned; it cannot be delayed.")
        if emergency:
            self._no_open_emergency()
            self._nobody_put_away(namespace, me["id"])
        return {"act": "request", "id": "un_" + draft[3:], "by": me["id"], "by_name": me["name"], "by_email": me["email"], "namespace": namespace,
                "thread": thread, "minutes": minutes, "reason": reason, "export": bool(what.get("export")), "emergency": emergency, "hold": hold,
                "made_at": stamp(self.clock()), "draft": draft}

    def _nobody_put_away(self, namespace: str, requester: str) -> None:
        gone = self.disabled_lately(namespace, requester)
        allowed = {p for a in self.store.all("SELECT people, by_id FROM allowances WHERE namespace_id=? AND until>?", namespace, self.clock())
                   if not self.linked(a["by_id"], requester)                       # the requester, or an account of theirs by vouching, counts for nothing
                   and self._main_one("SELECT 1 FROM users WHERE id=? AND role='admin' AND status='active'", a["by_id"])
                   for p in json.loads(a["people"])}
        if {p["id"] for p in gone} - allowed:
            raise Refused(f"{', '.join(p['name'] for p in gone)} {'was' if len(gone) == 1 else 'were'} disabled in the last {DISABLED_DAYS} days. An emergency "
                          "unlock is not possible now, unless another administrator lets it go ahead with a signature; or ask for one that another administrator "
                          "approves, which names them.")

    def _no_open_emergency(self) -> None:
        pending = self.store.one("SELECT * FROM requests WHERE emergency=1 AND status IN ('logging','waiting','open','ended') AND reviewed_at IS NULL")
        if pending:
            raise Refused(f"The emergency unlock by {self.named(pending, pending['by_id'])['name']} of {stamp(pending['made_at'])[:16].replace('T', ' ')} UTC "
                          "has not been reviewed by another administrator yet. Until it is, there is no further emergency unlock.")

    def _request(self, request_id: str) -> dict:
        req = self.store.one("SELECT * FROM requests WHERE id=?", request_id)
        if not req:
            raise LookupError("There is no such request.")
        return req

    def _concerned(self, user_id: str, req: dict) -> bool:
        return bool(self._main_one("SELECT 1 FROM members WHERE namespace_id=? AND user_id=?", req["namespace_id"], user_id))

    def _may(self, me: dict, kind: str, req: dict) -> None:
        if kind in ("approve", "approve-hold", "approve-renewal", "renew"):
            asker = self._renewal(req)["by"] if kind == "approve-renewal" else req["by_id"]
            if kind != "renew" and me["id"] == asker:
                raise Refused("The approval has to come from another administrator than the one who asked.")
            if self._concerned(me["id"], req):
                raise Refused("You are a member of that namespace, so you cannot approve reading it, nor delay telling it.")
            if kind == "approve" and (req["status"] != "waiting" or req["approved_by"]):
                raise Refused(f"This request is {'approved already' if req['approved_by'] else req['status']}, and cannot be approved.")
            if kind == "approve-hold" and (not req["hold_case"] or req["hold_by"] or req["status"] != "waiting"):
                raise Refused("There is no delay of the notice waiting for approval here.")
        elif kind == "review":
            if not req["emergency"] or req["reviewed_at"] or req["status"] not in ("open", "ended"):
                raise Refused("There is no emergency unlock to review here.")
            if me["id"] == req["by_id"]:
                raise Refused("The review has to be done by another administrator.")
        elif kind == "view":
            if me["id"] != req["by_id"]:
                raise Refused("Only the administrator who asked for it can read what was approved.")
            self._still_open(req)

    def _renewal(self, req: dict) -> dict:
        found = self.store.one("SELECT * FROM requests WHERE kind='renewal' AND of_request=? AND status='waiting' ORDER BY made_at DESC, rowid DESC", req["id"])
        if not found:
            raise Refused("There is no renewal of the delay waiting for approval.")
        return json.loads(found["act"]) | {"row": found}

    def _still_open(self, req: dict) -> None:
        if req["status"] != "open" or req["ends_at"] <= self.clock():
            raise Refused("This access is not open.")

    async def sign(self, me: dict, draft: str, answer: dict) -> dict:
        """Carry out a prepared act, once the signature on it holds. Returns what changed."""
        self._admin(me)
        self.tick_now()
        act = json.loads(self._draft(me, draft)["data"])
        kind = act["act"]
        if kind == "request":
            return await self._requested(me, act, self._verify(me, act, answer, draft))
        if kind == "vouch-key":
            return await self._vouch_key(me, act, self._verify(me, act, answer, draft))
        if kind == "lift-block":
            key = self._verify(me, act, answer, draft)
            await self.record({"what": "emergency let go ahead although people were disabled", "namespace": act["namespace"], "people": act["people"],
                               "by": self.person(me["id"]), "for_hours": 24, "signature": key["digest"]})
            self.store.run("INSERT INTO allowances (id, namespace_id, people, by_id, until) VALUES (?, ?, ?, ?, ?)", act["draft"], act["namespace"],
                           json.dumps([p["id"] for p in act["people"]]), me["id"], self.clock() + 86_400)
            return {"namespace": act["namespace"], "people": act["people"], "until": stamp(self.clock() + 86_400)}
        req = self._request(act["request"])
        if act["digest"] != req["digest"]:
            raise Refused("The request changed since this was prepared. Start again.")
        self._may(me, kind, req)
        if kind == "approve" and act["disabled_lately"] != self.disabled_lately(req["namespace_id"], req["by_id"]):
            raise Refused("Somebody concerned was disabled or enabled since this was prepared. Start again, and look at who.")
        if kind == "approve-renewal":
            r = self._renewal(req)
            if act["renewal"] != {"id": r["row"]["id"], "digest": r["row"]["digest"], "case": r["case"], "days": r["days"]}:
                raise Refused("The renewal was replaced since this was prepared. Look at it again, and start again.")
        if kind in ("approve", "approve-hold", "approve-renewal"):
            self._not_vouched_between(me, act, answer, req if kind != "approve-renewal" else self._renewal(req)["row"])
        key = self._verify(me, act, answer, draft)
        if kind == "view":
            await self.record({"what": "view opened", "request": req["id"], "by": self.named(req, me["id"]), "signature": key["digest"]})
            token = secrets.token_urlsafe(32)
            self.store.run("INSERT INTO views (token_hash, request_id, user_id, expires) VALUES (?, ?, ?, ?)", hashed(token), req["id"], me["id"], req["ends_at"])
            return {"view": token, "request": self.describe(req)}
        return await getattr(self, "_" + kind.replace("-", "_"))(me, act, req, key)

    def _vouched_from(self, user_id: str) -> set[str]:
        """Every account from which this one's keys descend by vouching, however far back: who vouched for it, who vouched for them..."""
        seen, todo = set(), [user_id]
        while todo:
            for r in self.store.all("SELECT voucher_id FROM vouches WHERE account_id=?", todo.pop()):
                if r["voucher_id"] not in seen:
                    seen.add(r["voucher_id"])
                    todo.append(r["voucher_id"])
        return seen

    def linked(self, a: str, b: str) -> bool:
        """Whether two accounts may be one person's: one descends from the other by vouching, or both were vouched for by somebody who is
        the only one who vouched for either of them. Two accounts that the same two administrators vouched for are not linked: in a small
        organization everybody may have been vouched for by the same people."""
        if a == b or a in self._vouched_from(b) or b in self._vouched_from(a):
            return True
        va, vb = ({r["voucher_id"] for r in self.store.all("SELECT voucher_id FROM vouches WHERE account_id=?", x)} for x in (a, b))
        return bool(va & vb) and (len(va) == 1 or len(vb) == 1)

    def _not_vouched_between(self, me: dict, act: dict, answer: dict, asked: dict) -> None:
        """Two signers have to be two people: an approval is refused if either account's keys descend, by vouching, from the other's. One
        person with two accounts would otherwise vouch for themselves, also by way of the second account's own further keys."""
        if self.linked(me["id"], asked["by_id"]):
            raise Refused("One of you vouched for the other's security key, so your two signatures do not count as two people's. Ask another administrator.")

    async def _vouch_key(self, me: dict, act: dict, key: dict) -> dict:
        """One's own further key: one's own signature. Somebody's further key: one other administrator. A new administrator's first key
        (after set-up): two administrators who are not linked to each other, so that no one person can make an account that signs."""
        target = self.store.one("SELECT * FROM keys WHERE credential_id=?", act["credential"])
        if not target or target["state"] != "pending" or target["key_hash"] != act["key"]:
            raise Refused("That key is not the one that was shown, or it is not waiting any more.")
        owner, who = target["user_id"], self.person(me["id"])
        first = owner != me["id"] and not self.keys_of(owner, "active")
        if owner != me["id"] and not first:
            raise Refused("A further key is vouched for by its owner's own key, not by anybody else: a link made that way would stay for good.")
        earlier = [r["voucher_id"] for r in self.store.all("SELECT voucher_id FROM pending_vouches WHERE credential_id=? AND key_hash=? AND user_id=?",
                                                            act["credential"], target["key_hash"], owner)] if first else []
        if me["id"] in earlier:
            raise Refused("You vouched for this key already. A second administrator has to, who is not linked to you by vouching.")
        if any(self.linked(me["id"], e) for e in earlier):
            raise Refused("You and the administrator who vouched for this key first are linked by vouching, so you count as one. Ask another administrator.")
        done = not first or bool(earlier)
        await self.record({"what": "security key vouched for" if done else "security key vouched for once, waiting for a second administrator",
                           "credential": act["credential"], "key": act["key"], "for": act["for"], "by": who, "with": [self.person(e) for e in earlier],
                           "signature": key["digest"]})
        with self.store.tx():            # the key and its link are written together, or neither
            if first and not done:
                self.store.run("INSERT INTO pending_vouches (credential_id, key_hash, user_id, voucher_id, at) VALUES (?, ?, ?, ?, ?)", act["credential"],
                               target["key_hash"], owner, me["id"], self.clock())
            if done:
                if self.store.run("UPDATE keys SET state='active', vouched_by=?, usable_at=? WHERE credential_id=? AND key_hash=? AND user_id=? AND state='pending'",
                                  me["id"], self.clock() + QUIET_SECONDS, act["credential"], target["key_hash"], owner).rowcount != 1:
                    raise Refused("That key changed while it was being vouched for. Nothing was changed; look at it again.")
                self.store.run("DELETE FROM pending_vouches WHERE credential_id=?", act["credential"])
                for voucher in {*earlier, me["id"]} - {owner}:
                    self.store.run("INSERT OR IGNORE INTO vouches (voucher_id, account_id, at) VALUES (?, ?, ?)", voucher, owner, self.clock())
        said = (f"It can sign from {stamp(self.clock() + QUIET_SECONDS)} (UTC). If it should not, tell the people who run Wardroom before then.\n" if done else
                "It is a first key, so it waits for a second administrator who is not linked to the first by vouching.\n")
        await self._alert("vouch:" + act["credential"] + ("" if done else ":1"), "key", {"what": "security key vouched for", "by": who, "for": act["for"], "label": act["label"]},
                          "A security key was vouched for in Wardroom's unlock service",
                          f"{who['name']} vouched for the security key “{act['label']}” of {act['for']['name']} ({act['for']['email']}). " + said)
        return {"credential_id": act["credential"], "state": "active" if done else "pending"}

    async def _requested(self, me: dict, act: dict, key: dict) -> dict:
        """The request is in the database before anything waits: the index there lets only one unreviewed emergency in."""
        hold = act["hold"] or {}
        people = {me["id"]: {"id": me["id"], "name": act["by_name"] or me["id"], "email": act["by_email"]}}
        try:
            self.store.run("INSERT INTO requests (id, kind, act, digest, by_id, namespace_id, thread_id, minutes, emergency, export, hold_case, hold_days, made_at, status, people) "
                           "VALUES (?, 'access', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'logging', ?)", act["id"], webauthn.canonical(act), key["digest"], me["id"],
                           act["namespace"], act["thread"], act["minutes"], int(act["emergency"]), int(act["export"]), hold.get("case"), hold.get("days"),
                           self.clock(), json.dumps(people))
        except sqlite3.IntegrityError:
            self._no_open_emergency()
            raise
        try:
            if act["emergency"]:
                self._nobody_put_away(act["namespace"], me["id"])
            await self.record({"what": "emergency unlock asked" if act["emergency"] else "unlock asked", "request": act["id"], "by": people[me["id"]],
                               "scope": {"namespace": act["namespace"], "thread": act["thread"]}, "minutes": act["minutes"], "reason": act["reason"],
                               "export": act["export"], "hold": act["hold"], "signature": key["digest"]})
        except BaseException:
            self.store.run("UPDATE requests SET status='failed' WHERE id=?", act["id"])
            raise
        self.store.run("UPDATE requests SET status='waiting' WHERE id=? AND status='logging'", act["id"])
        if act["emergency"]:
            await self._open(self._request(act["id"]), key)
        return self.describe(self._request(act["id"]))

    async def _approve(self, me: dict, act: dict, req: dict, key: dict) -> dict:
        self._keep_people(req["id"], me["id"])
        self.store.run("UPDATE requests SET disabled_ack=? WHERE id=?", json.dumps(act["disabled_lately"]), req["id"])
        req = self._request(req["id"])
        if req["hold_case"] and not req["hold_by"]:
            await self.record({"what": "unlock approved, waiting for the delay's own approval", "request": req["id"], "by": self.named(req, me["id"]),
                               "disabled_lately": act["disabled_lately"], "signature": key["digest"]})
            self.store.run("UPDATE requests SET approved_by=?, approved_at=? WHERE id=? AND status='waiting'", me["id"], self.clock(), req["id"])
        else:
            await self._open({**req, "approved_by": me["id"]}, key)
        return self.describe(self._request(req["id"]))

    async def _approve_hold(self, me: dict, act: dict, req: dict, key: dict) -> dict:
        self._keep_people(req["id"], me["id"])
        req = self._request(req["id"])
        if req["approved_by"]:
            await self._open({**req, "hold_by": me["id"]}, key)
        else:
            await self.record({"what": "delay of the notice approved, waiting for the unlock's approval", "request": req["id"], "by": self.named(req, me["id"]),
                               "case": req["hold_case"], "days": req["hold_days"], "signature": key["digest"]})
            self.store.run("UPDATE requests SET hold_by=? WHERE id=?", me["id"], req["id"])
        return self.describe(self._request(req["id"]))

    async def _open(self, req: dict, key: dict | None) -> None:
        """Log, write the notices, open, mail: in that order, and not open at all unless the first two hold."""
        now = self.clock()
        if req["status"] != "waiting":
            raise Refused(f"This request is {req['status']}.")
        if now - req["made_at"] > LAPSE_SECONDS:
            raise Refused("More than 24 hours passed without an approval, so the request lapsed. Ask again.")
        gone = self.disabled_lately(req["namespace_id"], req["by_id"])
        if req["emergency"] and gone:
            self._nobody_put_away(req["namespace_id"], req["by_id"])
        if not req["emergency"] and not {p["id"] for p in gone} <= {p["id"] for p in json.loads(req["disabled_ack"] or "[]")}:
            raise Refused("Somebody concerned was disabled after the approval. It has to be approved again, naming them.")
        ends = now + req["minutes"] * 60
        held = now + req["hold_days"] * 86_400 if req["hold_case"] else None
        await self.record({"what": "emergency access opened" if req["emergency"] else "access opened", "request": req["id"],
                           "by": self.named(req, req["by_id"]), "approved_by": self.named(req, req["approved_by"]), "hold_approved_by": self.named(req, req["hold_by"]),
                           "reason": json.loads(req["act"])["reason"], "scope": {"namespace": req["namespace_id"], "thread": req["thread_id"]}, "until": stamp(ends),
                           "disabled_lately": gone, "notice": f"delayed until {stamp(held)} for case {req['hold_case']}" if held else "to be given now",
                           **({"signature": key["digest"]} if key else {})})
        opened = {**req, "status": "open", "opened_at": now, "ends_at": ends, "held_until": held}
        written = []
        try:
            if not held:
                written.append(await self._write_notice(opened, req["namespace_id"], "open"))
            if req["emergency"]:
                written.append(await self._write_notice(opened, ADMINS, "emergency"))
        except Exception as e:
            self._withdraw(written)
            await self.record_later({"what": "access did not open: the notice could not be written", "request": req["id"]})
            raise Refused(f"The notice could not be written in Wardroom ({type(e).__name__}), so nothing opened. Try again.") from None
        self.store.run("UPDATE requests SET status='open', opened_at=?, ends_at=?, held_until=?, told_at=?, approved_by=?, approved_at=COALESCE(approved_at, ?), "
                       "hold_by=? WHERE id=? AND status='waiting'", now, ends, held, None if held else now, req["approved_by"], now, req["hold_by"], req["id"])
        await self._send_pending_mail()

    def _withdraw(self, notice_ids: list[str]) -> None:
        if notice_ids:
            conn = self._notices_conn()
            try:
                conn.execute(f"UPDATE access_notices SET kind='not opened' WHERE id IN ({','.join('?' * len(notice_ids))})", notice_ids)
            finally:
                conn.close()

    async def _review(self, me: dict, act: dict, req: dict, key: dict) -> dict:
        self._keep_people(req["id"], me["id"])
        await self.record({"what": "emergency unlock reviewed", "request": req["id"], "by": self.named(self._request(req["id"]), me["id"]), "note": act["note"],
                           "signature": key["digest"]})
        self.store.run("UPDATE requests SET reviewed_by=?, reviewed_at=?, review_note=? WHERE id=?", me["id"], self.clock(), act["note"], req["id"])
        await self._write_notice(self._request(req["id"]), ADMINS)
        return self.describe(self._request(req["id"]))

    async def _renew(self, me: dict, act: dict, req: dict, key: dict) -> dict:
        await self.record({"what": "renewal of the delay asked", "request": req["id"], "by": self.person(me["id"]), "case": act["case"], "days": act["days"],
                           "signature": key["digest"]})
        self.store.run("UPDATE requests SET status='lapsed' WHERE kind='renewal' AND of_request=? AND status='waiting'", req["id"])
        self.store.run("INSERT INTO requests (id, kind, act, digest, by_id, namespace_id, thread_id, minutes, emergency, export, hold_case, hold_days, made_at, status, of_request, people) "
                       "VALUES (?, 'renewal', ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?, 'waiting', ?, ?)", "rn_" + act["draft"][3:], webauthn.canonical(act), key["digest"],
                       me["id"], req["namespace_id"], req["thread_id"], act["case"], act["days"], self.clock(), req["id"], json.dumps({me["id"]: self.person(me["id"])}))
        return self.describe(req)

    async def _approve_renewal(self, me: dict, act: dict, req: dict, key: dict) -> dict:
        renewal = self._renewal(req)
        row = renewal["row"]
        if self.clock() - row["made_at"] > LAPSE_SECONDS:
            raise Refused("More than 24 hours passed without an approval, so the renewal lapsed. Ask again.")
        until = min(max(req["held_until"] or 0, self.clock()) + renewal["days"] * 86_400, self.clock() + HOLD_DAYS * 86_400)
        await self.record({"what": "delay of the notice renewed", "request": req["id"], "renewal": act["renewal"], "asked_by": self.named(row, renewal["by"]),
                           "by": self.person(me["id"]), "until": stamp(until), "signature": key["digest"]})
        self.store.run("UPDATE requests SET status='done', approved_by=?, approved_at=? WHERE id=?", me["id"], self.clock(), row["id"])
        self.store.run("UPDATE requests SET held_until=?, hold_case=? WHERE id=?", until, renewal["case"], req["id"])
        return self.describe(self._request(req["id"]))

    async def end(self, me: dict, request_id: str) -> dict:
        """Closing early needs no signature: it only takes access away. Any administrator may."""
        self._admin(me)
        req = self._request(request_id)
        if req["status"] == "waiting":
            await self.record({"what": "request withdrawn", "request": req["id"], "by": self.person(me["id"])})
            self.store.run("UPDATE requests SET status='withdrawn' WHERE id=? AND status='waiting'", req["id"])
        elif req["status"] == "open":
            await self._close(req, me)
        return self.describe(self._request(request_id))

    # ------------------------------------------------------------------ the view
    def _viewing(self, me: dict, token: str) -> tuple[dict, ScopedView]:
        self._admin(me)
        row = self.store.one("SELECT * FROM views WHERE token_hash=?", hashed(str(token or "")))
        if not row or row["user_id"] != me["id"]:
            raise PermissionError("Sign to open the view first.")
        req = self._request(row["request_id"])
        if req["status"] != "open" or self.clock() >= min(req["ends_at"], row["expires"]):
            raise PermissionError("This access has ended.")
        view = self._views.get(req["id"])
        if view is None:
            view = self._views[req["id"]] = ScopedView(self.db_path, self.ring, req["namespace_id"], req["thread_id"])
        return req, view

    async def read(self, me: dict, token: str, what: str, **params: Any) -> dict:
        """Rows of the approved scope. The log has the list of every record in them before they are returned, and a search before it runs."""
        req, view = self._viewing(me, token)
        await self._warm(req)
        try:
            offset = max(int(params.get("offset") or 0), 0)
        except (TypeError, ValueError):
            offset = 0
        more = False
        if what == "kinds":
            return {"kinds": view.kinds(), "request": self.describe(req)}
        if what == "search":
            query = str(params.get("q") or "")[:200]
            await self.record({"what": "search", "request": req["id"], "by": self.named(req, me["id"]), "query": query})
            self.store.run("INSERT INTO reads (request_id, at, what, records, query) VALUES (?, ?, 'search', '[]', ?)", req["id"], self.clock(), query)
        if what == "export" and not req["export"]:
            raise PermissionError("An export has to be named in the request. Ask again, with it.")
        try:
            if what == "search":
                rows, more = view.search(query)
            elif what == "export":
                everything = [{"kind": k, **r} for k in view.kinds() for r in view.rows(k, limit=None)]
                rows, more = everything[offset:offset + PAGE], len(everything) > offset + PAGE
            else:
                rows = view.rows(str(params.get("kind")), params.get("thread_id"), params.get("agent_id"), offset, PAGE + 1)
                rows, more = rows[:PAGE], len(rows) > PAGE
        except CryptoError as e:
            log.warning("unlock %s: a record could not be read: %s", req["id"], e)
            raise Refused("Something in scope cannot be read (it was damaged, or is not part of what was approved). Nothing of it is shown.") from None
        records = [r["record"] for r in rows]
        if records:
            await self.record({"what": "records read", "request": req["id"], "by": self.named(req, me["id"]), "how": what, "records": records})
            self.store.run("INSERT INTO reads (request_id, at, what, records) VALUES (?, ?, ?, ?)", req["id"], self.clock(), what, json.dumps(records))
        return {"rows": rows, "more": more, "offset": offset}

    async def _warm(self, req: dict) -> None:
        """The keys in memory before reading, which cannot wait for the KMS."""
        if req["thread_id"]:
            await self.ring.open_thread(req["namespace_id"], req["thread_id"])
        else:
            await self.ring.open_personal(req["namespace_id"])

    def opened(self, request_id: str) -> list[list]:
        """Every record read under a request, once each, with when it was first read."""
        out: dict[tuple, float] = {}
        for r in self.store.all("SELECT at, records FROM reads WHERE request_id=? ORDER BY id", request_id):
            for rec in json.loads(r["records"]):
                out.setdefault(tuple(rec), r["at"])
        return [[t, i, stamp(at)] for (t, i), at in out.items()]

    def searches(self, request_id: str) -> int:
        return self.store.val("SELECT COUNT(*) FROM reads WHERE request_id=? AND what='search'", request_id)

    # ------------------------------------------------------------------ the clock
    def tick_now(self) -> None:
        """What has run out by itself. Lapsing needs no log entry to take effect: it takes nothing away from anybody."""
        self.store.run("UPDATE requests SET status='lapsed' WHERE status='waiting' AND made_at<?", self.clock() - LAPSE_SECONDS)

    async def tick(self) -> None:
        self.tick_now()
        for req in self.store.all("SELECT * FROM requests WHERE kind='access' AND status='open' AND ends_at<=?", self.clock()):
            await self._close(req, None)
        for req in self.store.all("SELECT * FROM requests WHERE kind='access' AND status IN ('open','ended') AND held_until IS NOT NULL AND held_until<=? "
                                  "AND told_at IS NULL", self.clock()):
            await self._release(req)
        for req in self.store.all("SELECT * FROM requests WHERE kind='access' AND status='ended' AND told_at IS NOT NULL AND ended_told_at IS NULL"):
            await self._tell_ended(req)               # also again, if the key service or the database was away when it ended
        await self._send_pending_mail()
        await self.catch_up()

    async def _close(self, req: dict, by: dict | None) -> None:
        """Access ends at once, whether or not the log answers: ending takes nothing from anybody. Its entry goes out when it can."""
        if self.store.run("UPDATE requests SET status='ended', ended_at=? WHERE id=? AND status='open'", self.clock(), req["id"]).rowcount == 0:
            return
        view = self._views.pop(req["id"], None)
        if view:
            view.close()
        self.store.run("DELETE FROM views WHERE request_id=?", req["id"])
        await self.record_later({"what": "access ended", "request": req["id"], "by": self.person(by["id"]) if by else "the time was up",
                                 "records": [r[:2] for r in self.opened(req["id"])], "searches": self.searches(req["id"])})
        req = self._request(req["id"])
        if req["told_at"]:
            try:
                await self._tell_ended(req)
            except Exception as e:                   # the next tick tries again; access is closed whatever happens here
                log.warning("unlock %s ended, and telling the people concerned failed for now: %s", req["id"], e)
        self._forget_keys_of(req["namespace_id"])

    def _forget_keys_of(self, namespace_id: str) -> None:
        """The namespace's key leaves this process's memory once nothing here needs it."""
        if not self.store.val("SELECT 1 FROM requests WHERE status='open' AND namespace_id=?", namespace_id):
            self.ring.evict(namespace_id)

    async def _release(self, req: dict) -> None:
        """A delayed notice is due: everything that would have been said, said now, and the delay with it."""
        await self.record_later({"what": "delayed notice given", "request": req["id"], "case": req["hold_case"]})
        if req["status"] == "open":
            await self._write_notice(req, req["namespace_id"], "open")
            self.store.run("UPDATE requests SET told_at=? WHERE id=?", self.clock(), req["id"])
        else:
            self.store.run("UPDATE requests SET told_at=?, mailed_at=? WHERE id=?", self.clock(), self.clock(), req["id"])          # the mail at the end says it all
            await self._tell_ended(self._request(req["id"]))
        await self._send_pending_mail()

    # ------------------------------------------------------------------ telling people
    def details(self, req: dict) -> dict:
        act = json.loads(req["act"])
        return {"request": req["id"], "by": self.named(req, req["by_id"]), "approved_by": self.named(req, req["approved_by"]),
                "emergency": bool(req["emergency"]), "reason": act["reason"], "scope": {"namespace": req["namespace_id"], "thread": req["thread_id"]},
                "minutes": req["minutes"], "export": bool(req["export"]), "opened_at": stamp(req["opened_at"]) if req["opened_at"] else None,
                "ends_at": stamp(req["ends_at"]) if req["ends_at"] else None, "ended_at": stamp(req["ended_at"]) if req["ended_at"] else None,
                "held": {"case": req["hold_case"], "until": stamp(req["held_until"])} if req["held_until"] else None,
                "reviewed": {"by": self.named(req, req["reviewed_by"]), "note": req["review_note"]} if req["reviewed_at"] else None,
                "review_due": stamp(req["opened_at"] + REVIEW_SECONDS) if req["emergency"] and req["opened_at"] else None,
                "opened": self.opened(req["id"]) if req["status"] == "ended" else [], "searches": self.searches(req["id"]) if req["status"] == "ended" else 0}

    def _words(self, req: dict, moment: str) -> tuple[str, str]:
        d = self.details(req)
        names = f"{d['by']['name']} ({d['by']['email']})" + (f", approved by {d['approved_by']['name']} ({d['approved_by']['email']})" if d["approved_by"]
                                                             else ", alone, in an emergency")
        where = "one of your threads" if req["thread_id"] else "a namespace you are in"
        link = f"{self.public_url}/#/settings/supervised"
        delayed = "Telling you was delayed, with a second approval, for a legal case. " if req["hold_case"] else ""
        if moment == "open":
            return ("An administrator can read your content in Wardroom",
                    f"{names}, opened {where} to read, from {d['opened_at']} until {d['ends_at']} (UTC).\n\nThe reason given: {d['reason']}\n\n{delayed}"
                    f"When it ends you will be told what was read. Wardroom shows the same under Settings, Who read what: {link}\n")
        opened = d["opened"]
        listing = "\n".join(f"  {at}  {table} {rid}" for table, rid, at in opened) or "  nothing"
        return ("What an administrator read in Wardroom",
                f"The access that {names}, had to {where} ended at {d['ended_at']} (UTC).\n\nThe reason given: {d['reason']}\n\n{delayed}"
                f"What was opened ({len(opened)} records, and {d['searches']} searches):\n{listing}\n\nWardroom shows the same, with titles, under Settings, "
                f"Who read what: {link}\n")

    async def _send_pending_mail(self) -> None:
        """The mail of access that opened and was written in Wardroom, once. Also after a stop between the two."""
        for req in self.store.all("SELECT * FROM requests WHERE kind='access' AND status IN ('open','ended') AND told_at IS NOT NULL AND mailed_at IS NULL"):
            if req["id"] in self._mailing:
                continue
            self._mailing.add(req["id"])
            try:
                subject, text = self._words(req, "open")
                await self._mail_all(req, req["namespace_id"], "open", self.members(req["namespace_id"]), subject, text)
                self.store.run("UPDATE requests SET mailed_at=? WHERE id=?", self.clock(), req["id"])          # after: a stop in between sends again
            finally:
                self._mailing.discard(req["id"])
        for req in self.store.all("SELECT * FROM requests WHERE kind='access' AND emergency=1 AND status IN ('open','ended') AND mailed_at IS NOT NULL"):
            admins = self.admins()
            if self.store.val("SELECT COUNT(DISTINCT user_id) FROM mail WHERE request_id=? AND what='emergency'", req["id"]) >= len(admins):
                continue
            d = self.details(req)
            text = (f"{d['by']['name']} ({d['by']['email']}) opened content in Wardroom alone, in an emergency, until {d['ends_at']} (UTC).\n\nThe reason given: "
                    f"{d['reason']}\n\nAnother administrator has to review it by {d['review_due']} (UTC), with a security key, in the unlock service: "
                    f"{self.public_url}/auth/unlock\nUntil then no further emergency unlock is possible.\n")
            await self._mail_all(req, ADMINS, "emergency", admins, "An emergency unlock in Wardroom", text)

    async def _tell_ended(self, req: dict) -> None:
        await self._write_notice(req, req["namespace_id"], "ended")
        subject, text = self._words(self._request(req["id"]), "ended")
        await self._mail_all(req, req["namespace_id"], "ended", self.members(req["namespace_id"]), subject, text)
        self.store.run("UPDATE requests SET ended_told_at=? WHERE id=?", self.clock(), req["id"])
        self._forget_keys_of(req["namespace_id"])

    async def _mail_all(self, req: dict, audience: str, moment: str, people: list[dict], subject: str, text: str) -> None:
        """Everybody on the list, whatever their status, and then on record who was told and how."""
        said = {}
        for p in people:                 # whoever was mailed already, before a stop, is not mailed twice
            done = self.store.val("SELECT outcome FROM mail WHERE request_id=? AND user_id=? AND what=? AND outcome='sent'", req["id"], p["id"], moment)
            said[p["id"]] = done or await self._mail(req["id"], p, moment, subject, text)
        self._update_mail(req, audience, moment, said)
        await self.record_later({"what": "people told", "request": req["id"], "moment": moment, "in_wardroom": "everybody with access to the notice",
                                 "by_mail": [{"id": p["id"], "name": p.get("name"), "email": p.get("email"), "status": p.get("status"), "outcome": said[p["id"]]}
                                             for p in people]})

    async def _mail(self, request_id: str, person: dict, what: str, subject: str, text: str) -> str:
        if self.mailer is None:
            outcome = mail_module.NOT_SET
        elif not person.get("email"):
            outcome = "No email was sent: Wardroom has no address for you."
        else:
            try:
                await asyncio.to_thread(self.mailer.send, person["email"], subject, text)
                outcome = "sent"
            except mail_module.MailFailed as e:
                outcome = f"The email could not be sent: {e}."
        self.store.run("INSERT INTO mail (request_id, user_id, what, address, outcome, at) VALUES (?, ?, ?, ?, ?, ?)", request_id, person["id"], what,
                       person.get("email"), outcome, self.clock())
        return outcome

    def _notice_id(self, grant: str, audience: str) -> str:
        return "an_" + hashlib.sha256(f"{grant}|{audience}".encode()).hexdigest()[:20]

    async def _put_notice(self, nid: str, namespace: str | None, grant: str, kind: str, at: str, details: dict,
                          ends_at: str | None = None, ended_at: str | None = None, due_at: str | None = None) -> str:
        """The one row this service writes in the main database: encrypted under the namespace's own key (or the install's, for
        administrators), as the main server would."""
        scope = await self.ring.open_personal(namespace or INSTALL)
        sealed = scope.encrypt("access_notices", nid, "details", json.dumps(details, sort_keys=True))
        conn = self._notices_conn()
        try:
            conn.execute("INSERT INTO access_notices (id, namespace_id, audience, grant_id, kind, at, ends_at, ended_at, due_at, details) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, ends_at=excluded.ends_at, "
                         "ended_at=excluded.ended_at, due_at=excluded.due_at, details=excluded.details",
                         (nid, namespace, "" if namespace else ADMINS, grant, kind, at, ends_at, ended_at, due_at, sealed))
        finally:
            conn.close()
        return nid

    async def _write_notice(self, req: dict, audience: str, moment: str = "") -> str:
        d = self.details(req)
        namespace = None if audience == ADMINS else req["namespace_id"]
        if audience == ADMINS:
            kind, d = ("reviewed" if req["reviewed_at"] else "emergency"), {k: v for k, v in d.items() if k not in ("opened", "searches")}
        else:
            kind = "ended" if req["status"] == "ended" or moment == "ended" else "open"
        return await self._put_notice(self._notice_id(req["id"], audience), namespace, req["id"], kind, d["opened_at"] or stamp(self.clock()), d,
                                      d["ends_at"], d["ended_at"], d["review_due"] if audience == ADMINS and not req["reviewed_at"] else None)

    async def _alert(self, grant: str, kind: str, details: dict, subject: str, text: str) -> None:
        """Every administrator, in Wardroom and by mail, whatever their status: of keys registered, vouched for or forgotten."""
        nid = self._notice_id(grant, ADMINS)
        await self._put_notice(nid, None, grant, kind, stamp(self.clock()), details)
        said = {}
        for a in self.admins():
            said[a["id"]] = await self._mail(grant, a, kind, subject, text)
        scope = await self.ring.open_personal(INSTALL)
        conn = self._notices_conn()
        try:
            conn.execute("UPDATE access_notices SET mail=? WHERE id=?", (scope.encrypt("access_notices", nid, "mail", json.dumps({kind: said}, sort_keys=True)), nid))
        finally:
            conn.close()

    def _update_mail(self, req: dict, audience: str, moment: str, said: dict) -> None:
        namespace = None if audience == ADMINS else req["namespace_id"]
        nid = self._notice_id(req["id"], audience)
        scope = self.ring.open_now(namespace or INSTALL, PERSONAL, namespace or INSTALL)
        conn = self._notices_conn()
        try:
            row = conn.execute("SELECT mail FROM access_notices WHERE id=?", (nid,)).fetchone()
            if row is None:
                return
            mailed = json.loads(scope.decrypt("access_notices", nid, "mail", row[0])) if row[0] else {}
            mailed[moment] = said
            conn.execute("UPDATE access_notices SET mail=? WHERE id=?", (scope.encrypt("access_notices", nid, "mail", json.dumps(mailed, sort_keys=True)), nid))
        finally:
            conn.close()

    # ------------------------------------------------------------------ what administrators see here
    def describe(self, req: dict) -> dict:
        d = self.details(req)
        renewal = self.store.one("SELECT * FROM requests WHERE kind='renewal' AND of_request=? AND status='waiting'", req["id"])
        d.update({"id": req["id"], "kind": req["kind"], "status": req["status"], "made_at": stamp(req["made_at"]),
                  "lapses_at": stamp(req["made_at"] + LAPSE_SECONDS) if req["status"] == "waiting" else None,
                  "hold_requested": {"case": req["hold_case"], "days": req["hold_days"], "approved_by": self.named(req, req["hold_by"])} if req["hold_case"] else None,
                  "renewal": {"id": renewal["id"], "by": self.named(renewal, renewal["by_id"]), "case": renewal["hold_case"], "days": renewal["hold_days"]} if renewal else None,
                  "disabled_lately": self.disabled_lately(req["namespace_id"], req["by_id"]) if req["status"] == "waiting" else [],
                  "opened": self.opened(req["id"]), "searches": self.searches(req["id"]),
                  "mail": self.store.all("SELECT user_id, what, outcome, at FROM mail WHERE request_id=? ORDER BY id", req["id"])})
        return d

    def requests(self) -> list[dict]:
        self.tick_now()
        return [self.describe(r) for r in self.store.all("SELECT * FROM requests WHERE kind='access' AND status != 'failed' ORDER BY made_at DESC, rowid DESC LIMIT 200")]

    def waiting_keys(self) -> list[dict]:
        return [{**k, "for": self.person(k["user_id"])} for k in self.store.all(
            "SELECT credential_id, user_id, label, added_at, key_hash FROM keys WHERE state='pending' ORDER BY added_at, rowid")]
