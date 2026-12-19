"""Engine state that queries need, kept in columns of its own.

Several tables carry a JSON column (`meta`, `data`, `state`) for details that only the code reads. Some of what is in
there is also what the engine looks things up by: open questions, retries, the mission a workstream belongs to. Those
values are copied into ordinary columns, so that no query looks inside JSON. The JSON may later be stored encrypted;
these columns stay readable.

The copy is made in one place, `DB.insert` and `DB.update`, whenever the JSON is written. The columns are therefore
never set by hand, and cannot disagree with what they were taken from.
"""
from __future__ import annotations

import json
from typing import Any, Callable

Columns = dict[str, Any]


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _inner(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _message(meta: dict) -> Columns:
    kind = _text(meta.get("kind"))
    return {"kind": kind, "question_status": _text(meta.get("status")) if kind == "question" else None,
            "answered_via": _text(_inner(meta.get("answer")).get("via")), "question_id": _text(meta.get("question_id")),
            "mission_id": _text(meta.get("mission_id"))}


def _agent(state: dict) -> Columns:
    return {"bequeathed_at": _text(state.get("bequeathed_at")), "legacy_deferred": _text(state.get("legacy_deferred"))}


def _inbox(data: dict) -> Columns:
    return {"is_retry": 1 if data.get("retry") is True else 0}


def _mission(data: dict) -> Columns:
    parent, budget = _inner(data.get("parent")), data.get("budget_usd")
    return {"parent_mission_id": _text(parent.get("mission")), "parent_task_id": _text(parent.get("task")),
            "hold_reason": _text(_inner(data.get("hold")).get("reason")),
            "acceptance_state": _text(_inner(data.get("acceptance")).get("state")),
            "budget_usd": float(budget) if isinstance(budget, (int, float)) and not isinstance(budget, bool) else 0.0}


def _task(data: dict) -> Columns:
    return {"assign_to": _text(data.get("assign_to"))}


# table -> (its JSON column, what is copied out of it)
SOURCES: dict[str, tuple[str, Callable[[dict], Columns]]] = {
    "messages": ("meta", _message), "agents": ("state", _agent), "inbox": ("data", _inbox),
    "missions": ("data", _mission), "tasks": ("data", _task)}

DECLARED: dict[str, list[tuple[str, str]]] = {
    "messages": [("kind", "TEXT"), ("question_status", "TEXT"), ("answered_via", "TEXT"), ("question_id", "TEXT"), ("mission_id", "TEXT")],
    "agents": [("bequeathed_at", "TEXT"), ("legacy_deferred", "TEXT")],
    "inbox": [("is_retry", "INTEGER NOT NULL DEFAULT 0")],
    "missions": [("parent_mission_id", "TEXT"), ("parent_task_id", "TEXT"), ("hold_reason", "TEXT"), ("acceptance_state", "TEXT"),
                 ("budget_usd", "REAL NOT NULL DEFAULT 0")],
    "tasks": [("assign_to", "TEXT")],
    # 1 on a row that starts with text: it delivers an agent's queue, or (a reply that was cut off) carries a notice.
    # Rows written later in a turn start with tool results.
    "transcript": [("opens_turn", "INTEGER NOT NULL DEFAULT 0")]}


def derive(table: str, fields: dict) -> Columns:
    """The state columns that go with a write to `table`; empty when it does not touch the JSON they come from. A value
    that is not a JSON object has no state in it: the write itself is not this function's to refuse."""
    if table == "transcript" and "content" in fields:         # as serialised by db.dumps, keys sorted; not parsed, it can be long
        return {"opens_turn": int(fields.get("role") == "user" and str(fields["content"]).startswith('[{"text":'))}
    source = SOURCES.get(table)
    if source is None or source[0] not in fields:
        return {}
    try:
        value = json.loads(fields[source[0]] or "{}")
    except (ValueError, TypeError):
        value = None
    return source[1](value if isinstance(value, dict) else {})
