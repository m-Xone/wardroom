"""Namespaces: who works together. A thread belongs to one, and so do its agents, its files, and the memory and lessons
they build up. Everybody in a namespace can read and write in all of its threads, and its agents can find and message each
other (crews.py). Nothing passes between namespaces.

Everybody has a private namespace that nobody else can join. Its id is the id of its user, which is what makes personal
memory, settings and events of one user and those of their private namespace the same thing. A shared namespace has members,
and managers among them. What a thread costs counts against its owner, the person who started it.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .crypto import CryptoError, KMSUnavailable
from .db import NotFound, new_id, now

if TYPE_CHECKING:
    from .app import App

ROLES = ("member", "manager")


class Namespaces:
    def __init__(self, app: "App"):
        self.app = app
        self.db = app.db

    # ------------------------------------------------------------------ reading
    def _shared(self, namespace_id: str) -> dict:
        row = self.db.one("SELECT * FROM namespaces WHERE id=?", namespace_id)
        if not row:
            raise NotFound(f"namespace {namespace_id} not found")
        if row["kind"] != "shared":
            raise ValueError("this is a private namespace: it has one member and keeps its name")
        return row

    def _role(self, namespace_id: str, user_id: str) -> str | None:
        return self.db.val("SELECT role FROM members WHERE namespace_id=? AND user_id=?", namespace_id, user_id)

    def _managers(self, namespace_id: str) -> int:
        return self.db.val("SELECT COUNT(*) FROM members WHERE namespace_id=? AND role='manager'", namespace_id)

    # ------------------------------------------------------------------ changing
    def create(self, user_id: str, name: str) -> dict:
        name = " ".join((name or "").split())[:80]
        if not name:
            raise ValueError("a namespace needs a name")
        row = {"id": new_id("ns"), "name": name, "kind": "shared", "created_by": user_id, "created_at": now()}
        with self.db.tx():
            self.db.insert("namespaces", row)
            self.db.insert("members", {"namespace_id": row["id"], "user_id": user_id, "role": "manager", "added_at": now()})
        self._changed(row["id"])
        return describe(self.db, row)

    def rename(self, namespace_id: str, name: str) -> dict:
        row = self._shared(namespace_id)
        name = " ".join((name or "").split())[:80]
        if not name:
            raise ValueError("a namespace needs a name")
        self.db.update("namespaces", namespace_id, name=name)
        self._changed(namespace_id)
        return describe(self.db, {**row, "name": name})

    def set_member(self, namespace_id: str, user_id: str, role: str = "member") -> dict:
        """Add somebody, or change what they may do."""
        row = self._shared(namespace_id)
        if role not in ROLES:
            raise ValueError("a member's role is 'member' or 'manager'")
        if not self.db.val("SELECT 1 FROM users WHERE id=? AND status='active'", user_id):
            raise ValueError(f"unknown user '{user_id}'")
        if self._role(namespace_id, user_id) == "manager" and role != "manager" and self._managers(namespace_id) == 1:
            raise ValueError("a namespace keeps at least one manager: make somebody else one first")
        with self.db.tx():
            if not self._role(namespace_id, user_id):          # what was said before they came is not news to them
                self.db.run("INSERT INTO thread_reads (user_id, thread_id, seq) SELECT ?, id, msg_seq FROM main.threads WHERE namespace_id=? "
                            "ON CONFLICT (user_id, thread_id) DO UPDATE SET seq=excluded.seq", user_id, namespace_id)
            self.db.run("INSERT INTO members (namespace_id, user_id, role, added_at) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(namespace_id, user_id) DO UPDATE SET role=excluded.role", namespace_id, user_id, role, now())
        self._changed(namespace_id)
        return describe(self.db, row)

    def remove_member(self, namespace_id: str, user_id: str) -> None:
        """They see nothing of it from this moment. Threads they started stay, and wait for somebody to take them over."""
        self._shared(namespace_id)
        role = self._role(namespace_id, user_id)
        if not role:
            raise NotFound(f"user {user_id} not found")
        if role == "manager" and self._managers(namespace_id) == 1:
            raise ValueError("a namespace keeps at least one manager: make somebody else one first")
        theirs = "user_id=? AND thread_id IN (SELECT id FROM main.threads WHERE namespace_id=?)"
        with self.db.tx():
            self.db.run("DELETE FROM members WHERE namespace_id=? AND user_id=?", namespace_id, user_id)
            self.db.run(f"DELETE FROM thread_reads WHERE {theirs}", user_id, namespace_id)
            self.db.run(f"DELETE FROM events WHERE type='thread.read' AND {theirs.replace('user_id', 'owner_id')}", user_id, namespace_id)
            # They may have been let in to an app before they joined. Leaving ends that, too; it can be given again.
            self.db.run("DELETE FROM app_people WHERE user_id=? AND app_id IN (SELECT id FROM main.apps WHERE namespace_id=?)", user_id, namespace_id)
        for a in self.db.all("SELECT a.id FROM agents a JOIN threads t ON t.id=a.thread_id WHERE t.namespace_id=? AND t.owner_id=? "
                             "AND a.status='running'", namespace_id, user_id):
            self.app.engine.interrupt(a["id"])
        self._changed(namespace_id, gone=user_id)

    def keep_managed(self, gone: str) -> None:
        """Somebody was disabled. Where they were the only manager who can still sign in, whoever has been there longest is one now."""
        for r in self.db.all("SELECT m.namespace_id AS id FROM members m JOIN namespaces n ON n.id=m.namespace_id "
                             "WHERE m.user_id=? AND m.role='manager' AND n.kind='shared'", gone):
            there = self.db.all("SELECT m.user_id AS id, m.role FROM members m JOIN users u ON u.id=m.user_id "
                                "WHERE m.namespace_id=? AND u.status='active' ORDER BY m.added_at, m.user_id", r["id"])
            if there and not any(m["role"] == "manager" for m in there):
                self.set_member(r["id"], there[0]["id"], "manager")

    def take_over(self, thread_id: str, user_id: str) -> None:
        """A thread whose owner has left gets a new one, whose limits it counts against from now on."""
        store = self.app.store
        if not store.ownerless(thread_id):
            raise ValueError("this thread has an owner")
        store.set_owner(thread_id, user_id)
        store.add_message(thread_id, "notice", f"{store.user_name(user_id)} has taken this thread over.", meta={"kind": "taken_over"})
        self.app.engine.poke()

    def _changed(self, namespace_id: str, gone: str | None = None) -> None:
        self.app.events.forget_members(namespace_id)
        for audience in (namespace_id, *([gone] if gone else [])):
            self.app.events.emit("namespaces.changed", {"id": namespace_id}, to=audience)


def describe(db, row: dict) -> dict:
    return {"id": row["id"], "name": row["name"], "kind": row["kind"], "created_at": row["created_at"],
            "members": db.all("SELECT m.user_id AS id, u.name, u.email, m.role FROM members m LEFT JOIN users u ON u.id=m.user_id "
                              "WHERE m.namespace_id=? ORDER BY m.role DESC, u.name", row["id"]),
            "threads": db.val("SELECT COUNT(*) FROM threads WHERE namespace_id=? AND archived=0", row["id"])}


def listing(db) -> list[dict]:
    """Every namespace `db` can see, the private one first."""
    rows = []
    for r in db.all("SELECT id, kind, created_at FROM namespaces"):
        try:
            rows.append({**r, "name": db.val("SELECT name FROM namespaces WHERE id=?", r["id"])})
        except KMSUnavailable:
            raise
        except CryptoError:
            rows.append({**r, "name": "A namespace that cannot be read"})
    return [describe(db, r) for r in sorted(rows, key=lambda r: (r["kind"], r["name"].casefold()))]
