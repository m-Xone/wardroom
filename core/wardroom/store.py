"""Domain layer over the database: every mutation goes through here so it is persisted AND announced."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from . import models, prompts
from .db import DB, dumps, new_id, now
from .events import Events

DEFAULT_PROFILE = {"verbosity": "normal", "tone": "", "instructions": ""}
DEFAULT_DEFAULTS = {"lead_model": models.DEFAULT_MODEL, "lead_effort": "medium",
                    "crew_model": models.DEFAULT_MODEL, "crew_effort": "high", "role_models": {}}
# Spending ceilings are in US dollars estimated at list prices; 0 switches a ceiling off. They are the user's
# control: agents are told about them but have no tool that raises them.
DEFAULT_LIMITS = {"max_concurrent_agents": 12, "max_agents_per_mission": 24, "max_concurrent_missions": 4,
                  "max_review_rounds": 3, "mission_budget_usd": 20.0, "daily_budget_usd": 100.0,
                  # minutes after which the lead reminds the user, once, of a question they have not answered; 0 = never
                  "question_reminder_minutes": 0}

TERMINAL_TASK = ("done", "failed", "cancelled")
OPEN_MISSION = ("queued", "running")
ZERO_USAGE = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0}


class NotFound(Exception):
    pass


def day_start() -> str:
    """Local midnight, as a UTC timestamp comparable with the ones in the database."""
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Store:
    def __init__(self, db: DB, events: Events):
        self.db = db
        self.events = events

    # ------------------------------------------------------------------ global settings
    def profile(self) -> dict:
        return {**DEFAULT_PROFILE, **self.db.get_setting("profile", {})}

    def defaults(self) -> dict:
        return {**DEFAULT_DEFAULTS, **self.db.get_setting("defaults", {})}

    def limits(self) -> dict:
        return {**DEFAULT_LIMITS, **self.db.get_setting("limits", {})}

    def model_for_role(self, role: str) -> tuple[str, str]:
        d = self.defaults()
        if role == "lead":
            return d["lead_model"], d["lead_effort"]
        return d["role_models"].get(role) or d["crew_model"], d["crew_effort"]

    # ------------------------------------------------------------------ threads
    def thread_row(self, thread_id: str) -> dict:
        row = self.db.one("SELECT * FROM threads WHERE id=?", thread_id)
        if not row:
            raise NotFound(f"thread {thread_id} not found")
        return row

    def thread_obj(self, row: dict | str) -> dict:
        if isinstance(row, str):
            row = self.thread_row(row)
        tid = row["id"]
        active = self.db.val("SELECT COUNT(*) FROM agents WHERE thread_id=? AND status IN ('running','queued')", tid)
        open_missions = self.db.val("SELECT COUNT(*) FROM missions WHERE thread_id=? AND status IN ('queued','running')", tid)
        last = self.db.one("SELECT role, content, created_at FROM messages WHERE thread_id=? AND role != 'notice' "
                           "ORDER BY seq DESC LIMIT 1", tid)
        return {
            "id": tid, "title": row["title"], "created_at": row["created_at"], "updated_at": row["updated_at"],
            "archived": bool(row["archived"]), "lead_agent_id": row["lead_agent_id"],
            "settings": json.loads(row["settings"]),
            "state": "working" if active else ("waiting" if open_missions else "idle"),
            "unread": row["unread"], "open_missions": open_missions, "active_agents": active,
            "open_questions": len(self.open_questions(tid)),      # questions from the lead that the user has not answered
            "last_message": {"role": last["role"], "preview": " ".join(last["content"].split())[:160],
                             "created_at": last["created_at"]} if last else None,
        }

    def touch_thread(self, thread_id: str, emit: bool = True, **fields: Any) -> None:
        self.db.update("threads", thread_id, **fields)
        if emit:
            self.events.emit("thread.updated", {"thread": self.thread_obj(thread_id)}, thread_id)

    def create_thread(self, title: str | None = None) -> dict:
        tid = new_id("th")
        d, p = self.defaults(), self.profile()
        ts = now()
        settings = {"model": d["lead_model"], "effort": d["lead_effort"], "verbosity": p["verbosity"],
                    "tone": "", "instructions": ""}
        with self.db.tx():
            self.db.insert("threads", {"id": tid, "title": (title or "New thread").strip()[:200], "created_at": ts,
                                       "updated_at": ts, "settings": dumps(settings)})
            lead = self.create_agent(tid, "lead", model=settings["model"], effort=settings["effort"], emit=False)
            self.db.update("threads", tid, lead_agent_id=lead["id"])
        thread = self.thread_obj(tid)
        self.events.emit("thread.created", {"thread": thread}, tid)
        self.events.emit("agent.created", {"agent": self.agent_obj(lead["id"])}, tid, lead["id"])
        return thread

    # ------------------------------------------------------------------ conversation
    @staticmethod
    def message_obj(row: dict) -> dict:
        return {"id": row["id"], "thread_id": row["thread_id"], "seq": row["seq"], "role": row["role"],
                "agent_id": row["agent_id"], "content": row["content"], "created_at": row["created_at"],
                "meta": json.loads(row["meta"])}

    def add_message(self, thread_id: str, role: str, content: str, agent_id: str | None = None,
                    meta: dict | None = None) -> dict:
        with self.db.tx():
            seq = self.db.val("UPDATE threads SET msg_seq = msg_seq + 1, updated_at=?, unread = unread + ? "
                              "WHERE id=? RETURNING msg_seq", now(), 1 if role == "agent" else 0, thread_id)
            if seq is None:
                raise NotFound(f"thread {thread_id} not found")
            row = {"id": new_id("msg"), "thread_id": thread_id, "seq": seq, "role": role, "agent_id": agent_id,
                   "content": content, "meta": dumps(meta or {}), "created_at": now()}
            self.db.insert("messages", row)
        msg = self.message_obj(row)
        self.events.emit("message.created", {"message": msg}, thread_id, agent_id)
        self.events.emit("thread.updated", {"thread": self.thread_obj(thread_id)}, thread_id)
        return msg

    def message_row(self, message_id: str) -> dict:
        row = self.db.one("SELECT * FROM messages WHERE id=?", message_id)
        if not row:
            raise NotFound(f"message {message_id} not found")
        return row

    def set_message_meta(self, message_id: str, meta: dict) -> dict:
        self.db.update("messages", message_id, meta=dumps(meta))
        msg = self.message_obj(self.message_row(message_id))
        self.events.emit("message.updated", {"message": msg}, msg["thread_id"], msg["agent_id"])
        self.events.emit("thread.updated", {"thread": self.thread_obj(msg["thread_id"])}, msg["thread_id"])
        return msg

    def open_questions(self, thread_id: str | None = None) -> list[dict]:
        """Questions the lead has put to the user (ask_user) that are still unanswered, oldest first. A question is
        an agent message whose meta is {kind: question, status: open | answered, options, mission_ids, answer}."""
        sql = ("SELECT * FROM messages WHERE role='agent' AND meta LIKE '%\"kind\":\"question\"%' "
               "AND meta LIKE '%\"status\":\"open\"%'")
        rows = self.db.all(sql + " AND thread_id=? ORDER BY seq", thread_id) if thread_id else self.db.all(sql + " ORDER BY created_at")
        return [m for m in map(self.message_obj, rows) if m["meta"].get("kind") == "question" and m["meta"].get("status") == "open"]

    # ------------------------------------------------------------------ agents
    def agent_row(self, agent_id: str) -> dict:
        row = self.db.one("SELECT * FROM agents WHERE id=?", agent_id)
        if not row:
            raise NotFound(f"agent {agent_id} not found")
        return row

    def agent_obj(self, row: dict | str) -> dict:
        if isinstance(row, str):
            row = self.agent_row(row)
        pending = self.db.val("SELECT COUNT(*) FROM inbox WHERE agent_id=? AND delivered_at IS NULL", row["id"])
        return {
            "id": row["id"], "thread_id": row["thread_id"], "mission_id": row["mission_id"], "task_id": row["task_id"],
            "role": row["role"], "name": row["name"], "model": row["model"], "effort": row["effort"],
            "status": row["status"], "activity": row["activity"], "pending_inbox": pending, "turns": row["turns"],
            "created_at": row["created_at"], "last_active_at": row["last_active_at"],
            "usage": {**ZERO_USAGE, **json.loads(row["usage"])}, "error": row["error"],
        }

    def create_agent(self, thread_id: str, role: str, mission_id: str | None = None, task_id: str | None = None,
                     model: str | None = None, effort: str | None = None, emit: bool = True) -> dict:
        default_model, default_effort = self.model_for_role(role)
        with self.db.tx():
            seqs = json.loads(self.db.val("SELECT agent_seq FROM threads WHERE id=?", thread_id) or "{}")
            n = seqs.get(role, 0) + 1
            seqs[role] = n
            self.db.update("threads", thread_id, agent_seq=dumps(seqs))
            label = prompts.role_label(role)
            name = label if (role in ("lead", "director") and n == 1) else f"{label} {n}"
            ts = now()
            row = {"id": new_id("ag"), "thread_id": thread_id, "mission_id": mission_id, "task_id": task_id,
                   "role": role, "name": name, "model": model or default_model, "effort": effort or default_effort,
                   "created_at": ts, "last_active_at": ts}
            self.db.insert("agents", row)
        if emit:
            self.events.emit("agent.created", {"agent": self.agent_obj(row["id"])}, thread_id, row["id"])
        return self.agent_row(row["id"])

    def set_agent(self, agent_id: str, **fields: Any) -> None:
        self.db.update("agents", agent_id, **fields)
        row = self.agent_row(agent_id)
        self.events.emit("agent.updated", {"agent": self.agent_obj(row)}, row["thread_id"], agent_id)

    def _release(self, agent_id: str) -> None:
        """An agent that was 'waiting' on work that has now settled goes back to 'idle' (still wakeable)."""
        if self.db.val("SELECT status FROM agents WHERE id=?", agent_id) == "waiting":
            self.set_agent(agent_id, status="idle", activity="")

    def agent_state(self, agent_id: str) -> dict:
        return json.loads(self.db.val("SELECT state FROM agents WHERE id=?", agent_id) or "{}")

    def patch_agent_state(self, agent_id: str, **changes: Any) -> dict:
        state = self.agent_state(agent_id)
        state.update(changes)
        self.db.update("agents", agent_id, state=dumps(state))
        return state

    def add_system_note(self, agent_id: str, text: str) -> None:
        """Queue an operator instruction; the runtime appends it as a mid-conversation system message at the next wake."""
        state = self.agent_state(agent_id)
        state.setdefault("system_notes", []).append(text)
        self.db.update("agents", agent_id, state=dumps(state))

    # ------------------------------------------------------------------ work queues (inbox)
    def push(self, agent_id: str, kind: str, body: str = "", sender: str = "system", data: dict | None = None,
             delay: float = 0, wake: bool = True) -> None:
        agent = self.agent_row(agent_id)
        ts = now()
        self.db.insert("inbox", {"agent_id": agent_id, "thread_id": agent["thread_id"], "kind": kind, "sender": sender,
                                 "body": body, "data": dumps(data or {}), "wake": 1 if wake else 0,
                                 "created_at": ts, "available_at": now(delay) if delay else ts})
        if wake and not delay and agent["status"] in ("idle", "waiting", "error"):
            self.set_agent(agent_id, status="queued")
        else:
            self.events.emit("agent.updated", {"agent": self.agent_obj(agent_id)}, agent["thread_id"], agent_id)

    def claim_inbox(self, agent_id: str) -> list[dict]:
        ts = now()
        with self.db.tx():
            rows = self.db.all("SELECT * FROM inbox WHERE agent_id=? AND delivered_at IS NULL AND available_at <= ? "
                               "ORDER BY id", agent_id, ts)
            if rows:
                self.db.run(f"UPDATE inbox SET delivered_at=? WHERE id IN ({','.join('?' * len(rows))})",
                            ts, *[r["id"] for r in rows])
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows

    def wakeable_agents(self) -> list[str]:
        return [r["agent_id"] for r in self.db.all(
            "SELECT DISTINCT agent_id FROM inbox WHERE delivered_at IS NULL AND wake=1 AND available_at <= ? "
            "ORDER BY id", now())]

    # ------------------------------------------------------------------ transcripts
    def append_transcript(self, agent_id: str, role: str, content: Any, meta: dict | None = None) -> dict:
        with self.db.tx():
            seq = (self.db.val("SELECT MAX(seq) FROM transcript WHERE agent_id=?", agent_id) or 0) + 1
            row = {"agent_id": agent_id, "seq": seq, "role": role, "content": dumps(content),
                   "meta": dumps(meta or {}), "created_at": now()}
            self.db.insert("transcript", row)
        item = transcript_item(row)
        thread_id = self.db.val("SELECT thread_id FROM agents WHERE id=?", agent_id)
        self.events.emit("agent.step", {"agent_id": agent_id, "item": item}, thread_id, agent_id)
        return row

    def transcript_messages(self, agent_id: str) -> list[dict]:
        rows = self.db.all("SELECT role, content FROM transcript WHERE agent_id=? ORDER BY seq", agent_id)
        return [{"role": r["role"], "content": json.loads(r["content"])} for r in rows]

    # ------------------------------------------------------------------ missions / tasks / bus
    def mission_row(self, mission_id: str) -> dict:
        row = self.db.one("SELECT * FROM missions WHERE id=?", mission_id)
        if not row:
            raise NotFound(f"mission {mission_id} not found")
        return row

    def mission_obj(self, row: dict | str) -> dict:
        if isinstance(row, str):
            row = self.mission_row(row)
        counts = {r["status"]: r["n"] for r in self.db.all(
            "SELECT status, COUNT(*) AS n FROM tasks WHERE mission_id=? GROUP BY status", row["id"])}
        data = json.loads(row.get("data") or "{}")
        return {
            # hold: null, or {reason: budget | waiting | stalled | error | paused, since, detail} while the mission
            # is open but deliberately not being driven forward.
            "spent_usd": self.mission_spent(row["id"]), "budget_usd": data.get("budget_usd") or 0,
            "hold": data.get("hold") if row["status"] in OPEN_MISSION else None,
            "id": row["id"], "thread_id": row["thread_id"], "title": row["title"], "brief": row["brief"],
            "status": row["status"], "director_agent_id": row["director_agent_id"], "created_at": row["created_at"],
            "started_at": row["started_at"], "finished_at": row["finished_at"], "report": row["report"],
            "counts": {"tasks": sum(counts.values()), "done": counts.get("done", 0),
                       "running": counts.get("running", 0) + counts.get("review", 0),
                       "failed": counts.get("failed", 0)},
        }

    def mission_data(self, mission_id: str) -> dict:
        return json.loads(self.db.val("SELECT data FROM missions WHERE id=?", mission_id) or "{}")

    def patch_mission_data(self, mission_id: str, emit: bool = True, **changes: Any) -> dict:
        data = self.mission_data(mission_id)
        data.update(changes)
        self.db.update("missions", mission_id, data=dumps(data))
        if emit:
            obj = self.mission_obj(mission_id)
            self.events.emit("mission.updated", {"mission": obj}, obj["thread_id"])
        return data

    def mission_spent(self, mission_id: str) -> float:
        rows = self.db.all("SELECT usage FROM agents WHERE mission_id=?", mission_id)
        return round(sum(json.loads(r["usage"]).get("cost_usd", 0) for r in rows), 4)

    def spent_today(self) -> float:
        return self.usage_sum(since=day_start())["cost_usd"]

    def set_mission(self, mission_id: str, **fields: Any) -> dict:
        self.db.update("missions", mission_id, **fields)
        obj = self.mission_obj(mission_id)
        if obj["status"] not in OPEN_MISSION:
            for a in self.db.all("SELECT id FROM agents WHERE mission_id=? AND status='waiting'", mission_id):
                self._release(a["id"])
        self.events.emit("mission.updated", {"mission": obj}, obj["thread_id"])
        self.events.emit("thread.updated", {"thread": self.thread_obj(obj["thread_id"])}, obj["thread_id"])
        return obj

    def task_row(self, task_id: str) -> dict:
        row = self.db.one("SELECT * FROM tasks WHERE id=?", task_id)
        if not row:
            raise NotFound(f"task {task_id} not found")
        return row

    @staticmethod
    def task_obj(row: dict) -> dict:
        return {
            "id": row["id"], "thread_id": row["thread_id"], "mission_id": row["mission_id"], "key": row["key"],
            "kind": row["kind"], "title": row["title"], "description": row["description"], "role": row["role"],
            "status": row["status"], "assignee_agent_id": row["assignee_agent_id"],
            "depends_on": json.loads(row["depends_on"]), "review_of": row["review_of"],
            "reviewers": json.loads(row["reviewers"]), "attempt": row["attempt"], "result": row["result"],
            "created_by": row["created_by"], "created_at": row["created_at"], "updated_at": row["updated_at"],
        }

    def create_task(self, thread_id: str, title: str, *, mission_id: str | None = None, kind: str = "work",
                    description: str = "", role: str = "", status: str = "blocked", depends_on: list[str] | None = None,
                    review_of: str | None = None, reviewers: list[str] | None = None, created_by: str = "user",
                    key: str | None = None, data: dict | None = None) -> dict:
        with self.db.tx():
            n = self.db.val("UPDATE threads SET task_seq = task_seq + 1 WHERE id=? RETURNING task_seq", thread_id)
            ts = now()
            row = {"id": new_id("tk"), "thread_id": thread_id, "mission_id": mission_id, "key": key or f"T{n}",
                   "kind": kind, "title": title.strip()[:300], "description": description, "role": role,
                   "status": status, "depends_on": dumps(depends_on or []), "review_of": review_of,
                   "reviewers": dumps(reviewers or []), "created_by": created_by, "created_at": ts, "updated_at": ts,
                   "data": dumps(data or {})}
            self.db.insert("tasks", row)
        full = self.task_row(row["id"])
        self.events.emit("task.created", {"task": self.task_obj(full)}, thread_id)
        return full

    def set_task(self, task_id: str, **fields: Any) -> dict:
        self.db.update("tasks", task_id, updated_at=now(), **fields)
        row = self.task_row(task_id)
        self.events.emit("task.updated", {"task": self.task_obj(row)}, row["thread_id"])
        if row["status"] in TERMINAL_TASK and row["assignee_agent_id"]:
            self._release(row["assignee_agent_id"])
        if row["mission_id"]:
            self.events.emit("mission.updated", {"mission": self.mission_obj(row["mission_id"])}, row["thread_id"])
        return row

    @staticmethod
    def bus_obj(row: dict) -> dict:
        return {"id": row["id"], "thread_id": row["thread_id"], "mission_id": row["mission_id"],
                "from_agent_id": row["from_agent_id"], "from_name": row["from_name"], "to": row["to_addr"],
                "to_name": row["to_name"], "body": row["body"], "created_at": row["created_at"]}

    def add_bus(self, thread_id: str, mission_id: str | None, from_agent_id: str | None, from_name: str,
                to_addr: str, to_name: str, body: str) -> dict:
        row = {"id": new_id("bm"), "thread_id": thread_id, "mission_id": mission_id, "from_agent_id": from_agent_id,
               "from_name": from_name, "to_addr": to_addr, "to_name": to_name, "body": body, "created_at": now()}
        self.db.insert("bus", row)
        obj = self.bus_obj(row)
        self.events.emit("bus.message", {"message": obj}, thread_id, from_agent_id)
        return obj

    # ------------------------------------------------------------------ memory & notes
    @staticmethod
    def memory_obj(row: dict) -> dict:
        return {"id": row["id"], "kind": row["kind"], "scope": row["scope"], "thread_id": row["thread_id"],
                "title": row["title"], "content": row["content"], "tags": json.loads(row["tags"]),
                "pinned": bool(row["pinned"]), "source": row["source"], "created_at": row["created_at"],
                "updated_at": row["updated_at"]}

    def memory_row(self, memory_id: str) -> dict:
        row = self.db.one("SELECT * FROM memory WHERE id=?", memory_id)
        if not row:
            raise NotFound(f"memory {memory_id} not found")
        return row

    def _memory_log(self, op: str, row: dict, actor: str) -> None:
        self.db.insert("memory_log", {"ts": now(), "op": op, "memory_id": row["id"], "kind": row["kind"],
                                      "scope": row["scope"], "thread_id": row["thread_id"], "title": row["title"],
                                      "actor": actor})

    def memory_list(self, kind: str | None = None, scope: str | None = None, thread_id: str | None = None,
                    q: str | None = None, limit: int = 500) -> list[dict]:
        sql, params = "SELECT * FROM memory WHERE 1=1", []
        if kind:
            sql += " AND kind=?"; params.append(kind)
        if scope:
            sql += " AND scope=?"; params.append(scope)
        if thread_id:
            sql += " AND thread_id=?"; params.append(thread_id)
        if q:
            sql += " AND (title LIKE ? OR content LIKE ? OR tags LIKE ?)"
            params += [f"%{q}%"] * 3
        sql += " ORDER BY pinned DESC, updated_at DESC LIMIT ?"
        return [self.memory_obj(r) for r in self.db.all(sql, *params, limit)]

    def memory_create(self, *, kind: str, scope: str, title: str, content: str = "", thread_id: str | None = None,
                      tags: list[str] | None = None, pinned: bool = False, source: str = "user",
                      actor: str = "user") -> dict:
        if kind not in ("memory", "note"):
            raise ValueError("kind must be 'memory' or 'note'")
        if scope not in ("global", "thread"):
            raise ValueError("scope must be 'global' or 'thread'")
        if scope == "thread" and not thread_id:
            raise ValueError("thread-scoped items need a thread_id")
        ts = now()
        row = {"id": new_id("me"), "kind": kind, "scope": scope, "thread_id": thread_id if scope == "thread" else None,
               "title": title.strip()[:300] or "Untitled", "content": content, "tags": dumps(tags or []),
               "pinned": 1 if pinned else 0, "source": source, "created_at": ts, "updated_at": ts}
        with self.db.tx():
            self.db.insert("memory", row)
            self._memory_log("created", row, actor)
        obj = self.memory_obj(row)
        self.events.emit("memory.changed", {"op": "created", "id": obj["id"], "memory": obj}, obj["thread_id"])
        return obj

    def memory_update(self, memory_id: str, actor: str = "user", **fields: Any) -> dict:
        row = self.memory_row(memory_id)
        allowed = {k: v for k, v in fields.items() if k in ("title", "content", "tags", "pinned", "kind", "scope", "thread_id") and v is not None}
        if "tags" in allowed:
            allowed["tags"] = dumps(allowed["tags"])
        if "pinned" in allowed:
            allowed["pinned"] = 1 if allowed["pinned"] else 0
        if allowed.get("scope", row["scope"]) == "global":
            allowed["thread_id"] = None
        elif not allowed.get("thread_id", row["thread_id"]):
            raise ValueError("thread-scoped items need a thread_id")
        with self.db.tx():
            self.db.update("memory", memory_id, updated_at=now(), **allowed)
            row = self.memory_row(memory_id)
            self._memory_log("updated", row, actor)
        obj = self.memory_obj(row)
        self.events.emit("memory.changed", {"op": "updated", "id": obj["id"], "memory": obj}, obj["thread_id"])
        return obj

    def memory_delete(self, memory_id: str, actor: str = "user") -> None:
        row = self.memory_row(memory_id)
        with self.db.tx():
            self.db.run("DELETE FROM memory WHERE id=?", memory_id)
            self._memory_log("deleted", row, actor)
        self.events.emit("memory.changed", {"op": "deleted", "id": memory_id}, row["thread_id"])

    def memory_changes_since(self, log_id: int, thread_id: str, exclude_actor: str) -> tuple[int, list[dict]]:
        rows = self.db.all("SELECT * FROM memory_log WHERE id > ? AND actor != ? AND (scope='global' OR thread_id=?) "
                           "ORDER BY id", log_id, exclude_actor, thread_id)
        top = self.db.val("SELECT COALESCE(MAX(id), 0) FROM memory_log")
        return top, rows

    # ------------------------------------------------------------------ usage
    def add_usage(self, agent_id: str, model: str, usage: dict) -> None:
        agent = self.agent_row(agent_id)
        cost = models.cost_usd(model, usage)
        delta = {"input_tokens": usage.get("input_tokens") or 0, "output_tokens": usage.get("output_tokens") or 0,
                 "cache_read_tokens": usage.get("cache_read_input_tokens") or 0,
                 "cache_write_tokens": usage.get("cache_creation_input_tokens") or 0, "cost_usd": cost}
        total = {**ZERO_USAGE, **json.loads(agent["usage"])}
        for k, v in delta.items():
            total[k] = round(total[k] + v, 6) if k == "cost_usd" else total[k] + v
        self.db.update("agents", agent_id, usage=dumps(total))
        self.db.insert("usage_log", {"ts": now(), "thread_id": agent["thread_id"], "agent_id": agent_id, "model": model,
                                     "input_tokens": delta["input_tokens"], "output_tokens": delta["output_tokens"],
                                     "cache_read_tokens": delta["cache_read_tokens"],
                                     "cache_write_tokens": delta["cache_write_tokens"], "cost_usd": cost})

    def usage_sum(self, thread_id: str | None = None, since: str | None = None) -> dict:
        sql = ("SELECT COALESCE(SUM(input_tokens),0) AS input_tokens, COALESCE(SUM(output_tokens),0) AS output_tokens, "
               "COALESCE(SUM(cache_read_tokens),0) AS cache_read_tokens, COALESCE(SUM(cache_write_tokens),0) AS cache_write_tokens, "
               "COALESCE(SUM(cost_usd),0) AS cost_usd, COUNT(*) AS requests FROM usage_log WHERE 1=1")
        params: list = []
        if thread_id:
            sql += " AND thread_id=?"; params.append(thread_id)
        if since:
            sql += " AND ts >= ?"; params.append(since)
        row = self.db.one(sql, *params) or {}
        row["cost_usd"] = round(row.get("cost_usd") or 0, 4)
        return row

    # ------------------------------------------------------------------ schedules
    @staticmethod
    def schedule_obj(row: dict) -> dict:
        return {"id": row["id"], "thread_id": row["thread_id"], "agent_id": row["agent_id"], "note": row["note"],
                "next_run_at": row["next_run_at"], "every_seconds": row["every_seconds"], "enabled": bool(row["enabled"])}


# ---------------------------------------------------------------------- transcript display normalisation

def _flatten(content: Any, limit: int = 12_000) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                parts.append(b.get("text") or f"[{b.get('type', 'block')}]")
            else:
                parts.append(str(b))
        text = "\n".join(parts)
    else:
        text = "" if content is None else json.dumps(content, ensure_ascii=False)[:limit]
    return text if len(text) <= limit else text[:limit] + f"\n… [{len(text) - limit} more characters]"


def _server_result_summary(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, list):
        titles = [c.get("title") or c.get("url") or "" for c in content if isinstance(c, dict)]
        return f"{len(content)} result(s)" + (": " + "; ".join(t for t in titles[:6] if t) if any(titles) else "")
    if isinstance(content, dict):
        if content.get("error_code"):
            return f"error: {content['error_code']}"
        return str(content.get("url") or content.get("type") or "result")
    return "result"


def transcript_item(row: dict) -> dict:
    content = json.loads(row["content"]) if isinstance(row["content"], str) else row["content"]
    meta = json.loads(row["meta"]) if isinstance(row["meta"], str) else row["meta"]
    blocks: list[dict] = []
    if row["role"] == "system":
        blocks.append({"type": "system", "text": content if isinstance(content, str) else _flatten(content)})
    elif row["role"] == "user":
        tags = list(meta.get("tags", []))
        for b in content if isinstance(content, list) else [{"type": "text", "text": str(content)}]:
            if b.get("type") == "tool_result":
                blocks.append({"type": "tool_result", "tool_use_id": b.get("tool_use_id"),
                               "is_error": bool(b.get("is_error")), "text": _flatten(b.get("content"))})
            else:
                tag = tags.pop(0) if tags else {}
                blocks.append({"type": "inbox", "kind": tag.get("kind", "note"), "from": tag.get("from", "system"),
                               "text": tag.get("text") or _flatten(b.get("text", ""))})
    else:
        for b in content:
            t = b.get("type")
            if t == "text":
                blocks.append({"type": "text", "text": b.get("text", "")})
            elif t in ("thinking", "redacted_thinking"):
                blocks.append({"type": "thinking", "text": b.get("thinking", "") or ""})
            elif t == "tool_use":
                blocks.append({"type": "tool_use", "id": b.get("id"), "name": b.get("name"), "input": b.get("input", {})})
            elif t == "server_tool_use":
                blocks.append({"type": "server_tool", "name": b.get("name"), "input": b.get("input", {})})
            elif t == "compaction":
                blocks.append({"type": "compaction", "text": "Earlier context was compacted into a summary."})
            elif t == "fallback":
                blocks.append({"type": "system", "text": "A fallback model continued this turn."})
            elif t and t.endswith("_tool_result"):
                blocks.append({"type": "server_tool_result", "name": t.removesuffix("_tool_result"),
                               "text": _server_result_summary(b)})
    return {"seq": row["seq"], "role": row["role"], "created_at": row["created_at"], "blocks": blocks}
