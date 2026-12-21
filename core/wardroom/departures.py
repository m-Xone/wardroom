"""People who left. 90 days after somebody was disabled, the key of their private namespace is destroyed, and what is left of it is
cleared away. What they did in shared namespaces stays, and so does their name on it.

    disabled        `users.data_until` says when. An administrator sees the date under People
    held            a legal hold (`legal_holds`): nothing is destroyed for as long as it is there
    enabled again   the date is gone, and nothing has happened
    destroyed       `users.data_destroyed_at`. If they come back later they get a new account

There is no way back from the last step, so it needs everything to be clear, and is left out if anything is not:

  * The date and the hold are in the key store as well. An older copy of the database, put back, may not know that somebody was
    enabled again or held. If the two do not agree on the date the days are counted anew; a hold in either of them holds.
  * Only days on which the service was there to count them are counted. It notes when it last looked, so that a clock that
    jumped, or a backup from long ago, moves every date on instead of making it pass.
  * All conditions are looked at again in the transaction in which it happens, so that nobody can be enabled or held in between.

The key goes first. From there on what remains is unreadable, and clearing it is taken up again until it is done.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from .crypto import CryptoError
from .db import Conflict, LOCAL, NotFound, drop_thread, now as stamp_now

if TYPE_CHECKING:
    from .app import App

DAY = 86_400
KEEP_SECONDS = 90 * DAY         # db.py counts from the upgrade with the same number
NOTICE_SECONDS = 7 * DAY        # after a hold was released, or time was lost, at least this much is left
GAP_SECONDS = 2 * DAY           # between two looks: longer, and the days in between do not count
SKEW_SECONDS = 3600
SETTLE_SECONDS = 3600           # after a start nothing is destroyed: whoever put a backup back has time to look
LOOKED, REMAINS = "people-looked", "remains"             # settings: when it last looked, and what is still to be cleared away
LEAVING, HOLD = "leaving:", "hold:"                 # facts of the key store, with the id of the user
FOLDER = re.compile(r"[A-Za-z0-9_-]+")
log = logging.getLogger("wardroom")


def stamp(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def when(text: object) -> float | None:
    """Seconds since 1970, or None for anything that is not a time with its zone."""
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        return t.timestamp() if t.tzinfo else None
    except (ValueError, OverflowError):
        return None


def clear(conn: sqlite3.Connection, user_id: str) -> tuple[int, int]:
    """Everything in the private namespace of somebody whose key is destroyed, in the caller's transaction. Folders and sandboxes are
    not in the database, so what there is of them is noted. Returns how many threads and how many items of memory there were."""
    threads = [r[0] for r in conn.execute("SELECT id FROM main.threads WHERE namespace_id=?", (user_id,)).fetchall()]
    row = conn.execute("SELECT value FROM main.settings WHERE key=?", (REMAINS,)).fetchone()
    remains = json.loads(row[0]) if row else {"folders": [], "sandboxes": []}
    remains["folders"] += [t for t in threads if t not in remains["folders"]]
    for thread in threads:
        remains["sandboxes"] += [dict(r) for r in conn.execute("SELECT * FROM main.sandboxes WHERE thread_id=? AND status != 'destroyed'", (thread,)).fetchall()]
        conn.execute("DELETE FROM main.egress_log WHERE thread_id=?", (thread,))
        drop_thread(conn, thread)
    conn.execute("DELETE FROM main.memory_events WHERE memory_id IN (SELECT id FROM main.memory WHERE namespace_id=?)", (user_id,))
    memory = conn.execute("DELETE FROM main.memory WHERE namespace_id=?", (user_id,)).rowcount
    for table in ("memory_log", "requests", "goal_parts", "goals", "members"):
        conn.execute(f"DELETE FROM main.{table} WHERE namespace_id=?", (user_id,))
    for table in ("user_settings", "sessions", "legal_holds"):
        conn.execute(f"DELETE FROM main.{table} WHERE user_id=?", (user_id,))
    conn.execute("DELETE FROM main.events WHERE owner_id=?", (user_id,))
    conn.execute("DELETE FROM main.namespaces WHERE id=? AND kind='private'", (user_id,))
    conn.execute("INSERT INTO main.settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (REMAINS, json.dumps(remains)))
    conn.execute("UPDATE main.users SET status='disabled', data_until=NULL, data_destroyed_at=? WHERE id=?", (stamp_now(), user_id))
    return len(threads), memory


class Departures:
    def __init__(self, app: "App"):
        self.app, self.db = app, app.db
        self.clock, self.uptime = time.time, time.monotonic
        self.began = self.uptime()
        self._said: set[str] = set()

    @property
    def store(self):
        """The key store, or None on an install without encryption, where nothing is ever destroyed."""
        return self.db.seal.ring.store if self.db.seal else None

    def _once(self, message: str, *args: object) -> None:
        text = message % args
        if text not in self._said:
            self._said.add(text)
            log.warning("%s", text)

    def _set_fact(self, name: str, value: str) -> None:
        if not self.store.set_fact(name, value, instead_of=self.store.fact(name)) and self.store.fact(name) != value:
            raise sqlite3.OperationalError("the key store was changed by something else in the same moment")

    def _destroyed(self, user_id: str) -> bool:
        key = self.store.user(user_id) if self.store else None
        return bool(key is not None and key["state"] == "destroyed" or self.db.val("SELECT data_destroyed_at FROM main.users WHERE id=?", user_id))

    # ------------------------------------------------------------------ what administrators do, inside a transaction of the caller's
    def disabled(self, user_id: str) -> None:
        """The days begin. Not again for somebody who is disabled already."""
        if self.db.val("SELECT data_until FROM main.users WHERE id=?", user_id) or self._destroyed(user_id):
            return
        try:
            self._count(user_id, self.clock())
        except (sqlite3.Error, CryptoError) as e:        # they are out all the same; the next look begins to count
            log.error("when the private data of %s is destroyed could not be noted: %s", user_id, e)

    def _count(self, user_id: str, since: float, until: float | None = None) -> None:
        text = stamp(until or since + KEEP_SECONDS)
        self.db.run("UPDATE users SET disabled_at=?, data_until=? WHERE id=?", stamp(since), text, user_id)
        if self.store:
            self._set_fact(LEAVING + user_id, text)

    def enabled(self, user_id: str) -> bool:
        """Nothing is destroyed. False for somebody whose data is gone already: the account cannot be used any more, and is
        let go of, so that they get a new one when they next sign in."""
        if self._destroyed(user_id):
            self.db.run("UPDATE users SET issuer=NULL, subject=NULL, data_destroyed_at=COALESCE(data_destroyed_at, ?) WHERE id=?", stamp_now(), user_id)
            return False
        if self.store:
            self.store.drop_fact(LEAVING + user_id)
        self.db.run("UPDATE users SET disabled_at=NULL, data_until=NULL WHERE id=?", user_id)
        return True

    def hold(self, user_id: str, by: str, reason: str) -> None:
        reason = " ".join((reason or "").split())[:500]
        if not reason:
            raise ValueError("a hold needs a reason, for whoever has to decide later whether it can be released")
        with self.db.tx():
            self._known(user_id)
            if self._destroyed(user_id):
                raise Conflict("Their private data has been destroyed already.")
            row = {"user_id": user_id, "set_by": by, "set_at": stamp(self.clock()), "reason": reason}
            if self.store:
                self._set_fact(HOLD + user_id, row["set_at"])
            self.db.run("DELETE FROM legal_holds WHERE user_id=?", user_id)
            try:
                self.db.insert("legal_holds", row)
            except CryptoError as e:                     # the reason needs their key. The hold does not
                log.error("the reason for the hold on %s could not be stored, and the hold is in force without: %s", user_id, e)
                self.db.insert("legal_holds", {**row, "reason": ""})
        log.info("%s has put a hold on the private data of %s", by, user_id)

    def release(self, user_id: str, by: str) -> None:
        with self.db.tx():
            self._known(user_id)
            if not self.held(user_id):
                raise NotFound(f"there is no hold on {user_id}")
            self.db.run("DELETE FROM legal_holds WHERE user_id=?", user_id)
            if self.store:
                self.store.drop_fact(HOLD + user_id)
            p, now = self._person(user_id), self.clock()
            since, until = when(p["disabled_at"]), when(p["data_until"])
            if p["status"] == "disabled" and since is not None and until is not None and until < now + NOTICE_SECONDS:
                self._count(user_id, since, now + NOTICE_SECONDS)
        log.info("%s has released the hold on the private data of %s", by, user_id)

    def _known(self, user_id: str) -> None:
        if user_id == LOCAL or not self.db.val("SELECT 1 FROM main.users WHERE id=?", user_id):
            raise NotFound(f"user {user_id} not found")

    def _person(self, user_id: str) -> dict | None:
        return self.db.one("SELECT * FROM main.users WHERE id=?", user_id)

    def held(self, user_id: str) -> bool:
        """From the table itself: what a namespace that rests has is left out of the engine's view."""
        return bool(self.db.val("SELECT 1 FROM main.legal_holds WHERE user_id=?", user_id)) or bool(self.store and self.store.fact(HOLD + user_id) is not None)

    def about(self, user_id: str) -> dict:
        """For administrators: `{data_until, data_destroyed_at, hold}`."""
        p = self._person(user_id) or {}
        waiting = self.store is not None and p.get("status") == "disabled" and not p.get("data_destroyed_at")
        out = {"data_until": p.get("data_until") if waiting else None, "data_destroyed_at": p.get("data_destroyed_at"), "hold": None}
        if self.held(user_id):
            row = self.db.one("SELECT set_by, set_at FROM main.legal_holds WHERE user_id=?", user_id) or {"set_by": None, "set_at": self.store.fact(HOLD + user_id)}
            try:
                reason = self.db.val("SELECT reason FROM legal_holds WHERE user_id=?", user_id) or None
            except CryptoError:
                reason = None
            out["hold"] = {"by": {"id": row["set_by"], "name": self.app.store.user_name(row["set_by"])} if row["set_by"] else None, "at": row["set_at"], "reason": reason}
        return out

    def soon(self) -> list[dict]:
        """Whose data is destroyed within a week, the next first: `[{id, name, data_until}]`."""
        if self.store is None or not self.app.store.shared:
            return []
        rows = self.db.all("SELECT id, name, email, data_until FROM main.users WHERE status='disabled' AND data_destroyed_at IS NULL AND data_until <= ? AND id != ? "
                           "ORDER BY data_until", stamp(self.clock() + NOTICE_SECONDS), LOCAL)
        return [{"id": r["id"], "name": r["name"] or r["email"] or r["id"], "data_until": r["data_until"]} for r in rows if not self.held(r["id"])]

    # ------------------------------------------------------------------ what the service does, once an hour
    async def look(self) -> None:
        if self.store is None or not self.app.store.shared:
            return
        now = self.clock()
        with self.db.tx():
            self._keep_count(now)
        self._stay_destroyed()
        for r in self.db.all("SELECT id, data_until FROM main.users WHERE status='disabled' AND data_destroyed_at IS NULL AND data_until <= ?", stamp(now)):
            await self._destroy(r["id"], now)
        await self._clear_away()

    def _keep_count(self, now: float) -> None:
        """See that every date is one that can be relied on, and note that the service was here to count."""
        last = when(self.db.get_setting(LOOKED))
        gap = now - last if last is not None else 0.0
        lost_time = last is None or gap > GAP_SECONDS or gap < -SKEW_SECONDS
        if last is not None and lost_time:
            log.warning("the service was away, or its clock was changed: it last looked at %s, and now it is %s. Dates on which private data is destroyed are moved on", stamp(last), stamp(now))
        for p in self.db.all("SELECT * FROM main.users WHERE id != ? AND status='disabled' AND data_destroyed_at IS NULL", LOCAL):
            since, until, seen = when(p["disabled_at"]), when(p["data_until"]), when(p["last_seen_at"])
            sound = (since is not None and until is not None and since <= now + SKEW_SECONDS and KEEP_SECONDS - 1 <= until - since and until <= now + KEEP_SECONDS + SKEW_SECONDS
                     and (seen is None or seen <= since + SKEW_SECONDS) and self.store.fact(LEAVING + p["id"]) == p["data_until"])
            if not sound:
                self._count(p["id"], now)
            elif lost_time:
                self._count(p["id"], since, min(max(until + max(gap, 0.0), now + NOTICE_SECONDS), now + KEEP_SECONDS))
        self.db.run("UPDATE users SET disabled_at=NULL, data_until=NULL WHERE status='active' AND data_until IS NOT NULL")
        gone = {r["id"] for r in self.db.all("SELECT id FROM main.users WHERE status='disabled'")}
        for name in self.store.facts(LEAVING):
            if name[len(LEAVING):] not in gone:
                self.store.drop_fact(name)
        for h in self.db.all("SELECT user_id, set_at FROM main.legal_holds"):
            if self.store.fact(HOLD + h["user_id"]) is None:
                self._set_fact(HOLD + h["user_id"], h["set_at"])
        self.db.set_setting(LOOKED, stamp(now))

    def _why_not(self, user_id: str, now: float) -> str | None:
        """What speaks against destroying it now, or None. Asked of the tables themselves, and nothing is taken for granted."""
        p, store, val = self._person(user_id), self.store, self.db.val
        if not self.app.store.shared or store is None or user_id == LOCAL or p is None:
            return "this is not somebody who signed in here"
        if p["status"] != "disabled" or p["data_destroyed_at"]:
            return "they are not disabled"
        if self.held(user_id):
            return "it is held"
        since, until = when(p["disabled_at"]), when(p["data_until"])
        if since is None or until is None or until - since < KEEP_SECONDS - 1 or until > now or since > now:
            return "its time has not come"
        if store.fact(LEAVING + user_id) != p["data_until"]:
            return "the key store has another date"
        if self.uptime() - self.began < SETTLE_SECONDS:
            return "the service has only just started"
        if val("SELECT 1 FROM main.sessions WHERE user_id=?", user_id):
            return "they are signed in"
        spaces = [r["kind"] for r in self.db.all("SELECT kind FROM main.namespaces WHERE id=?", user_id)]
        people = [r["user_id"] for r in self.db.all("SELECT user_id FROM main.members WHERE namespace_id=?", user_id)]
        if spaces != ["private"] or people != [user_id] or val("SELECT 1 FROM main.threads WHERE namespace_id=? AND owner_id IS NOT ?", user_id, user_id):
            return "it is not theirs alone"
        key = store.user(user_id)
        if key is None or key["state"] != "active":
            return "the key store has no key for it"
        return None

    async def _destroy(self, user_id: str, looked: float) -> None:
        why = self._why_not(user_id, looked)
        if why:
            if why not in ("it is held", "the service has only just started"):
                self._once("the private data of %s is due to be destroyed and was left alone, because %s", user_id, why)
            return
        runtime = self.app.runtime
        agents = [r["id"] for r in self.db.all("SELECT a.id FROM main.agents a JOIN main.threads t ON t.id=a.thread_id WHERE t.namespace_id=?", user_id)]
        turns = [runtime.turns[a] for a in agents if a in runtime.turns]
        for task in turns:
            task.cancel()
        if turns:
            await asyncio.gather(*turns, return_exceptions=True)
        # From here to the end of the transaction nothing else runs, and no other process can write to the database.
        now = self.clock()
        if abs(now - looked) > SKEW_SECONDS or any(a in runtime.turns for a in agents):
            return
        with self.db.tx():
            why = self._why_not(user_id, now)
            if why:
                log.warning("the private data of %s was about to be destroyed and was left alone, because %s", user_id, why)
                return
            self.db.seal.ring.destroy_user(user_id)
            threads, memory = clear(self.db.conn, user_id)
        self._forget(user_id)
        log.warning("the private data of %s, who left, was destroyed: its key, %d threads and %d items of memory. What they did in shared namespaces stays", user_id, threads, memory)
        self._copies()

    def _forget(self, user_id: str) -> None:
        self.store.drop_fact(LEAVING + user_id)
        self.app.events.forget_members(user_id)
        if self.db.seal.wake(user_id):                   # there is nothing left to leave out
            self.db.shadow()

    def _copies(self) -> None:
        path = self.store.path
        copies = len(list(path.parent.glob(f"{path.name}.before-*")))
        if copies:
            log.warning("%d earlier copies of the key store are in %s, and still have the keys. Delete them once they are not needed", copies, path.parent)

    def _stay_destroyed(self) -> None:
        """What a crash left undone, or an older copy of either file brought back."""
        for user_id in self.store.destroyed_users():
            if self.db.val("SELECT 1 FROM main.namespaces WHERE id=?1 AND kind='private' UNION ALL SELECT 1 FROM main.threads WHERE namespace_id=?1", user_id):
                with self.db.tx():
                    clear(self.db.conn, user_id)
                self._forget(user_id)
                log.info("the rest of the private data of %s, whose keys were destroyed, is deleted", user_id)
        for r in self.db.all("SELECT id FROM main.users WHERE data_destroyed_at IS NOT NULL AND status='disabled' AND id != ?", LOCAL):
            key = self.store.user(r["id"])
            if key is not None and key["state"] == "active" and not self.db.val("SELECT 1 FROM main.namespaces WHERE id=?1 UNION ALL SELECT 1 FROM main.threads WHERE namespace_id=?1", r["id"]):
                self.db.seal.ring.destroy_user(r["id"])
                log.warning("an older copy of the key store had brought back the key of %s, whose data was destroyed. It is destroyed again", r["id"])

    async def _clear_away(self) -> None:
        """Sandboxes and folders. Each is crossed off when it is gone, so nothing is forgotten if this is cut off."""
        remains = self.db.get_setting(REMAINS)
        if not remains or not (remains["folders"] or remains["sandboxes"]):
            return
        for row in list(remains["sandboxes"]):
            if await self.app.sandboxes.remove_left(row):
                remains["sandboxes"].remove(row)
            else:
                self._once("the sandbox %s of somebody who left could not be removed. It is tried again every hour", row["container"] or row["id"])
        for thread in list(remains["folders"]):
            folder = self.app.cfg.threads_dir / thread
            if FOLDER.fullmatch(thread) and not self.db.val("SELECT 1 FROM main.threads WHERE id=?", thread):
                await asyncio.to_thread(shutil.rmtree, folder, True)
                if folder.exists():
                    self._once("the folder %s of somebody who left could not be deleted altogether. It is tried again every hour", folder)
                    continue
            remains["folders"].remove(thread)
        self.db.set_setting(REMAINS, remains)
        if not remains["folders"] and not remains["sandboxes"]:
            log.info("the files and sandboxes of people whose private data was destroyed are gone")
