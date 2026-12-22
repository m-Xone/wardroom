"""What the unlock service does: requests, signatures, the log outside, opening and closing access, and telling people.

Every act that matters is signed with a security key over the act itself (webauthn.py), and is in the log outside
(outlog.py) before it takes effect. The order is always: check, log, tell, then open. If the log does not confirm an
entry, or the notice cannot be written, nothing opens and nothing is stored as if it had.

    request         an administrator asks for one namespace or one thread, 15 minutes to 8 hours (1 hour unless said),
                    with a reason; optionally an export, which has to be named here; optionally a delay of the notice for
                    a legal hold, with a case reference, up to 90 days
    approve         another administrator, who is not the requester and not a member of the namespace, within 24 hours
    approve-hold    the delay's own approval, by such an administrator, as a second signature
    emergency       one administrator alone, for up to an hour, never with a delay. All administrators are alerted at once.
                    Another reviews it within three days; until then there is no further emergency unlock
    renew           a delay goes on for up to another 90 days, with the same two signatures as at first
    view            the requester signs once more to see what was approved, for as long as it is open

Members of the namespace are told in Wardroom (a row of `access_notices` in the main database, which is the only thing this
service writes there) and by email, when access opens and, with what was read, when it ends. The names of the
administrators are in both.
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
from ..upgrade import ADMIN_UNLOCK
from ..sessions import ABSOLUTE_SECONDS, IDLE_SECONDS, SKEW_SECONDS, hash_of
from . import webauthn
from .outlog import NotRecorded, Sink
from .store import Store
from .view import ScopedView

log = logging.getLogger("wardroom")
MIN_MINUTES, DEFAULT_MINUTES, MAX_MINUTES, EMERGENCY_MINUTES = 15, 60, 480, 60
LAPSE_SECONDS = 24 * 3600
HOLD_DAYS = 90
REVIEW_SECONDS = 3 * 86_400
DRAFT_SECONDS = 600
INSTALL, ADMINS = "@install", "@admin"


class Refused(ValueError):
    """A sentence for the administrator: why nothing was done."""


def stamp(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class Place:
    """Where the page is, which every signature is checked against."""
    origin: str
    rp_id: str


class Unlock:
    def __init__(self, db_path: Path, store: Store, ring: Keyring, sink: Sink, place: Place, mailer: mail_module.Mailer | None,
                 public_url: str, clock: Callable[[], float] = time.time):
        self.db_path, self.store, self.ring, self.sink, self.place, self.mailer = db_path, store, ring, sink, place, mailer
        self.public_url, self.clock = public_url, clock
        self.main = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None, check_same_thread=False)
        self.main.row_factory = sqlite3.Row
        self.main.execute("PRAGMA busy_timeout=5000")
        self.main.execute("PRAGMA query_only=ON")
        version = self.main.execute("PRAGMA user_version").fetchone()[0]
        if version < ADMIN_UNLOCK or not self._main_one("SELECT 1 FROM sqlite_master WHERE name='access_notices'"):
            raise RuntimeError("The main database is older than this unlock service. Start Wardroom of the same version once, then this.")
        self._sending = asyncio.Lock()
        self._views: dict[str, ScopedView] = {}

    def close(self) -> None:
        for v in self._views.values():
            v.close()
        self.main.close()

    # ------------------------------------------------------------------ the main database, read-only
    def _main_all(self, sql: str, *params: Any) -> list[dict]:
        return [dict(r) for r in self.main.execute(sql, params).fetchall()]

    def _main_one(self, sql: str, *params: Any) -> dict | None:
        row = self.main.execute(sql, params).fetchone()
        return dict(row) if row else None

    def who(self, session_id: str) -> dict | None:
        """The person whose session this is, if it is good now. Read, never touched: using this service does not keep a session alive."""
        row = self._main_one("SELECT u.id, u.name, u.email, u.role, s.created_at, s.last_used_at FROM sessions s JOIN users u ON u.id=s.user_id "
                             "WHERE s.id_hash=? AND u.status='active'", hash_of(session_id or ""))
        now = self.clock()
        if not row or now - row["created_at"] >= ABSOLUTE_SECONDS or now - row["last_used_at"] >= IDLE_SECONDS or \
                max(row["created_at"], row["last_used_at"]) - now > SKEW_SECONDS:
            return None
        return {"id": row["id"], "name": row["name"] or "", "email": row["email"] or "", "role": row["role"]}

    def person(self, user_id: str) -> dict:
        row = self._main_one("SELECT id, name, email, role, status FROM users WHERE id=?", user_id)
        return {"id": user_id, "name": (row or {}).get("name") or user_id}

    def people(self) -> dict:
        """Whom there is to choose from. Names of namespaces are encrypted and not shown: people are, and who is in what."""
        users = self._main_all("SELECT id, name, email, role, status FROM users WHERE status='active' ORDER BY name")
        spaces = self._main_all("SELECT n.id, n.kind, n.created_at, group_concat(m.user_id) AS members FROM namespaces n "
                                "LEFT JOIN members m ON m.namespace_id=n.id GROUP BY n.id ORDER BY n.kind, n.created_at")
        for s in spaces:
            s["members"] = sorted((s["members"] or "").split(",")) if s["members"] else []
        return {"people": users, "namespaces": spaces}

    def members(self, namespace_id: str) -> list[dict]:
        return self._main_all("SELECT u.id, u.name, u.email FROM members m JOIN users u ON u.id=m.user_id WHERE m.namespace_id=? AND u.status='active'",
                              namespace_id)

    def admins(self) -> list[dict]:
        return self._main_all("SELECT id, name, email FROM users WHERE role='admin' AND status='active'")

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
    def keys_of(self, user_id: str) -> list[dict]:
        return self.store.all("SELECT credential_id, label, alg, added_at FROM keys WHERE user_id=? ORDER BY added_at", user_id)

    def _admin(self, me: dict | None) -> dict:
        if not me:
            raise PermissionError("Not signed in.")
        if me["role"] != "admin":
            raise PermissionError("Only an administrator can use the unlock service.")
        return me

    def begin_key(self, me: dict, label: str) -> dict:
        """What the page passes to navigator.credentials.create(). A further key has to be vouched for with one there already."""
        self._admin(me)
        label = " ".join(str(label or "").split())[:60] or "Security key"
        cid, challenge = "ch_" + secrets.token_hex(12), secrets.token_bytes(32)
        have = self.keys_of(me["id"])
        vouch = {"act": "add-key", "by": me["id"], "draft": cid} if have else None
        self.store.run("INSERT INTO challenges (id, user_id, challenge, expires, data) VALUES (?, ?, ?, ?, ?)", cid, me["id"], challenge,
                       self.clock() + DRAFT_SECONDS, json.dumps({"label": label, "vouch": vouch}))
        out = {"draft": cid, "create": {
            "challenge": webauthn.b64u(challenge), "rp": {"id": self.place.rp_id, "name": "Wardroom unlock"},
            "user": {"id": webauthn.b64u(me["id"].encode()), "name": me["email"] or me["id"], "displayName": me["name"] or me["id"]},
            "pubKeyCredParams": [{"type": "public-key", "alg": a} for a in webauthn.ALGORITHMS], "attestation": "none", "timeout": 120_000,
            "authenticatorSelection": {"userVerification": "required", "residentKey": "discouraged"},
            "excludeCredentials": [{"type": "public-key", "id": k["credential_id"]} for k in have]}}
        if vouch:
            out["vouch"] = self._get_options(me["id"], webauthn.digest(vouch))
        return out

    def _get_options(self, user_id: str, challenge: bytes) -> dict:
        return {"challenge": webauthn.b64u(challenge), "rpId": self.place.rp_id, "userVerification": "required", "timeout": 120_000,
                "allowCredentials": [{"type": "public-key", "id": k["credential_id"]} for k in self.keys_of(user_id)]}

    async def finish_key(self, me: dict, draft: str, answer: dict, vouch: dict | None = None) -> dict:
        self._admin(me)
        found = self._draft(me, draft)
        data = json.loads(found["data"])
        if data["vouch"]:
            if not vouch:
                raise Refused("You have a security key already. Use it to vouch for the new one.")
            self._verify(me, data["vouch"], vouch)
        made = webauthn.register(answer, found["challenge"], self.place.rp_id, self.place.origin)
        cid = webauthn.b64u(made.credential_id)
        if self.store.val("SELECT 1 FROM keys WHERE credential_id=?", cid):
            raise Refused("This security key is registered already.")
        await self.record({"what": "security key added", "by": self.person(me["id"]), "credential": cid, "label": data["label"],
                           "vouched": bool(data["vouch"])})
        self.store.run("INSERT INTO keys (credential_id, user_id, label, alg, public_key, count, added_at, vouched_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       cid, me["id"], data["label"], made.key.alg, made.key.der, made.count, self.clock(), (vouch or {}).get("id"))
        self.store.run("DELETE FROM challenges WHERE id=?", draft)
        return {"credential_id": cid, "label": data["label"]}

    async def forget_keys(self, user_id: str, reason: str) -> int:
        """For whoever runs this service, when somebody lost their keys: from the command line, never from a page."""
        await self.record({"what": "security keys forgotten", "about": self.person(user_id), "reason": reason})
        return self.store.run("DELETE FROM keys WHERE user_id=?", user_id).rowcount

    # ------------------------------------------------------------------ signing
    def _draft(self, me: dict, draft: str) -> dict:
        found = self.store.one("SELECT * FROM challenges WHERE id=?", str(draft))
        if not found or found["user_id"] != me["id"]:
            raise Refused("That is not something you were asked to sign. Start again.")
        if found["expires"] < self.clock():
            self.store.run("DELETE FROM challenges WHERE id=?", draft)
            raise Refused("More than ten minutes passed since this was prepared. Start again.")
        return found

    def _verify(self, me: dict, act: dict, answer: dict) -> dict:
        """Whether `me` signed exactly `act` with one of their keys. Returns the key's row; Refused says what is wrong."""
        if not isinstance(answer, dict):
            raise Refused("There is no signature.")
        key = self.store.one("SELECT * FROM keys WHERE credential_id=?", str(answer.get("id")))
        if not key or key["user_id"] != me["id"]:
            raise Refused("That security key is not registered to you here.")
        challenge = webauthn.digest(act)
        try:
            count = webauthn.check(answer, challenge, self.place.rp_id, self.place.origin, webauthn.PublicKey(key["alg"], key["public_key"]), key["count"])
        except webauthn.Refused as e:
            raise Refused(str(e)) from None
        if self.store.val("SELECT 1 FROM signatures WHERE digest=? AND credential_id=?", challenge.hex(), key["credential_id"]):
            raise Refused("This was signed and used once already.")
        self.store.run("UPDATE keys SET count=? WHERE credential_id=?", count, key["credential_id"])
        key["signed"] = (challenge.hex(), webauthn.canonical(act), json.dumps(answer, sort_keys=True))
        return key

    def _keep_signature(self, me: dict, key: dict) -> None:
        digest, act, answer = key["signed"]
        self.store.run("INSERT INTO signatures (digest, act, user_id, credential_id, answer, at) VALUES (?, ?, ?, ?, ?, ?)",
                       digest, act, me["id"], key["credential_id"], answer, self.clock())

    def prepare(self, me: dict, what: dict) -> dict:
        """An act for `me` to sign, kept for ten minutes: {draft, act, sign}, where `sign` is for navigator.credentials.get()."""
        self._admin(me)
        if not self.keys_of(me["id"]):
            raise Refused("Register a security key first.")
        self.tick_now()
        kind = what.get("act")
        draft = "dr_" + secrets.token_hex(12)
        if kind == "request":
            act = self._request_act(me, what, draft)
        elif kind in ("approve", "approve-hold", "review", "view", "approve-renewal"):
            req = self._request(str(what.get("request")))
            act = {"act": kind, "request": req["id"], "digest": req["digest"], "by": me["id"], "draft": draft}
            if kind == "review":
                act["note"] = " ".join(str(what.get("note") or "").split())[:2000]
                if not act["note"]:
                    raise Refused("Say what the review found.")
            self._may(me, kind, req)
        elif kind == "renew":
            req = self._request(str(what.get("request")))
            if req["kind"] != "access" or req["held_until"] is None or req["told_at"]:
                raise Refused("Only a notice that is being delayed can have its delay renewed.")
            act = {"act": "renew", "request": req["id"], "digest": req["digest"], "by": me["id"], "draft": draft, **self._hold(what)}
            self._may(me, "renew", req)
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
        return {"act": "request", "id": "un_" + draft[3:], "by": me["id"], "by_name": me["name"], "namespace": namespace, "thread": thread,
                "minutes": minutes, "reason": reason, "export": bool(what.get("export")), "emergency": emergency, "hold": hold,
                "made_at": stamp(self.clock()), "draft": draft}

    def _no_open_emergency(self) -> None:
        pending = self.store.one("SELECT * FROM requests WHERE emergency=1 AND status IN ('open','ended') AND reviewed_at IS NULL")
        if pending:
            raise Refused(f"The emergency unlock by {self.person(pending['by_id'])['name']} on {stamp(pending['opened_at'])[:16].replace('T', ' ')} UTC "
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
            if not req["emergency"] or req["reviewed_at"]:
                raise Refused("There is no emergency unlock to review here.")
            if me["id"] == req["by_id"]:
                raise Refused("The review has to be done by another administrator.")
        elif kind == "view":
            if me["id"] != req["by_id"]:
                raise Refused("Only the administrator who asked for it can read what was approved.")
            self._still_open(req)

    def _renewal(self, req: dict) -> dict:
        found = self.store.one("SELECT * FROM requests WHERE kind='renewal' AND of_request=? AND status='waiting' ORDER BY made_at DESC", req["id"])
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
        found = self._draft(me, draft)
        act = json.loads(found["data"])
        key = self._verify(me, act, answer)
        kind = act["act"]
        if kind == "request":
            out = await self._requested(me, act, key)
        elif kind == "view":
            req = self._request(act["request"])
            self._may(me, "view", req)
            await self.record({"what": "view opened", "request": req["id"], "by": self.person(me["id"]), "signature": key["signed"][0]})
            self._keep_signature(me, key)
            token = secrets.token_urlsafe(32)
            self.store.run("INSERT INTO views (token_hash, request_id, user_id, expires) VALUES (?, ?, ?, ?)",
                           hashlib.sha256(token.encode()).hexdigest(), req["id"], me["id"], req["ends_at"])
            out = {"view": token, "request": self.describe(req)}
        else:
            req = self._request(act["request"])
            if act["digest"] != req["digest"]:
                raise Refused("The request changed since this was prepared. Start again.")
            self._may(me, kind, req)
            out = await getattr(self, "_" + kind.replace("-", "_"))(me, act, req, key)
        self.store.run("DELETE FROM challenges WHERE id=?", draft)
        return out

    async def _requested(self, me: dict, act: dict, key: dict) -> dict:
        if act["emergency"]:
            self._no_open_emergency()
        digest = key["signed"][0]
        await self.record({"what": "emergency unlock asked" if act["emergency"] else "unlock asked", "request": act["id"], "by": self.person(me["id"]),
                           "scope": {"namespace": act["namespace"], "thread": act["thread"]}, "minutes": act["minutes"], "reason": act["reason"],
                           "export": act["export"], "hold": act["hold"], "signature": digest})
        hold = act["hold"] or {}
        self.store.run("INSERT INTO requests (id, kind, act, digest, by_id, namespace_id, thread_id, minutes, emergency, export, hold_case, hold_days, made_at, status) "
                       "VALUES (?, 'access', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'waiting')", act["id"], webauthn.canonical(act), digest, me["id"], act["namespace"],
                       act["thread"], act["minutes"], int(act["emergency"]), int(act["export"]), hold.get("case"), hold.get("days"), self.clock())
        self._keep_signature(me, key)
        req = self._request(act["id"])
        if act["emergency"]:
            await self._open(req, None)
        return self.describe(self._request(act["id"]))

    async def _approve(self, me: dict, act: dict, req: dict, key: dict) -> dict:
        if req["hold_case"] and not req["hold_by"]:
            await self.record({"what": "unlock approved, waiting for the delay's own approval", "request": req["id"], "by": self.person(me["id"]),
                               "signature": key["signed"][0]})
            self.store.run("UPDATE requests SET approved_by=?, approved_at=? WHERE id=? AND status='waiting'", me["id"], self.clock(), req["id"])
        else:
            await self._open({**req, "approved_by": me["id"]}, key)
        self._keep_signature(me, key)
        return self.describe(self._request(req["id"]))

    async def _approve_hold(self, me: dict, act: dict, req: dict, key: dict) -> dict:
        if req["approved_by"]:
            await self._open({**req, "hold_by": me["id"]}, key)
        else:
            await self.record({"what": "delay of the notice approved, waiting for the unlock's approval", "request": req["id"], "by": self.person(me["id"]),
                               "case": req["hold_case"], "days": req["hold_days"], "signature": key["signed"][0]})
            self.store.run("UPDATE requests SET hold_by=? WHERE id=?", me["id"], req["id"])
        self._keep_signature(me, key)
        return self.describe(self._request(req["id"]))

    async def _open(self, req: dict, key: dict | None) -> None:
        """Log, tell, open: in that order, and not at all unless each step holds."""
        now = self.clock()
        if req["status"] != "waiting":
            raise Refused(f"This request is {req['status']}.")
        if now - req["made_at"] > LAPSE_SECONDS:
            raise Refused("More than 24 hours passed without an approval, so the request lapsed. Ask again.")
        ends = now + req["minutes"] * 60
        held = now + req["hold_days"] * 86_400 if req["hold_case"] else None
        await self.record({"what": "emergency access opened" if req["emergency"] else "access opened", "request": req["id"],
                           "by": self.person(req["by_id"]), "approved_by": self.person(req["approved_by"]) if req["approved_by"] else None,
                           "hold_approved_by": self.person(req["hold_by"]) if req["hold_by"] else None, "reason": json.loads(req["act"])["reason"],
                           "scope": {"namespace": req["namespace_id"], "thread": req["thread_id"]}, "until": stamp(ends),
                           "notice": f"delayed until {stamp(held)} for case {req['hold_case']}" if held else "given now",
                           **({"signature": key["signed"][0]} if key else {})})
        opened = {**req, "status": "open", "opened_at": now, "ends_at": ends, "held_until": held}
        if not held:
            await self._tell(opened, "open")
        if req["emergency"]:
            await self._alert_admins(opened)
        self.store.run("UPDATE requests SET status='open', opened_at=?, ends_at=?, held_until=?, told_at=?, approved_by=?, approved_at=COALESCE(approved_at, ?), "
                       "hold_by=? WHERE id=? AND status='waiting'", now, ends, held, None if held else now, req["approved_by"], now, req["hold_by"], req["id"])

    async def _review(self, me: dict, act: dict, req: dict, key: dict) -> dict:
        await self.record({"what": "emergency unlock reviewed", "request": req["id"], "by": self.person(me["id"]), "note": act["note"], "signature": key["signed"][0]})
        self.store.run("UPDATE requests SET reviewed_by=?, reviewed_at=?, review_note=? WHERE id=?", me["id"], self.clock(), act["note"], req["id"])
        self._keep_signature(me, key)
        await self._write_notice(self._request(req["id"]), ADMINS)
        return self.describe(self._request(req["id"]))

    async def _renew(self, me: dict, act: dict, req: dict, key: dict) -> dict:
        await self.record({"what": "renewal of the delay asked", "request": req["id"], "by": self.person(me["id"]), "case": act["case"], "days": act["days"],
                           "signature": key["signed"][0]})
        self.store.run("UPDATE requests SET status='lapsed' WHERE kind='renewal' AND of_request=? AND status='waiting'", req["id"])
        self.store.run("INSERT INTO requests (id, kind, act, digest, by_id, namespace_id, thread_id, minutes, emergency, export, hold_case, hold_days, made_at, status, of_request) "
                       "VALUES (?, 'renewal', ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?, 'waiting', ?)", "rn_" + act["draft"][3:], webauthn.canonical(act), key["signed"][0],
                       me["id"], req["namespace_id"], req["thread_id"], act["case"], act["days"], self.clock(), req["id"])
        self._keep_signature(me, key)
        return self.describe(req)

    async def _approve_renewal(self, me: dict, act: dict, req: dict, key: dict) -> dict:
        renewal = self._renewal(req)
        if me["id"] == renewal["by"]:
            raise Refused("The approval has to come from another administrator than the one who asked.")
        row = renewal["row"]
        if self.clock() - row["made_at"] > LAPSE_SECONDS:
            raise Refused("More than 24 hours passed without an approval, so the renewal lapsed. Ask again.")
        until = max(req["held_until"] or 0, self.clock()) + renewal["days"] * 86_400
        until = min(until, self.clock() + HOLD_DAYS * 86_400)
        await self.record({"what": "delay of the notice renewed", "request": req["id"], "asked_by": self.person(renewal["by"]), "by": self.person(me["id"]),
                           "case": renewal["case"], "until": stamp(until), "signature": key["signed"][0]})
        self.store.run("UPDATE requests SET status='done', approved_by=?, approved_at=? WHERE id=?", me["id"], self.clock(), row["id"])
        self.store.run("UPDATE requests SET held_until=?, hold_case=? WHERE id=?", until, renewal["case"], req["id"])
        self._keep_signature(me, key)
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
        row = self.store.one("SELECT * FROM views WHERE token_hash=?", hashlib.sha256(str(token or "").encode()).hexdigest())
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
        """Rows of the approved scope. The log has the list of every record in them before they are returned."""
        req, view = self._viewing(me, token)
        await self._warm(req)
        try:
            if what == "kinds":
                return {"kinds": view.kinds(), "request": self.describe(req)}
            if what == "search":
                rows = view.search(str(params.get("q") or ""))
            elif what == "export":
                if not req["export"]:
                    raise PermissionError("An export has to be named in the request. Ask again, with it.")
                rows = [{"kind": k, **r} for k in view.kinds() for r in view.rows(k)]
            else:
                rows = view.rows(str(params.get("kind")), params.get("thread_id"), params.get("agent_id"))
        except CryptoError as e:
            log.warning("unlock %s: a record could not be read: %s", req["id"], e)
            raise Refused("Something in scope cannot be read (it was damaged, or is not part of what was approved). Nothing of it is shown.") from None
        records = [r["record"] for r in rows]
        if records:
            await self.record({"what": "records read", "request": req["id"], "by": self.person(me["id"]), "how": what,
                               **({"query": str(params.get("q"))[:200]} if what == "search" else {}), "records": records})
            self.store.run("INSERT INTO reads (request_id, at, what, records) VALUES (?, ?, ?, ?)", req["id"], self.clock(), what,
                           json.dumps(records))
        return {"rows": rows}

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
            await self._tell(req, "ended")               # also again, if the key service or the database was away when it ended
            self.store.run("UPDATE requests SET ended_told_at=? WHERE id=?", self.clock(), req["id"])
        await self.catch_up()

    async def _close(self, req: dict, by: dict | None) -> None:
        """Access ends at once, whether or not the log answers: ending takes nothing from anybody. Its entry goes out when it can."""
        now = self.clock()
        if self.store.run("UPDATE requests SET status='ended', ended_at=? WHERE id=? AND status='open'", now, req["id"]).rowcount == 0:
            return
        view = self._views.pop(req["id"], None)
        if view:
            view.close()
        self.store.run("DELETE FROM views WHERE request_id=?", req["id"])
        opened = self.opened(req["id"])
        try:
            await self.record({"what": "access ended", "request": req["id"], "by": self.person(by["id"]) if by else "the time was up",
                               "records": [r[:2] for r in opened]})
        except NotRecorded:
            pass                                 # it is in the chain, and goes out before anything new can open
        req = self._request(req["id"])
        if req["told_at"]:
            try:
                await self._tell(req, "ended")
                self.store.run("UPDATE requests SET ended_told_at=? WHERE id=?", self.clock(), req["id"])
            except Exception as e:                   # the next tick tries again; access is closed whatever happens here
                log.warning("unlock %s ended, and telling the people concerned failed for now: %s", req["id"], e)

    async def _release(self, req: dict) -> None:
        """A delayed notice is due: everything that would have been said, said now, and the delay with it."""
        try:
            await self.record({"what": "delayed notice given", "request": req["id"], "case": req["hold_case"]})
        except NotRecorded:
            pass
        await self._tell(req, "open" if req["status"] == "open" else "ended")
        self.store.run("UPDATE requests SET told_at=?, ended_told_at=CASE WHEN status='ended' THEN ? ELSE ended_told_at END WHERE id=?",
                       self.clock(), self.clock(), req["id"])

    # ------------------------------------------------------------------ telling people
    def details(self, req: dict) -> dict:
        act = json.loads(req["act"])
        return {"request": req["id"], "by": self.person(req["by_id"]), "approved_by": self.person(req["approved_by"]) if req["approved_by"] else None,
                "emergency": bool(req["emergency"]), "reason": act["reason"], "scope": {"namespace": req["namespace_id"], "thread": req["thread_id"]},
                "minutes": req["minutes"], "export": bool(req["export"]), "opened_at": stamp(req["opened_at"]) if req["opened_at"] else None,
                "ends_at": stamp(req["ends_at"]) if req["ends_at"] else None, "ended_at": stamp(req["ended_at"]) if req["ended_at"] else None,
                "held": {"case": req["hold_case"], "until": stamp(req["held_until"])} if req["held_until"] else None,
                "reviewed": {"by": self.person(req["reviewed_by"]), "note": req["review_note"]} if req["reviewed_at"] else None,
                "review_due": stamp(req["opened_at"] + REVIEW_SECONDS) if req["emergency"] and req["opened_at"] else None,
                "opened": self.opened(req["id"]) if req["status"] == "ended" else []}

    async def _tell(self, req: dict, moment: str) -> None:
        """The row in the main database first: if it cannot be written, the caller does not go on. Then the mail."""
        mailed = await self._write_notice(req, req["namespace_id"], moment)
        sent = {}
        who = self.members(req["namespace_id"])
        d = self.details(req)
        names = d["by"]["name"] + (f", approved by {d['approved_by']['name']}" if d["approved_by"] else ", alone, in an emergency")
        where = "one of your threads" if req["thread_id"] else "a namespace you are in"
        if moment == "open":
            subject = "An administrator can read your content in Wardroom"
            text = (f"{names}, opened {where} to read, from {d['opened_at']} until {d['ends_at']} (UTC).\n\nThe reason given: {d['reason']}\n\n"
                    f"{'A delay of this notice was approved for a legal case (' + req['hold_case'] + '). ' if req['hold_case'] else ''}"
                    f"When it ends you will be told what was read. Wardroom shows the same under Settings, Who read what: {self.public_url}/#/settings/supervised\n")
        else:
            opened = d["opened"]
            listing = "\n".join(f"  {at}  {table} {rid}" for table, rid, at in opened) or "  nothing"
            subject = "What an administrator read in Wardroom"
            text = (f"The access that {names}, had to {where} ended at {d['ended_at']} (UTC).\n\nThe reason given: {d['reason']}\n\n"
                    f"What was opened ({len(opened)} records):\n{listing}\n\nWardroom shows the same, with titles, under Settings, Who read what: "
                    f"{self.public_url}/#/settings/supervised\n")
        for person in who:
            sent[person["id"]] = await self._mail(req["id"], person, moment, subject, text)
        mailed[moment] = sent
        self._update_mail(req, req["namespace_id"], mailed)

    async def _alert_admins(self, req: dict) -> None:
        mailed = await self._write_notice(req, ADMINS, "emergency")
        d = self.details(req)
        text = (f"{d['by']['name']} opened content in Wardroom alone, in an emergency, until {d['ends_at']} (UTC).\n\nThe reason given: {d['reason']}\n\n"
                f"Another administrator has to review it by {d['review_due']} (UTC), with a security key, in the unlock service: {self.public_url}/unlock/\n"
                "Until then no further emergency unlock is possible.\n")
        mailed["emergency"] = {a["id"]: await self._mail(req["id"], a, "emergency", "An emergency unlock in Wardroom", text) for a in self.admins()}
        self._update_mail(req, ADMINS, mailed)

    async def _mail(self, request_id: str, person: dict, what: str, subject: str, text: str) -> str:
        if self.mailer is None:
            outcome = mail_module.NOT_SET
        else:
            try:
                await asyncio.to_thread(self.mailer.send, person.get("email") or "", subject, text)
                outcome = "sent"
            except mail_module.MailFailed as e:
                outcome = f"The email could not be sent: {e}."
        self.store.run("INSERT INTO mail (request_id, user_id, what, address, outcome, at) VALUES (?, ?, ?, ?, ?, ?)", request_id, person["id"], what,
                       person.get("email"), outcome, self.clock())
        return outcome

    def _notice_id(self, req: dict, audience: str) -> str:
        return "an_" + hashlib.sha256(f"{req['id']}|{audience}".encode()).hexdigest()[:20]

    async def _write_notice(self, req: dict, audience: str, moment: str = "") -> dict:
        """The one row this service writes in the main database: encrypted under the namespace's own key (or the install's, for
        administrators), as the main server would. Returns what was said of mail so far."""
        d = self.details(req)
        namespace = None if audience == ADMINS else req["namespace_id"]
        nid = self._notice_id(req, audience)
        kind = ("reviewed" if req["reviewed_at"] else "emergency") if audience == ADMINS else ("ended" if req["status"] == "ended" or moment == "ended" else "open")
        if audience == ADMINS:
            d = {k: v for k, v in d.items() if k not in ("opened",)}
        scope = await self.ring.open_personal(namespace or INSTALL)
        details = scope.encrypt("access_notices", nid, "details", json.dumps(d, sort_keys=True))
        conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=10)
        try:
            row = conn.execute("SELECT mail FROM access_notices WHERE id=?", (nid,)).fetchone()
            conn.execute("INSERT INTO access_notices (id, namespace_id, audience, grant_id, kind, at, ends_at, ended_at, due_at, details) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, ends_at=excluded.ends_at, "
                         "ended_at=excluded.ended_at, due_at=excluded.due_at, details=excluded.details",
                         (nid, namespace, audience if audience == ADMINS else "", req["id"], kind, d["opened_at"] or stamp(self.clock()), d["ends_at"],
                          d["ended_at"], d["review_due"] if audience == ADMINS and not req["reviewed_at"] else None, details))
        finally:
            conn.close()
        mail = json.loads(scope.decrypt("access_notices", nid, "mail", row[0])) if row and row[0] else {}
        return mail

    def _update_mail(self, req: dict, audience: str, mailed: dict) -> None:
        namespace = None if audience == ADMINS else req["namespace_id"]
        nid = self._notice_id(req, audience)
        scope = self.ring.open_now(namespace or INSTALL, PERSONAL, namespace or INSTALL)
        conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=10)
        try:
            conn.execute("UPDATE access_notices SET mail=? WHERE id=?", (scope.encrypt("access_notices", nid, "mail", json.dumps(mailed, sort_keys=True)), nid))
        finally:
            conn.close()

    # ------------------------------------------------------------------ what administrators see here
    def describe(self, req: dict) -> dict:
        d = self.details(req)
        d.update({"id": req["id"], "kind": req["kind"], "status": req["status"], "made_at": stamp(req["made_at"]),
                  "lapses_at": stamp(req["made_at"] + LAPSE_SECONDS) if req["status"] == "waiting" else None,
                  "hold_requested": {"case": req["hold_case"], "days": req["hold_days"], "approved_by": self.person(req["hold_by"]) if req["hold_by"] else None}
                  if req["hold_case"] else None,
                  "renewal": next(({"by": self.person(r["by_id"]), "case": r["hold_case"], "days": r["hold_days"]} for r in self.store.all(
                      "SELECT * FROM requests WHERE kind='renewal' AND of_request=? AND status='waiting'", req["id"])), None),
                  "opened": self.opened(req["id"]),
                  "mail": self.store.all("SELECT user_id, what, outcome, at FROM mail WHERE request_id=? ORDER BY id", req["id"])})
        return d

    def requests(self) -> list[dict]:
        self.tick_now()
        return [self.describe(r) for r in self.store.all("SELECT * FROM requests WHERE kind='access' ORDER BY made_at DESC LIMIT 200")]
