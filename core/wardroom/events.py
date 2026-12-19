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
        self.audiences = audiences
        self.queue: asyncio.Queue[dict | None] = asyncio.Queue(maxsize=5000)

    def wants(self, event: dict) -> bool:
        return event["owner_id"] in self.audiences and (self.thread_id is None or event["thread_id"] in (None, self.thread_id))


class Events:
    def __init__(self, db: DB):
        self.db = db
        self.subs: set[Subscription] = set()
        self._since_prune = 0
        self._owners: dict[str, str] = {}          # thread -> owner, which never changes

    def _owner(self, thread_id: str) -> str | None:
        owner = self._owners.get(thread_id)
        if owner is None:
            owner = self.db.val("SELECT owner_id FROM threads WHERE id=?", thread_id)
            if owner:
                self._owners[thread_id] = owner
        return owner

    def emit(self, type: str, data: dict[str, Any], thread_id: str | None = None, agent_id: str | None = None,
             to: str | None = None) -> None:
        """An event of a thread goes to the thread's owner. Any other has to say who it is for: `to` is a user's id,
        `db.EVERYONE` or `db.ADMINS`. (An event whose thread is gone reaches nobody.)"""
        if to is None and thread_id is None:
            raise ValueError(f"the event '{type}' belongs to no thread and does not say who it is for")
        event = {"id": None, "ts": now(), "thread_id": thread_id, "agent_id": agent_id, "type": type, "data": data,
                 "owner_id": to or self._owner(thread_id or "")}
        if type not in EPHEMERAL:
            cur = self.db.run("INSERT INTO events (ts, thread_id, agent_id, type, data, owner_id) VALUES (?,?,?,?,?,?)",
                              event["ts"], thread_id, agent_id, type, dumps(data), event["owner_id"])
            event["id"] = cur.lastrowid
            self._since_prune += 1
            if self._since_prune >= 2000:
                self._since_prune = 0
                self.db.run("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - ?", KEEP_EVENTS)
        for sub in list(self.subs):
            if not sub.wants(event):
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
