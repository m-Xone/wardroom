"""Crew timeline: when each agent on a mission was working, reconstructed from its transcript.

Every transcript row is timestamped when it is committed, so the gaps between rows are exactly the two things an
agent spends time on: waiting for the model (the stretch that ends with an assistant message) and running tools
(the stretch that ends with their results). Nothing extra has to be recorded while agents run.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from .tools import describe_call

if TYPE_CHECKING:
    from .app import App


def _tool_label(uses: list[dict]) -> str:
    names = [describe_call(u.get("name", "tool"), u.get("input") or {})[:80] for u in uses[:3]]
    more = len(uses) - len(names)
    return "; ".join(names) + (f"; and {more} more" if more > 0 else "")


def agent_spans(app: "App", agent: dict) -> list[dict]:
    """[{start, end, kind: 'model' | 'tool', label}] in time order; `end` is None for a stretch still in progress."""
    rows = app.db.all("SELECT role, content, created_at FROM transcript WHERE agent_id=? ORDER BY seq", agent["id"])
    spans: list[dict] = []
    cursor: str | None = None        # when the stretch now in progress began
    pending = ""                     # the tools the agent asked for and whose results are awaited
    for row in rows:
        if row["role"] in ("system", "compaction"):
            continue
        content = json.loads(row["content"])
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        ts = row["created_at"]
        if row["role"] == "user":
            if cursor and pending and any(b.get("type") == "tool_result" for b in blocks):
                spans.append({"start": cursor, "end": ts, "kind": "tool", "label": pending})
            pending = ""
            cursor = ts              # results are in, or a new item was delivered: the model is up next
        else:
            if cursor:
                spans.append({"start": cursor, "end": ts, "kind": "model", "label": ""})
            uses = [b for b in blocks if b.get("type") == "tool_use"]
            pending = _tool_label(uses) if uses else ""
            cursor = ts if uses else None      # no tool calls means the turn ended here
    if agent["status"] == "running" and cursor:
        spans.append({"start": cursor, "end": None, "kind": "tool" if pending else "model",
                      "label": pending or agent["activity"] or ""})
    return spans


def mission_timeline(app: "App", mission_id: str) -> dict:
    mission = app.store.mission_row(mission_id)
    agents = app.db.all("SELECT * FROM agents WHERE mission_id=? ORDER BY created_at, rowid", mission_id)
    rows = app.db.all("SELECT id, key, title, assignee_agent_id FROM tasks WHERE mission_id=? ORDER BY created_at, rowid", mission_id)
    titles = {t["id"]: t["title"] for t in rows}
    # An agent can hold several tasks over a mission (follow-up work goes to whoever did the original). `task` is
    # the one it holds now, or held last; `tasks` is all of them in order, so nothing is credited to the wrong one.
    held: dict[str, list[dict]] = {}
    for t in rows:
        if t["assignee_agent_id"]:
            held.setdefault(t["assignee_agent_id"], []).append({"id": t["id"], "key": t["key"], "title": t["title"]})
    return {
        "mission_id": mission_id,
        "start": mission["started_at"] or mission["created_at"],
        "end": mission["finished_at"],
        "lanes": [{"agent_id": a["id"], "name": a["name"], "role": a["role"], "status": a["status"],
                   "task": titles.get(a["task_id"], ""), "tasks": held.get(a["id"], []),
                   "spans": agent_spans(app, a)} for a in agents],
    }
