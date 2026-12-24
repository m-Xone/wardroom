"""Event log + in-process fan-out. Feeds the web app's live views over SSE.

Persisted events get a monotonically increasing id so a reconnecting browser can resume.
Ephemeral events (token deltas, live sandbox output) are fanned out only.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from .db import ADMINS, DB, EVERYONE, LOCAL, dumps, now

EPHEMERAL = {"agent.delta", "sandbox.output"}
KEEP_EVENTS = 20_000


class Subscription:
    def __init__(self, thread_id: str | None, audiences: tuple[str, ...]):
        self.thread_id = thread_id
        self.audiences = audiences          # the user's own id first
        self.queue: asyncio.Queue[dict | None] = asyncio.Queue(maxsize=5000)

    def wants(self, event: dict, people: set[str]) -> bool:
        return (event["owner_id"] in self.audiences or self.audiences[0] in people) and (self.thread_id is None or event["thread_id"] in (None, self.thread_id))


class Events:
    def __init__(self, db: DB):
        self.db = db
        self.subs: set[Subscription] = set()
        self._since_prune = 0
        self._namespaces: dict[str, str] = {}          # thread -> its namespace, which never changes
        self._members: dict[str, set[str]] = {}        # namespace -> who is in it now

    def _namespace(self, thread_id: str) -> str | None:
        found = self._namespaces.get(thread_id)
        if found is None:
            found = self.db.val("SELECT namespace_id FROM threads WHERE id=?", thread_id)
            if found:
                self._namespaces[thread_id] = found
        return found

    def _people(self, audience: str | None) -> set[str]:
        if audience not in self._members:
            self._members[audience or ""] = {r["user_id"] for r in self.db.all("SELECT user_id FROM members WHERE namespace_id=?", audience)}
        return self._members[audience or ""]

    def forget_members(self, namespace_id: str) -> None:
        """Somebody joined or left: the next event asks again who is in it."""
        self._members.pop(namespace_id, None)

    def emit(self, type: str, data: dict[str, Any], thread_id: str | None = None, agent_id: str | None = None,
             to: str | None = None, keep: bool = True) -> None:
        """An event of a thread goes to everybody in the thread's namespace. Any other has to say who it is for: `to` is the
        id of a user or a namespace, `db.EVERYONE` or `db.ADMINS`. `keep=False`: only for whoever is looking now. (An event whose thread is gone reaches nobody.)"""
        if to is None and thread_id is None:
            raise ValueError(f"the event '{type}' belongs to no thread and does not say who it is for")
        event = {"id": None, "ts": now(), "thread_id": thread_id, "agent_id": agent_id, "type": type, "data": data,
                 "owner_id": to or self._namespace(thread_id or "")}
        if keep and type not in EPHEMERAL:
            event["id"] = self.db.insert("events", {"ts": event["ts"], "thread_id": thread_id, "agent_id": agent_id, "type": type,
                                                    "data": dumps(data), "owner_id": event["owner_id"]})
            self._since_prune += 1
            if self._since_prune >= 2000:
                self._since_prune = 0
                self.db.run("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - ?", KEEP_EVENTS)
        people = self._people(event["owner_id"]) if self.subs else set()
        for sub in list(self.subs):
            if not sub.wants(event, people):
                continue
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                # A stalled consumer: cut it loose. The browser reconnects and resumes from its last id.
                self.subs.discard(sub)
                try:
                    sub.queue.get_nowait()
                    sub.queue.put_nowait(None)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

    def subscribe(self, thread_id: str | None = None, audiences: tuple[str, ...] = (LOCAL, EVERYONE, ADMINS)) -> Subscription:
        sub = Subscription(thread_id, audiences)
        self.subs.add(sub)
        return sub

    def cut(self, user_id: str) -> None:
        """End every live stream of one user."""
        for sub in [s for s in self.subs if s.audiences[0] == user_id]:
            self.subs.discard(sub)
            while sub.queue.full():
                sub.queue.get_nowait()
            sub.queue.put_nowait(None)

    def unsubscribe(self, sub: Subscription) -> None:
        self.subs.discard(sub)

    @staticmethod
    def replay(db: Any, after_id: int, thread_id: str | None = None, limit: int = 5000) -> list[dict]:
        """What a reader missed. `db` is the reader's own (viewer.py), which holds only the events meant for them."""
        if thread_id:
            rows = db.all("SELECT * FROM events WHERE id > ? AND (thread_id = ? OR thread_id IS NULL) ORDER BY id LIMIT ?",
                               after_id, thread_id, limit)
        else:
            rows = db.all("SELECT * FROM events WHERE id > ? ORDER BY id LIMIT ?", after_id, limit)
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows
