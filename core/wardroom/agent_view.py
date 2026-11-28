"""What the agent page needs beyond the Agent object: an agent's traffic, the model it runs on, and when turns began.

Traffic is read from what already exists, so nothing extra is recorded while agents run:
  in   the agent's work queue (inbox rows, read or still waiting)
  out  the bus messages it sent, and for a lead the messages it posted in the thread conversation
"""
from __future__ import annotations

import json
from datetime import timezone
from typing import TYPE_CHECKING

from . import models
from .db import Conflict, parse_ts

if TYPE_CHECKING:
    from .app import App

BODY_MAX = 4000
YOU = {"agent_id": None, "name": "You", "kind": "user"}


def _stamp(value: str) -> str:
    """A timestamp from the query string, in the exact form the database stores (so that strings compare)."""
    try:
        t = parse_ts(str(value).strip()).astimezone(timezone.utc)
    except (ValueError, TypeError):
        raise ValueError("'before' must be an ISO-8601 timestamp") from None
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


class _Roster:
    """The agents of one thread, for turning the names and addresses kept with a message into agents."""

    def __init__(self, app: "App", agent: dict):
        self.db = app.db
        self.agent = agent
        self.lead_id = app.db.val("SELECT lead_agent_id FROM threads WHERE id=?", agent["thread_id"])
        rows = app.db.all("SELECT id, name, role FROM agents WHERE thread_id=?", agent["thread_id"])
        self.by_id = {a["id"]: a for a in rows}
        self.by_name: dict[str, list[dict]] = {}
        for a in rows:
            self.by_name.setdefault(a["name"].lower(), []).append(a)

    def peer(self, agent_id: str | None) -> dict | None:
        a = self.by_id.get(agent_id) if agent_id else None
        return {"agent_id": a["id"], "name": a["name"], "kind": "agent"} if a else None

    def director(self, mission_id: str | None) -> dict | None:
        mission_id = mission_id or self.agent["mission_id"]
        return self.peer(self.db.val("SELECT director_agent_id FROM missions WHERE id=?", mission_id)) if mission_id else None

    def sender(self, row: dict, data: dict) -> dict:
        """Who put an item in the queue. Inbox rows keep a name, not an id: match it when that is unambiguous."""
        sender = row["sender"] or "system"
        if sender == "user":
            return YOU
        found = self.peer(data.get("from_agent_id"))
        # The system names the two seats in lower case. "Lead" and "Director" are agents' names, and after a
        # hand-over the agent called "Director" is no longer the mission's director.
        if not found and sender == "lead":
            found = self.peer(self.lead_id)
        if not found and sender == "director":
            found = self.director(data.get("mission_id"))
        if not found:
            name = sender.rsplit(" (", 1)[0] if sender.endswith(")") and " (" in sender else sender      # "Engineer 2 (engineer)"
            matches = self.by_name.get(name.lower(), [])
            if len(matches) == 1:
                found = self.peer(matches[0]["id"])
        return found or {"agent_id": None, "name": sender, "kind": "system"}

    def recipient(self, row: dict) -> dict:
        """Who a bus message was addressed to: an agent, or a group ("everyone", "all Engineers")."""
        to = row["to_addr"]
        found = self.peer(to)
        if not found and to == "lead":
            found = self.peer(self.lead_id)
        if not found and to == "director":
            found = self.director(row["mission_id"])
        return found or {"agent_id": None, "name": row["to_name"] or to, "kind": "group"}


def _item(item_id: str, ts: str, direction: str, kind: str, peer: dict, body: str, delivered_at: str | None, via: str) -> dict:
    body = body or ""
    return {"id": item_id, "ts": ts, "direction": direction, "kind": kind, "peer": peer, "body": body[:BODY_MAX],
            "truncated": len(body) > BODY_MAX, "delivered_at": delivered_at, "via": via}


