"""Memory: what agents and the user keep, at four levels.

  global   facts and preferences about the user, shared by every thread          (kind memory | note)
  family   craft lessons for one role, everywhere: the role's estate              (kind lesson, role required)
  thread   project knowledge for one thread; with a role, lessons for that role   (kind memory | note | lesson)
  mission  working knowledge of one mission's crew                                (kind memory | note)

A lesson is written by an agent for the agents that will hold its role after it (the `bequeath` tool, lineage.py)
or by the user. Every lesson carries a track record: how many successors kept, revised or dropped it. The record
is in `memory.stats`; the events behind it are in `memory_events`, which is what the UI shows as history.

This is the part of the Store that owns the `memory`, `memory_events` and `memory_log` tables.
"""
from __future__ import annotations

import json
from typing import Any

from . import prompts
from .db import DB, LOCAL, NotFound, dumps, new_id, now
from .events import Events

SCOPES = ("global", "family", "thread", "mission")
KINDS = ("memory", "note", "lesson")
ALLOWED = {"global": ("memory", "note"), "family": ("lesson",), "thread": ("memory", "note", "lesson"),
           "mission": ("memory", "note")}
EVENT_OPS = ("created", "kept", "revised", "dropped", "retired", "restored", "edited", "displaced")
DROPPED_REASON = "dropped by successors"
DISPLACED_REASON = "displaced by a newer lesson"
USER_RETIRED_REASON = "retired by the user"
EDITABLE = ("title", "content", "tags", "pinned", "kind", "scope", "thread_id", "role", "mission_id", "locked",
            "status", "source_ref")
_SELECT = "SELECT m.*, a.name AS author_name FROM memory m LEFT JOIN agents a ON a.id = m.agent_id"


def known_role(role: str) -> bool:
    return role == "lead" or role in prompts.ROLES


def memory_stats(row: dict) -> dict:
    """The track record of one item: {kept, revised, dropped, last_generation}."""
    raw = row.get("stats") or "{}"
    stats = json.loads(raw) if isinstance(raw, str) else dict(raw)
    return {"kept": int(stats.get("kept") or 0), "revised": int(stats.get("revised") or 0),
            "dropped": int(stats.get("dropped") or 0), "last_generation": stats.get("last_generation")}


