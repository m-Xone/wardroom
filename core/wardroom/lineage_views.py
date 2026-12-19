"""Read-only views of the families for the API: who descends from whom, and what each generation left.

The third part of `Lineage` (lineage.py), for a `Viewer` (viewer.py), whose database holds one user's rows. Every reader here tolerates a dangling `parent_id`: deleting a thread
removes its agents, and their descendants in other threads keep the id of a parent that no longer exists.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from . import prompts
from .db import EVERYONE

if TYPE_CHECKING:
    from .app import App

FAMILY_AGENTS = 400            # the most recent agents of a role that one family view returns


class ViewsMixin:
    app: "App"

    def families(self) -> dict:
        """One row per role, across all threads: the catalogue's roles in order (lead first), then any others."""
        agents = {r["role"]: r for r in self.db.all(
            "SELECT role, COUNT(*) AS agents, SUM(CASE WHEN status != 'retired' THEN 1 ELSE 0 END) AS living, "
            "MAX(generation) AS generations, MAX(created_at) AS last_born_at FROM agents GROUP BY role")}
        lessons: dict[str, dict] = {}
        for r in self.db.all("SELECT role, scope, COUNT(*) AS n FROM memory WHERE kind='lesson' AND status='active' "
                             "AND role IS NOT NULL GROUP BY role, scope"):
            lessons.setdefault(r["role"], {})[r["scope"]] = r["n"]
        catalogue = ["lead", *prompts.ROLES]
        roles = catalogue + sorted((set(agents) | set(lessons)) - set(catalogue))
        return {"families": [{
            "role": role, "label": prompts.role_label(role),
            "agents": agents[role]["agents"] if role in agents else 0,
            "living": agents[role]["living"] if role in agents else 0,
            "generations": agents[role]["generations"] if role in agents else 0,
            "lessons": {"family": lessons.get(role, {}).get("family", 0), "thread": lessons.get(role, {}).get("thread", 0)},
            "last_born_at": agents[role]["last_born_at"] if role in agents else None,
        } for role in roles]}

    def family(self, role: str, thread_id: str | None = None) -> dict:
        """One role's family tree (its most recent agents in every thread, oldest first) and its estate. `thread_id`
        adds that thread's lessons for the role to the estate; it does not narrow the agents."""
        rows = self.db.all(
            "SELECT * FROM (SELECT a.*, a.rowid AS rid, t.title AS thread_title FROM agents a LEFT JOIN threads t "
            "ON t.id = a.thread_id WHERE a.role=? ORDER BY a.created_at DESC, a.rowid DESC LIMIT ?) ORDER BY created_at, rid",
            role, FAMILY_AGENTS)
        agents = []
        for a in rows:
            bequest = json.loads(a["state"] or "{}").get("bequest") or {}
            agents.append({"id": a["id"], "name": a["name"], "thread_id": a["thread_id"], "thread_title": a["thread_title"],
                           "parent_id": a["parent_id"], "heir_id": a["heir_id"], "generation": a["generation"],
                           "status": a["status"], "created_at": a["created_at"], "retired_at": a["retired_at"],
                           "turns": a["turns"], "cost_usd": json.loads(a["usage"] or "{}").get("cost_usd", 0.0),
                           "has_testament": bool(a["testament"]),
                           "bequest": {k: int(bequest.get(k) or 0) for k in ("added", "kept", "revised", "dropped")}})
        lessons = self.store.memory_list(EVERYONE, scope="family", role=role, status="all")
        if thread_id:
            lessons += self.store.memory_list(EVERYONE, scope="thread", kind="lesson", role=role, thread_id=thread_id, status="all")
        return {"role": role, "label": prompts.role_label(role), "agents": agents, "lessons": lessons}

    def agent_lineage(self, agent_id: str) -> dict:
        agent = self.store.agent_row(agent_id)
        children = self.db.all("SELECT * FROM agents WHERE parent_id=? ORDER BY created_at, rowid LIMIT 200", agent_id)
        estate = []
        for memory_id in json.loads(agent["state"] or "{}").get("estate_ids") or []:
            estate += [self.store.memory_obj(r) for r in self.store.memory_rows("m.id=?", memory_id)]
        bequest = self.db.all(
            "SELECT e.ts, e.op, e.memory_id, m.title, e.agent_id, e.agent_name, e.generation, e.note, e.before "
            "FROM memory_events e LEFT JOIN memory m ON m.id = e.memory_id WHERE e.agent_id=? ORDER BY e.id", agent_id)
        return {"agent": self.store.agent_obj(agent),
                "ancestors": [self.store.agent_obj(a) for a in self.ancestors(agent_id, limit=50)],
                "descendants": [self.store.agent_obj(a) for a in children],
                "estate": estate, "bequest": bequest, "testament": agent["testament"]}