def agent_traffic(app: "App", agent_id: str, limit: int = 200, before: str | None = None) -> dict:
    """`{items, has_more}`, newest first. Page backwards by passing the `ts` of the last item as `before`."""
    agent = app.store.agent_row(agent_id)
    limit = max(1, min(int(limit), 500))
    roster = _Roster(app, agent)
    db = app.db
    lead = agent["role"] == "lead"

    def rows(where: str, *params) -> list[dict]:
        """Items from all three sources whose timestamp satisfies `where` (written against `created_at`)."""
        out: list[dict] = []
        for r in db.all(f"SELECT * FROM inbox WHERE agent_id=? AND {where} ORDER BY created_at DESC, id DESC LIMIT ?",
                        agent_id, *params, limit + 1):
            data = json.loads(r["data"] or "{}")
            out.append(_item(f"q{r['id']}", r["created_at"], "in", r["kind"], roster.sender(r, data), r["body"],
                             r["delivered_at"], "queue"))
        for r in db.all(f"SELECT * FROM bus WHERE from_agent_id=? AND {where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
                        agent_id, *params, limit + 1):
            out.append(_item(r["id"], r["created_at"], "out", "message", roster.recipient(r), r["body"], None, "bus"))
        if lead:
            for r in db.all(f"SELECT * FROM messages WHERE thread_id=? AND agent_id=? AND role='agent' AND {where} "
                            "ORDER BY created_at DESC, seq DESC LIMIT ?", agent["thread_id"], agent_id, *params, limit + 1):
                kind = "question" if json.loads(r["meta"] or "{}").get("kind") == "question" else "reply"
                out.append(_item(r["id"], r["created_at"], "out", kind, YOU, r["content"], None, "thread"))
        out.sort(key=lambda i: (i["ts"], i["id"]), reverse=True)
        return out

    found = rows("created_at < ?", _stamp(before)) if before else rows("1=1")
    page = found[:limit]
    has_more = False
    if len(found) > limit:
        # Paging is by timestamp, so a page never ends in the middle of one: everything stamped with the same
        # millisecond as its last item comes along, and `has_more` says whether anything older exists.
        edge = page[-1]["ts"]
        have = {i["id"] for i in page}
        page += [i for i in rows("created_at = ?", edge) if i["id"] not in have]
        page.sort(key=lambda i: (i["ts"], i["id"]), reverse=True)
        has_more = any(i["ts"] < edge for i in found) or bool(rows("created_at < ?", edge)[:1])
    return {"items": page, "has_more": has_more}


def retune_agent(app: "App", agent_id: str, model: object = None, effort: object = None) -> dict:
    """Change the model or the effort one agent runs on. It applies from the agent's next model call. A lead's
    model is its thread's setting, so that change goes the way a change made in the thread's settings goes."""
    agent = app.store.agent_row(agent_id)
    if agent["status"] == "retired":
        raise Conflict(f"{agent['name']} has retired; what it ran on can no longer be changed")
    changes: dict = {}
    if model is not None:
        model_id = models.resolve(str(model))
        if not model_id:
            raise ValueError(f"unknown model '{model}'. Available: {', '.join(models.CATALOG)}")
        changes["model"] = model_id
    if effort is not None:
        if effort not in models.EFFORTS:
            raise ValueError(f"effort must be one of {models.EFFORTS}")
        changes["effort"] = effort
    if not changes:
        raise ValueError("give a 'model', an 'effort', or both")
    if agent["role"] == "lead" and app.store.thread_row(agent["thread_id"])["lead_agent_id"] == agent_id:
        app.apply_thread_settings(agent["thread_id"], changes, actor="user")
    else:
        changes = {k: v for k, v in changes.items() if agent[k] != v}
        if changes:
            app.store.set_agent(agent_id, **changes)
            summary = ", ".join(f"{k} = {v}" for k, v in changes.items())
            app.store.add_system_note(agent_id, f"Operator update: the user changed what you run on ({summary}). "
                                                "It applies from your next model call.")
    return app.store.agent_obj(agent_id)


def running_turns(app: "App") -> dict:
    """When the turn each running agent is in began: `{turns: [{agent_id, thread_id, turn, started_at}]}`.

    A turn opens with the row that delivers the agent's queue, which is the only kind of user row that both
    starts with text and carries the text of what was delivered in its tags. Rows written later in the turn
    start with tool results, or (a reply cut off by the output limit) carry a bare notice tag."""
    out = []
    for a in app.db.all("SELECT id, thread_id, turns, last_active_at FROM agents WHERE status='running' ORDER BY last_active_at"):
        started = None
        for row in app.db.all("SELECT created_at, meta FROM transcript WHERE agent_id=? AND role='user' "
                              "AND content LIKE '[{\"text\":%' ORDER BY seq DESC LIMIT 8", a["id"]):
            tags = json.loads(row["meta"] or "{}").get("tags") or []
            if tags and "text" in tags[0]:
                started = row["created_at"]
                break
        out.append({"agent_id": a["id"], "thread_id": a["thread_id"], "turn": a["turns"],
                    "started_at": started or a["last_active_at"]})
    return {"turns": out}