class MemoryMixin:
    db: DB
    events: Events

    # ------------------------------------------------------------------ shape
    def memory_shape(self, kind: str, scope: str, thread_id: str | None = None, role: str | None = None,
                     mission_id: str | None = None) -> dict:
        """Check one kind/scope combination and return the key columns it carries; the others are NULL."""
        if kind not in KINDS:
            raise ValueError("kind must be 'memory', 'note' or 'lesson'")
        if scope not in SCOPES:
            raise ValueError("scope must be 'global', 'family', 'thread' or 'mission'")
        if kind not in ALLOWED[scope]:
            raise ValueError(f"a {kind} cannot have scope '{scope}': that scope holds {' or '.join(ALLOWED[scope])} items")
        role = (role or "").strip() or None
        if kind == "lesson":
            if not role:
                raise ValueError("a lesson needs the role it is for")
            if not known_role(role):
                raise ValueError(f"unknown role '{role}'")
        elif role:
            raise ValueError("only lessons carry a role")
        shape: dict = {"kind": kind, "scope": scope, "thread_id": None, "role": role, "mission_id": None}
        if scope == "thread":
            if not thread_id:
                raise ValueError("thread-scoped items need a thread_id")
            if not self.db.val("SELECT 1 FROM threads WHERE id=?", thread_id):
                raise ValueError(f"unknown thread '{thread_id}'")
            shape["thread_id"] = thread_id
        elif scope == "mission":
            if not mission_id:
                raise ValueError("mission-scoped items need a mission_id")
            mission_thread = self.db.val("SELECT thread_id FROM missions WHERE id=?", mission_id)
            if not mission_thread:
                raise ValueError(f"unknown mission '{mission_id}'")
            shape.update(mission_id=mission_id, thread_id=mission_thread)
        return shape

    # ------------------------------------------------------------------ reading
    def memory_obj(self, row: dict) -> dict:
        stats = memory_stats(row)
        author = None
        if row.get("agent_id"):
            name = row.get("author_name")
            if name is None:      # the author's thread was deleted; its name survives in the item's history
                name = self.db.val("SELECT agent_name FROM memory_events WHERE memory_id=? AND agent_id=? AND agent_name "
                                   "IS NOT NULL ORDER BY id LIMIT 1", row["id"], row["agent_id"])
            author = {"agent_id": row["agent_id"], "name": name, "generation": row.get("generation")}
        return {"id": row["id"], "namespace_id": row.get("namespace_id"), "kind": row["kind"], "scope": row["scope"], "thread_id": row["thread_id"],
                "title": row["title"], "content": row["content"], "tags": json.loads(row["tags"]),
                "pinned": bool(row["pinned"]), "source": row["source"], "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "role": row.get("role"), "mission_id": row.get("mission_id"), "author": author,
                "status": row.get("status") or "active", "retired_reason": row.get("retired_reason"),
                "locked": bool(row.get("locked")),
                "stats": {"kept": stats["kept"], "revised": stats["revised"], "dropped": stats["dropped"]},
                "source_ref": row.get("source_ref")}

    def memory_row(self, memory_id: str) -> dict:
        row = self.db.one(_SELECT + " WHERE m.id=?", memory_id)
        if not row:
            raise NotFound(f"memory {memory_id} not found")
        return row

    def memory_rows(self, where: str, *params: Any) -> list[dict]:
        """Raw rows (with `author_name`) for callers that rank or filter on columns the API object does not carry."""
        return self.db.all(f"{_SELECT} WHERE {where}", *params)

    def memory_list(self, namespace_id: str, kind: str | None = None, scope: str | None = None, thread_id: str | None = None,
                    q: str | None = None, limit: int = 500, role: str | None = None, mission_id: str | None = None,
                    status: str = "active") -> list[dict]:
        """`namespace_id` is whose memory to list, or EVERYONE where the database holds only what its reader may see
        (viewer.py). It comes first and has no default, because global and family items
        belong to no thread: nothing else about them says that they are somebody else's."""
        if status not in ("active", "retired", "all"):
            raise ValueError("status must be 'active', 'retired' or 'all'")
        sql, params = _SELECT + " WHERE (m.namespace_id=?1 OR ?1='*')", [namespace_id]
        for column, value in (("kind", kind), ("scope", scope), ("thread_id", thread_id), ("role", role),
                              ("mission_id", mission_id)):
            if value:
                sql += f" AND m.{column}=?"
                params.append(value)
        if status != "all":
            sql += " AND m.status=?"
            params.append(status)
        if q:
            sql += " AND (m.title LIKE ? OR m.content LIKE ? OR m.tags LIKE ?)"
            params += [f"%{q}%"] * 3
        sql += " ORDER BY m.pinned DESC, m.updated_at DESC, m.rowid DESC LIMIT ?"
        return [self.memory_obj(r) for r in self.db.all(sql, *params, limit)]

    def memory_history(self, memory_id: str) -> list[dict]:
        self.memory_row(memory_id)
        return self.db.all("SELECT ts, op, agent_id, agent_name, generation, note, before FROM memory_events "
                           "WHERE memory_id=? ORDER BY id", memory_id)

    # ------------------------------------------------------------------ the two logs
    @staticmethod
    def _logged(row: dict) -> bool:
        """memory_log tells leads what changed in the shared memory they were shown: user and project knowledge.
        Lessons and mission working notes have their own history (memory_events) and are not announced to leads."""
        return row["scope"] in ("global", "thread") and row["kind"] != "lesson"

    def _memory_log(self, op: str, row: dict, actor: str) -> None:
        if self._logged(row):
            self.db.insert("memory_log", {"ts": now(), "op": op, "memory_id": row["id"], "kind": row["kind"],
                                          "scope": row["scope"], "thread_id": row["thread_id"], "title": row["title"],
                                          "actor": actor, "namespace_id": row["namespace_id"]})

    def _actor(self, actor: Any) -> dict | None:
        """'user' / None -> None; an agent id or agents row -> {id, name, generation} (None if the agent is gone)."""
        if isinstance(actor, dict):
            return actor
        if not actor or actor == "user":
            return None
        return self.db.one("SELECT id, name, generation FROM agents WHERE id=?", actor)

    def memory_event(self, memory_id: str, op: str, actor: Any = None, note: str | None = None,
                     before: str | None = None) -> None:
        assert op in EVENT_OPS, op
        who = self._actor(actor)
        self.db.insert("memory_events", {"memory_id": memory_id, "ts": now(), "op": op,
                                         "agent_id": who["id"] if who else None, "agent_name": who["name"] if who else None,
                                         "generation": who["generation"] if who else None,
                                         "note": (note or "").strip()[:500] or None, "before": before})

    def _memory_changed(self, op: str, row: dict) -> dict:
        obj = self.memory_obj(row)
        self.events.emit("memory.changed", {"op": op, "id": obj["id"], "memory": obj}, obj["thread_id"], to=row["namespace_id"])
        return obj

    # ------------------------------------------------------------------ writing
    def memory_create(self, *, kind: str, scope: str, title: str, content: str = "", thread_id: str | None = None,
                      tags: list[str] | None = None, pinned: bool = False, source: str = "user", actor: str = "user",
                      role: str | None = None, mission_id: str | None = None, locked: bool = False,
                      source_ref: str | None = None, note: str | None = None, namespace_id: str | None = None) -> dict:
        """The item belongs to the namespace of its thread, or of the thread its author works in; `namespace_id` is for one a
        user writes that belongs to no thread. `actor` is 'user' or the id of the agent writing; an agent becomes the item's author."""
        shape = self.memory_shape(kind, scope, thread_id, role, mission_id)
        author = self._actor(actor)
        ts = now()
        thread = shape["thread_id"] or (self.db.val("SELECT thread_id FROM agents WHERE id=?", author["id"]) if author else None)
        namespace = (self.db.val("SELECT namespace_id FROM threads WHERE id=?", thread) if thread else None) or namespace_id or LOCAL
        row = {"id": new_id("me"), "namespace_id": namespace, **shape, "title": title.strip()[:300] or "Untitled", "content": content,
               "tags": dumps(tags or []), "pinned": 1 if pinned else 0, "source": source, "created_at": ts,
               "updated_at": ts, "agent_id": author["id"] if author else None,
               "generation": author["generation"] if author else None, "status": "active",
               "locked": 1 if locked else 0,
               # the generation that wrote it is the first to have touched it, which orders unproven lessons by age
               "stats": dumps({"last_generation": author["generation"]}) if author else "{}",
               "source_ref": (source_ref or "").strip()[:300] or None}
        with self.db.tx():
            self.db.insert("memory", row)
            self._memory_log("created", row, actor)
            self.memory_event(row["id"], "created", author, note=note)
        return self._memory_changed("created", self.memory_row(row["id"]))

    def memory_update(self, memory_id: str, actor: str = "user", **fields: Any) -> dict:
        """Edit an item (the user from the UI, or a lead with `memory_update`). Only the fields passed change; the
        result must still be a valid kind/scope combination. `status` retires an item or restores a retired one."""
        row = self.memory_row(memory_id)
        given = {k: v for k, v in fields.items() if k in EDITABLE and v is not None}
        kind = given.get("kind", row["kind"])
        # A role left over from a lesson goes when the item stops being one; a role passed explicitly is checked.
        role = given["role"] if "role" in given else (row["role"] if kind == "lesson" else None)
        new: dict = self.memory_shape(kind, given.get("scope", row["scope"]), given.get("thread_id", row["thread_id"]),
                                      role, given.get("mission_id", row["mission_id"]))
        if "title" in given:
            new["title"] = str(given["title"]).strip()[:300] or "Untitled"
        if "content" in given:
            new["content"] = str(given["content"])
        if "tags" in given:
            new["tags"] = dumps([str(t) for t in given["tags"]])
        for flag in ("pinned", "locked"):
            if flag in given:
                new[flag] = 1 if given[flag] else 0
        if "source_ref" in given:
            new["source_ref"] = str(given["source_ref"]).strip()[:300] or None
        if "status" in given:
            if given["status"] not in ("active", "retired"):
                raise ValueError("status must be 'active' or 'retired'")
            new["status"] = given["status"]
        diff = {k: v for k, v in new.items() if row[k] != v}
        if not diff:
            return self.memory_obj(row)
        edited = sorted(k for k in diff if k != "status")
        who = self._actor(actor)
        if "status" in diff:
            diff["retired_reason"] = None if diff["status"] == "active" else (USER_RETIRED_REASON if who is None else "retired")
        with self.db.tx():
            self.db.update("memory", memory_id, updated_at=now(), **diff)
            if edited:
                self.memory_event(memory_id, "edited", who, note="changed: " + ", ".join(edited),
                                  before=row["content"] if "content" in diff else None)
            if "status" in diff:
                self.memory_event(memory_id, "restored" if diff["status"] == "active" else "retired", who,
                                  note=diff["retired_reason"])
            row = self.memory_row(memory_id)
            self._memory_log("updated", row, actor)
        return self._memory_changed("updated", row)

    def memory_verdict(self, memory_id: str, action: str, agent: dict, why: str | None = None,
                       content: str | None = None, title: str | None = None) -> dict:
        """A successor's judgement of an inherited item: keep | revise | drop. Updates the track record, writes the
        event, and retires an item that has been dropped more often than kept. Returns the raw row afterwards."""
        row = self.memory_row(memory_id)
        if row["locked"] and action != "keep":
            raise ValueError("this item is locked by the user: it can be kept but not changed or dropped")
        stats = memory_stats(row)
        fields: dict = {}
        before = None
        if action == "keep":
            stats["kept"] += 1
        elif action == "revise":
            stats["revised"] += 1
            before = row["content"]
            fields = {"content": content or "", "updated_at": now()}
            if title and title.strip():
                fields["title"] = title.strip()[:300]
        elif action == "drop":
            stats["dropped"] += 1
        else:
            raise ValueError(f"unknown action '{action}'")
        stats["last_generation"] = agent["generation"]
        retire = action == "drop" and stats["dropped"] > stats["kept"]
        if retire:
            fields.update(status="retired", retired_reason=DROPPED_REASON)
        with self.db.tx():
            self.db.update("memory", memory_id, stats=dumps(stats), **fields)
            self.memory_event(memory_id, {"keep": "kept", "revise": "revised", "drop": "dropped"}[action], agent,
                              note=why, before=before)
            if retire:
                self.memory_event(memory_id, "retired", agent, note=DROPPED_REASON)
        row = self.memory_row(memory_id)
        self._memory_changed("updated", row)
        return row

    def memory_retire(self, memory_id: str, reason: str, op: str = "retired", actor: Any = None,
                      note: str | None = None) -> dict:
        with self.db.tx():
            self.db.update("memory", memory_id, status="retired", retired_reason=reason)
            self.memory_event(memory_id, op, actor, note=note or reason)
        row = self.memory_row(memory_id)
        self._memory_changed("updated", row)
        return row

    def memory_delete(self, memory_id: str, actor: str = "user") -> None:
        row = self.memory_row(memory_id)
        with self.db.tx():
            self.db.run("DELETE FROM memory WHERE id=?", memory_id)
            self.db.run("DELETE FROM memory_events WHERE memory_id=?", memory_id)
            self._memory_log("deleted", row, actor)
        self.events.emit("memory.changed", {"op": "deleted", "id": memory_id}, row["thread_id"], to=row["namespace_id"])

    def memory_changes_since(self, log_id: int, thread_id: str, exclude_actor: str) -> tuple[int, list[dict]]:
        rows = self.db.all("SELECT * FROM memory_log WHERE id > ? AND actor != ? AND ((scope='global' AND namespace_id=?) OR thread_id=?) "
                           "ORDER BY id", log_id, exclude_actor, self.namespace_of(thread_id), thread_id)
        top = self.db.val("SELECT COALESCE(MAX(id), 0) FROM memory_log")
        return top, rows
