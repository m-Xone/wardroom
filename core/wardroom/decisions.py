"""The decision register of a thread: what has been decided, in force until something supersedes it.

Memory notes are many, small and rank by recency; a decision made on the first day binds work done on the last. So
decisions have a store of their own. Nothing evicts them, every agent in the thread starts with those in force, in
every mission, and agents at work are told when one is added or replaced.

What an agent read somewhere can end up in here, and would then steer every later one. So people see the register next to
the thread, and can withdraw a decision. Agents are not shown it again, and those who may have read it are told.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .db import Conflict, NotFound, new_id, now
from .recall import matches

if TYPE_CHECKING:
    from .app import App

KINDS = ("decision", "interface", "constraint")
MAX_CONTENT = 4000
CONTEXT_CHARS = 24_000         # of decisions shown in full at the start of a session; the rest by title
ONE_CHARS = 1500


class DecisionError(ValueError):
    pass


class Decisions:
    def __init__(self, app: "App"):
        self.app = app
        self.db = app.db

    def obj(self, row: dict) -> dict:
        return {"id": row["id"], "kind": row["kind"], "title": row["title"], "content": row["content"], "status": row["status"],
                "mission_id": row["mission_id"], "author": row["author"], "supersedes": row["supersedes"],
                "superseded_by": row["superseded_by"], "created_at": row["created_at"]}

    def active(self, thread_id: str) -> list[dict]:
        return self.db.all("SELECT * FROM decisions WHERE thread_id=? AND status='active' ORDER BY created_at, rowid", thread_id)

    def record(self, agent: dict, kind: str, title: str, content: str, supersedes: str | None, affects: list | None) -> dict:
        kind, title, content = (kind or "decision").strip(), " ".join((title or "").split())[:200], (content or "").strip()
        if kind not in KINDS:
            raise DecisionError(f"kind must be one of {', '.join(KINDS)}")
        if not title or not content:
            raise DecisionError("a decision needs a title and content: what was decided, and why")
        if len(content) > MAX_CONTENT:
            raise DecisionError(f"the content is {len(content)} characters; the limit is {MAX_CONTENT}. Put the detail in a workspace file and name its path")
        old = None
        if supersedes:
            old = self.db.one("SELECT * FROM decisions WHERE id=? AND thread_id=?", supersedes, agent["thread_id"])
            if not old:
                raise DecisionError(f"there is no decision '{supersedes}' in this thread")
            if old["status"] == "withdrawn":
                raise DecisionError(f"the user has withdrawn '{supersedes}'. It is not in force, so there is nothing to supersede")
            if old["status"] != "active":
                raise DecisionError(f"'{supersedes}' was already superseded by {old['superseded_by']}; supersede that one")
        twin = next((d for d in self.active(agent["thread_id"]) if d["title"].lower() == title.lower() and d["id"] != supersedes), None)
        if twin:
            raise DecisionError(f"a decision with this title is already in force ({twin['id']}); pass `supersedes` to replace it")
        row = {"id": new_id("de"), "thread_id": agent["thread_id"], "mission_id": agent["mission_id"], "kind": kind, "title": title,
               "content": content, "status": "active", "supersedes": supersedes or None, "superseded_by": None,
               "agent_id": agent["id"], "author": agent["name"], "created_at": now()}
        with self.db.tx():
            self.db.insert("decisions", row)
            if old:
                self.db.update("decisions", old["id"], status="superseded", superseded_by=row["id"])
        self._announce(agent, row, old, [str(a) for a in affects or []])
        self._changed(row["thread_id"])
        return self.obj(row)

    def _changed(self, thread_id: str) -> None:
        self.app.events.emit("decision.changed", {"thread_id": thread_id}, thread_id)

    def put_in_force(self, decision_id: str, yes: bool, by: dict) -> dict:
        """A person withdraws a decision, or puts one back that was withdrawn or superseded. `by`: {id, name}"""
        row = self.db.one("SELECT * FROM decisions WHERE id=?", decision_id)
        if not row:
            raise NotFound(f"decision {decision_id} not found")
        if (row["status"] == "active") == yes:
            return self.obj(row)
        twin = yes and next((d for d in self.active(row["thread_id"]) if d["title"].lower() == row["title"].lower()), None)
        if twin:
            raise Conflict("Another decision with this title is in force. Withdraw that one first.")
        with self.db.tx():
            self.db.update("decisions", decision_id, status="active" if yes else "withdrawn")
            if yes:
                body = f"{row['kind'].capitalize()} {row['id']} \"{row['title']}\" is in force again: the user has put it back.\n\n{row['content']}\n\nWork to it from now on."
            else:
                body = (f"The user has withdrawn {row['kind']} {row['id']} \"{row['title']}\". It is not in force any more, and nothing it says is to be followed. Do not record "
                        "it again. If your work was built on it, tell the director, or the user if you are the lead, what that changes.")
            busy = {a["id"] for a in working(self.db, row["thread_id"])}
            # Everybody who may have read it, also those at rest, whose sessions go on.
            for a in self.db.all("SELECT id FROM agents WHERE thread_id=? AND status != 'retired'", row["thread_id"]):
                self.app.store.push(a["id"], "decision", body, sender="user", data={"decision_id": row["id"], "by": by}, wake=a["id"] in busy)
        self._changed(row["thread_id"])
        return self.obj({**row, "status": "active" if yes else "withdrawn"})

    def _announce(self, agent: dict, row: dict, old: dict | None, affects: list[str]) -> None:
        """Everyone at work in the thread reads it at its next step; whoever holds a task it affects is woken."""
        was = f"This replaces {old['id']} \"{old['title']}\":\n{old['content'][:800]}\n\n" if old else ""
        body = f"{row['kind'].capitalize()} {row['id']} \"{row['title']}\" is now in force (by {agent['name']}).\n\n{row['content']}\n\n{was}" \
               "Work to it from now on. If it conflicts with what you have built, tell the director."
        woken = {r["assignee_agent_id"] for key in affects for r in self.db.all(
            "SELECT assignee_agent_id FROM tasks WHERE thread_id=? AND (key=? OR id=?) AND status='running' AND assignee_agent_id IS NOT NULL",
            agent["thread_id"], key, key)}
        for a in working(self.db, agent["thread_id"]):
            if a["id"] != agent["id"]:
                self.app.store.push(a["id"], "decision", body, sender=agent["name"], data={"decision_id": row["id"]}, wake=a["id"] in woken)

    def context(self, thread_id: str) -> list[str]:
        rows = self.active(thread_id)
        if not rows:
            return []
        lines = ["", "## Decisions in force in this thread",
                 "Agreed by earlier agents and missions here. Work to them; if one is wrong, say so to the director, who can have it superseded."]
        left, titles = CONTEXT_CHARS, []
        for d in rows:
            text = d["content"] if len(d["content"]) <= ONE_CHARS else d["content"][:ONE_CHARS] + " … [cut; decision_search has it in full]"
            if len(text) > left:
                titles.append(f"- [{d['id']}] {d['title']}")
                continue
            left -= len(text)
            lines.append(f"- [{d['id']}] **{d['title']}** ({d['kind']}): {text}")
        if titles:
            lines += ["Also in force (titles only; read them with decision_search):", *titles]
        return lines

    def search(self, thread_id: str, query: str, superseded: bool) -> list[dict]:
        rows = self.db.all("SELECT * FROM decisions WHERE thread_id=? " + ("AND status != 'withdrawn' " if superseded else "AND status='active' ") + "ORDER BY created_at, rowid", thread_id)
        if (query or "").strip():
            scored = [(matches(query, d["title"], d["content"]), d) for d in rows]
            rows = [d for s, d in sorted(scored, key=lambda x: -x[0]) if s > 0]
        return [self.obj(d) for d in rows[:60]]


def working(db, thread_id: str, mission_id: str | None = None) -> list[dict]:
    """Agents with work in hand: directors of running missions, and holders of a running or reviewed task."""
    sql = ("SELECT a.* FROM agents a WHERE a.thread_id=? AND a.status != 'retired' AND ((a.role='director' AND EXISTS (SELECT 1 FROM missions m "
           "WHERE m.director_agent_id=a.id AND m.status='running')) OR EXISTS (SELECT 1 FROM tasks t WHERE t.assignee_agent_id=a.id AND "
           "t.status IN ('running','review')))")
    return db.all(sql + " AND a.mission_id=?", thread_id, mission_id) if mission_id else db.all(sql, thread_id)
