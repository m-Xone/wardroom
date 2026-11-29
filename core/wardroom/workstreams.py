"""Workstreams: a part of a mission with a director, a crew, a budget and a definition of done of its own.

A workstream is one task on its parent's board and one mission underneath it. To the parent it behaves like any task:
it can wait for others, others can wait for it, it can be cancelled or replaced. Its director plans and staffs it, and
an independent inspector checks it before it counts, which makes every workstream a milestone. If the inspector would
not accept it, the task is disputed: nothing that depends on it starts until the parent's director decides.

A mixin of `Orchestrator` (orchestrator.py); see orch_common.py for why.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from .db import dumps, new_id, now
from .orch_common import OPEN_TASK, OrchestrationError, task_data
from .store import OPEN_MISSION, TERMINAL_TASK

if TYPE_CHECKING:
    from .app import App

MAX_DEPTH = 2                  # a mission may have workstreams, and those may have workstreams; no deeper


class WorkstreamsMixin:
    app: "App"

    @staticmethod
    def parent_of(m: dict) -> dict | None:
        """{mission, task} of the mission this one is a workstream of."""
        return json.loads(m.get("data") or "{}").get("parent") or None

    def lineage_of(self, mission_id: str) -> list[dict]:
        """The mission, its parent, and so on up."""
        out, seen = [], set()
        while mission_id and mission_id not in seen:
            seen.add(mission_id)
            m = self.db.one("SELECT * FROM missions WHERE id=?", mission_id)
            if not m:
                break
            out.append(m)
            mission_id = (self.parent_of(m) or {}).get("mission")
        return out

    def children_of(self, mission_id: str, only_open: bool = True) -> list[dict]:
        rows = self.db.all("SELECT * FROM missions WHERE data LIKE ?" + (" AND status IN ('queued','running')" if only_open else ""),
                           f'%"mission":"{mission_id}"%')
        return [m for m in rows if (self.parent_of(m) or {}).get("mission") == mission_id]

    def open_workstream(self, agent: dict, key: str, title: str, brief: str, done_when: str, budget_usd: float | None,
                        depends_on: list | None, checks: list | None) -> dict:
        m = self._mission_of(agent)
        if agent["role"] != "director" or agent["id"] != m["director_agent_id"]:
            raise OrchestrationError("only the mission's director opens a workstream")
        if m["status"] != "running":
            raise OrchestrationError(f"mission is {m['status']}; no workstream can be opened")
        self._refuse_while_inspected(m)
        if len(self.lineage_of(m["id"])) > MAX_DEPTH:
            raise OrchestrationError("workstreams are nested as deep as they go here: plan tasks instead")
        key = (key or "").strip()
        if not key or self.db.val("SELECT 1 FROM tasks WHERE mission_id=? AND key=?", m["id"], key):
            raise OrchestrationError(f"a workstream needs a key of its own; '{key}' is empty or taken")
        if not (done_when or "").strip() or not (brief or "").strip():
            raise OrchestrationError("a workstream needs a brief and `done_when`: they are all its director gets, and what its inspector checks")
        if budget_usd is not None and float(budget_usd) <= 0:
            raise OrchestrationError("cap_usd must be more than 0, or left out to share the mission's budget")
        board = {t["key"]: t["id"] for t in self.db.all("SELECT key, id FROM tasks WHERE mission_id=?", m["id"])}
        unknown = [d for d in depends_on or [] if d not in board and d not in board.values()]
        if unknown:
            raise OrchestrationError(f"unknown task(s) in depends_on: {', '.join(map(str, unknown))}")
        spec = {"done_when": done_when.strip(), "budget_usd": float(budget_usd or 0), "checks": self.clean_checks(checks)}
        row = self.store.create_task(m["thread_id"], title, mission_id=m["id"], kind="work", description=brief, role="director", status="blocked",
                                     depends_on=[board.get(d, d) for d in depends_on or []], created_by=agent["id"], key=key,
                                     data={"workstream": spec})
        self.schedule(m["id"])
        return self.store.task_obj(self.store.task_row(row["id"]))

    def _start_workstream(self, m: dict, t: dict, by_id: dict) -> None:
        spec = task_data(t)["workstream"]
        brief = f"{t['description']}\n\n## The mission this is part of: {m['title']}\n{m['brief']}"
        deps = self._deps_section(t, by_id)
        if deps:
            brief += f"\n\n{deps}"
        data = {"budget_usd": spec["budget_usd"], "mode": "crew", "done_when": spec["done_when"], "checks": spec["checks"],
                "parent": {"mission": m["id"], "task": t["id"]}, "profile": json.loads(m["data"] or "{}").get("profile") or "standard"}
        with self.db.tx():
            row = {"id": new_id("mi"), "thread_id": m["thread_id"], "title": t["title"], "brief": brief, "status": "queued",
                   "created_by": t["created_by"], "created_at": now(), "data": dumps(data)}
            self.db.insert("missions", row)
            child = self.store.mission_row(row["id"])
            self._start(child)
            director = self.store.mission_row(row["id"])["director_agent_id"]
            t.update(self.store.set_task(t["id"], status="running", assignee_agent_id=director, data=dumps({**task_data(t), "child": row["id"]})))
        self.app.events.emit("mission.created", {"mission": self.store.mission_obj(row["id"])}, m["thread_id"])

    def _workstream_ended(self, child: dict, status: str, report: str) -> bool:
        """The child mission is over: settle the parent's task. True when there was a parent to tell."""
        parent = self.parent_of(child)
        if not parent:
            return False
        m = self.db.one("SELECT * FROM missions WHERE id=?", parent["mission"])
        t = self.db.one("SELECT * FROM tasks WHERE id=?", parent["task"])
        if not m or not t or t["status"] in TERMINAL_TASK or m["status"] not in OPEN_MISSION:
            return True
        name = f"Workstream {t['key']} \"{t['title']}\""
        check = (self._check(child["id"]) or {}).get("state")
        if status == "done" and check in ("skipped", "unavailable"):
            self.store.set_task(t["id"], status="disputed", result=report, data=dumps({**task_data(t), "review_unresolved": True}))
            self._notify_director(m, f"{name} handed in its report WITHOUT passing its independent check, so it is disputed. Nothing that depends "
                                     "on it starts until you decide with `update_task`: status 'accept' (with a note), or 'cancelled'; or open a "
                                     f"replacement.\n\n{report}", t)
        elif status == "done":
            self._work_settled(m, self.store.set_task(t["id"], status="done", result=report),
                               f"{name} is done and was accepted by its inspector.\n\n{report}" if check == "accepted" else f"{name} is done.\n\n{report}")
        else:
            row = self.store.set_task(t["id"], status="cancelled" if status == "cancelled" else "failed", result=report)
            self._notify_director(m, f"{name} was {'cancelled' if status == 'cancelled' else 'closed as FAILED'}.\n\n{report}", row)
        self.schedule(m["id"])
        return True

    def _cancel_child(self, t: dict) -> None:
        """A workstream's task was closed from the parent's side: its mission is called off with it."""
        child = task_data(t).get("child")
        m = self.db.one("SELECT * FROM missions WHERE id=?", child) if child else None
        if m and m["status"] in OPEN_MISSION:
            self.cancel_mission(child, by="parent")
