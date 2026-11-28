"""Missions, the thread task queue, review loops, and inter-agent messaging.

Nothing in here calls a model. It is the deterministic machinery around the agents:

  work order -> mission (queued) -> director agent picks it up -> tasks on the thread task queue
  -> a specialist agent per ready task -> optional review tasks -> revise loop -> director notified
  -> director completes the mission -> report lands in the lead agent's work queue.
"""
from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING

from . import prompts
from .db import dumps, now, parse_ts
from .store import OPEN_MISSION, TERMINAL_TASK, day_start

if TYPE_CHECKING:
    from .app import App

STALL_SECONDS = 120            # how long a mission may be completely quiet before the watchdog looks at it
MAX_NUDGES = 3                 # prompts to a stuck assignee or director before giving up on prompting
WAIT_REMINDER_SECONDS = 1800   # an unanswered question to the lead earns it one reminder after this long
BUDGET_WARNING = 0.8           # the director is told when this share of the mission budget is spent


class OrchestrationError(Exception):
    """Raised for invalid requests by agents; surfaced to them as a tool error they can correct."""


def excerpt(text: str | None, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + f"\n… [truncated, {len(text) - limit} more characters; use get_task for the full text]"


class Orchestrator:
    def __init__(self, app: "App"):
        self.app = app
        self.db = app.db
        self.store = app.store
        self._daily: tuple[float, bool] | None = None      # (checked at, over the daily ceiling)
        self._daily_announced: set[tuple] = set()

    # ================================================================== missions
    def submit(self, thread_id: str, title: str, brief: str, created_by: str) -> dict:
        from .db import new_id
        row = {"id": new_id("mi"), "thread_id": thread_id, "title": title.strip()[:200] or "Untitled mission",
               "brief": brief, "status": "queued", "created_by": created_by, "created_at": now(),
               "data": dumps({"budget_usd": float(self.store.limits()["mission_budget_usd"] or 0)})}
        self.db.insert("missions", row)
        obj = self.store.mission_obj(row["id"])
        self.app.events.emit("mission.created", {"mission": obj}, thread_id)
        self.app.events.emit("thread.updated", {"thread": self.store.thread_obj(thread_id)}, thread_id)
        return obj

    def tick(self) -> None:
        """Dispatcher: move queued work orders to a director as capacity allows."""
        limit = self.store.limits()["max_concurrent_missions"]
        running = self.db.val("SELECT COUNT(*) FROM missions WHERE status='running'")
        for m in self.db.all("SELECT * FROM missions WHERE status='queued' ORDER BY created_at"):
            if running >= limit:
                break
            self._start(m)
            running += 1

    def _start(self, m: dict) -> None:
        director = self.store.create_agent(m["thread_id"], "director", mission_id=m["id"])
        self.store.set_mission(m["id"], status="running", director_agent_id=director["id"], started_at=now())
        self.store.add_message(m["thread_id"], "notice", f"Mission started: {m['title']}",
                               meta={"kind": "mission_started", "mission_id": m["id"]})
        self.store.push(director["id"], "mission_kickoff", self.work_order(m), sender="lead", data={"mission_id": m["id"]})

    def work_order(self, m: dict) -> str:
        """What a director is handed for mission `m`: at kick-off, and again when an heir takes the seat over."""
        limits = self.store.limits()
        body = (f"# Work order: {m['title']}\n\n{m['brief']}\n\n"
                f"## Roles you can staff\n{prompts.roster_text()}\n\n"
                f"## Limits\nUp to {limits['max_agents_per_mission']} agents working at once on this mission; "
                f"up to {limits['max_review_rounds']} review rounds per task. "
                f"Suggested output folder in the shared workspace: `missions/{m['id']}/`.")
        budget = float(json.loads(m["data"] or "{}").get("budget_usd") or 0)
        if budget:
            body += (f"\n\n## Budget\nThe user allows about ${budget:.2f} of model usage for this mission (estimated at list "
                     f"prices, across every agent on it). Size the crew to fit. You will be told at {int(BUDGET_WARNING * 100)}%; "
                     "at 100% the mission pauses until the user raises the budget, so deliver before it runs out.")
        return body

    def complete_mission(self, agent: dict, report: str) -> dict:
        m = self._mission_of(agent)
        if agent["id"] != m["director_agent_id"]:
            raise OrchestrationError("only the mission's director can complete it")
        if m["status"] != "running":
            raise OrchestrationError(f"mission is already {m['status']}")
        self._close_tasks(m["id"])
        obj = self.store.set_mission(m["id"], status="done", finished_at=now(), report=report)
        self._report_to_lead(m, f"Mission \"{m['title']}\" finished.\n\n{report}", "done")
        self.app.lineage.ask_legacy(agent["id"], f"the mission \"{m['title']}\" is complete")
        return obj

    def fail_mission(self, mission_id: str, reason: str) -> None:
        m = self.store.mission_row(mission_id)
        if m["status"] not in OPEN_MISSION:
            return
        self._close_tasks(mission_id)
        self.store.set_mission(mission_id, status="failed", finished_at=now(), report=reason)
        self._report_to_lead(m, f"Mission \"{m['title']}\" failed: {reason}", "failed")
        if m["director_agent_id"]:
            self.app.lineage.ask_legacy(m["director_agent_id"], f"the mission \"{m['title']}\" failed")

    def cancel_mission(self, mission_id: str, by: str) -> dict:
        m = self.store.mission_row(mission_id)
        if m["status"] not in OPEN_MISSION:
            return self.store.mission_obj(m)
        self._close_tasks(mission_id)
        for a in self.db.all("SELECT id FROM agents WHERE mission_id=? AND status IN ('running','queued')", mission_id):
            self.app.runtime.interrupt(a["id"])
        self.db.run("UPDATE inbox SET delivered_at=? WHERE delivered_at IS NULL AND agent_id IN "
                    "(SELECT id FROM agents WHERE mission_id=?)", now(), mission_id)
        obj = self.store.set_mission(mission_id, status="cancelled", finished_at=now())
        self.store.add_message(m["thread_id"], "notice", f"Mission cancelled: {m['title']}",
                               meta={"kind": "mission_finished", "mission_id": mission_id, "status": "cancelled"})
        if by == "user":
            lead = self.store.thread_row(m["thread_id"])["lead_agent_id"]
            self.store.push(lead, "notice", f"The user cancelled mission \"{m['title']}\" from the UI.", wake=False)
        return obj

    def _close_tasks(self, mission_id: str) -> None:
        for t in self.db.all("SELECT id FROM tasks WHERE mission_id=? AND status NOT IN ('done','failed','cancelled')", mission_id):
            self.store.set_task(t["id"], status="cancelled")

    def _report_to_lead(self, m: dict, body: str, status: str) -> None:
        self.store.add_message(m["thread_id"], "notice", f"Mission {status}: {m['title']}",
                               meta={"kind": "mission_finished", "mission_id": m["id"], "status": status})
        lead = self.store.thread_row(m["thread_id"])["lead_agent_id"]
        self.store.push(lead, "mission_report", body, sender="director", data={"mission_id": m["id"], "status": status})

    def _mission_of(self, agent: dict) -> dict:
        if not agent["mission_id"]:
            raise OrchestrationError("this agent is not part of a mission")
        return self.store.mission_row(agent["mission_id"])

    # ================================================================== planning
    def plan_tasks(self, agent: dict, specs: list[dict]) -> list[dict]:
        m = self._mission_of(agent)
        if m["status"] != "running":
            raise OrchestrationError(f"mission is {m['status']}; no new tasks can be added")
        existing = {t["key"]: t["id"] for t in self.db.all("SELECT key, id FROM tasks WHERE mission_id=?", m["id"])}
        existing_ids = set(existing.values())
        seen: set[str] = set()
        for s in specs:
            key = (s.get("key") or "").strip()
            if key:
                if key in existing or key in seen:
                    raise OrchestrationError(f"task key '{key}' is already used in this mission")
                seen.add(key)
            role = s.get("role", "")
            if role not in prompts.ROLES or role == "director":
                raise OrchestrationError(f"unknown role '{role}'. Valid roles: {', '.join(prompts.CREW_ROLE_IDS)}")
            for r in s.get("reviewers") or []:
                if r not in prompts.REVIEW_ROLE_IDS:
                    raise OrchestrationError(f"'{r}' is not a review role. Review roles: {', '.join(prompts.REVIEW_ROLE_IDS)}")
            for d in s.get("depends_on") or []:
                if d not in existing and d not in existing_ids and d not in {x.get("key") for x in specs}:
                    raise OrchestrationError(f"task '{key or s.get('title')}' depends on unknown task '{d}'")
        self._check_acyclic(specs)
        created: list[dict] = []
        key_to_id = dict(existing)
        with self.db.tx():
            # Two passes so tasks may depend on tasks defined later in the same call.
            for s in specs:
                row = self.store.create_task(m["thread_id"], s["title"], mission_id=m["id"], kind="work",
                                             description=s.get("description", ""), role=s["role"], status="blocked",
                                             reviewers=list(dict.fromkeys(s.get("reviewers") or [])),
                                             created_by=agent["id"], key=(s.get("key") or "").strip() or None)
                key_to_id[row["key"]] = row["id"]
                created.append(row)
            for s, row in zip(specs, created):
                deps = [key_to_id.get(d, d) for d in (s.get("depends_on") or [])]
                if deps:
                    # through the store, so the live views learn what each task is waiting for
                    self.store.set_task(row["id"], depends_on=dumps(deps))
        self.schedule(m["id"])
        return [self.store.task_obj(self.store.task_row(r["id"])) for r in created]

    @staticmethod
    def _check_acyclic(specs: list[dict]) -> None:
        graph = {s.get("key"): [d for d in (s.get("depends_on") or [])] for s in specs if s.get("key")}
        state: dict[str, int] = {}

        def visit(k: str) -> None:
            if state.get(k) == 1:
                raise OrchestrationError(f"dependency cycle involving task '{k}'")
            if state.get(k) == 2 or k not in graph:
                return
            state[k] = 1
            for d in graph[k]:
                visit(d)
            state[k] = 2

        for k in graph:
            visit(k)

    # ================================================================== scheduling
    def schedule(self, mission_id: str) -> None:
        """Unblock tasks whose dependencies are done and staff every ready task, up to the mission's agent cap."""
        m = self.store.mission_row(mission_id)
        if m["status"] != "running" or self._hold_reason(m) == "budget":
            return                # a mission paused at its budget staffs nothing new until the user raises it
        tasks = self.db.all("SELECT * FROM tasks WHERE mission_id=? ORDER BY created_at, rowid", mission_id)
        by_id = {t["id"]: t for t in tasks}
        for t in tasks:
            if t["status"] != "blocked":
                continue
            deps = [by_id[d] for d in json.loads(t["depends_on"]) if d in by_id]
            if all(d["status"] == "done" for d in deps):
                t.update(self.store.set_task(t["id"], status="ready"))
            elif any(d["status"] in ("failed", "cancelled") for d in deps):
                data = json.loads(t["data"])
                if not data.get("dep_failed_notified"):
                    data["dep_failed_notified"] = True
                    self.db.update("tasks", t["id"], data=dumps(data))
                    bad = ", ".join(d["key"] for d in deps if d["status"] in ("failed", "cancelled"))
                    self._notify_director(m, f"Task {t['key']} \"{t['title']}\" cannot start: its dependency {bad} did not "
                                             f"complete. Re-plan (add a replacement task, or cancel {t['key']}).", t)
        cap = self.store.limits()["max_agents_per_mission"]
        active = sum(1 for t in tasks if t["status"] == "running")
        for t in tasks:
            if t["status"] == "ready" and not t["assignee_agent_id"]:
                if active >= cap:
                    break
                self._assign(m, t, by_id)
                active += 1

    def _assign(self, m: dict, t: dict, by_id: dict[str, dict]) -> None:
        agent = self.store.create_agent(m["thread_id"], t["role"], mission_id=m["id"], task_id=t["id"])
        self.store.set_task(t["id"], status="running", assignee_agent_id=agent["id"])
        body, data, director = self.assignment(m, t, by_id)
        self.store.push(agent["id"], "task_assignment", body, sender=director, data=data)

    def assignment(self, m: dict, t: dict, by_id: dict[str, dict] | None = None) -> tuple[str, dict, str]:
        """What a specialist is handed for task `t`: (text, item data, the director's name). Built when the task is
        first staffed, and again when an heir takes the seat over, so both read exactly the same brief."""
        if by_id is None:
            by_id = {r["id"]: r for r in self.db.all("SELECT * FROM tasks WHERE mission_id=?", m["id"])}
        director = self.store.agent_row(m["director_agent_id"])["name"] if m["director_agent_id"] else "the director"
        parts = [f"# Mission: {m['title']}\n\n{m['brief']}"]
        data: dict = {"task_id": t["id"], "mission_id": m["id"]}
        if t["kind"] == "review":
            target = self.store.task_row(t["review_of"])
            author = self.store.agent_row(target["assignee_agent_id"])["name"] if target["assignee_agent_id"] else "unknown"
            data["reviewed_attempt"] = target["attempt"]
            parts.append(f"# Your task ({t['key']}): {t['title']}\n\nYou are reviewing the result of task {target['key']} "
                         f"\"{target['title']}\", produced by {author} (attempt {target['attempt']}).\n\n"
                         f"## The task that was assigned\n{target['description'] or '(no further description)'}\n\n"
                         f"## The result under review\n{target['result'] or '(empty result)'}\n\n"
                         "Inspect the referenced artifacts in the shared workspace yourself. Finish with `submit_review`.")
        else:
            parts.append(f"# Your task ({t['key']}): {t['title']}\n\n{t['description'] or '(no further description)'}")
            deps = [by_id[d] for d in json.loads(t["depends_on"]) if d in by_id]
            if deps:
                parts.append("# Results of the tasks yours depends on\n\n" + "\n\n".join(
                    f"## {d['key']}: {d['title']} ({d['role']})\n{excerpt(d['result'], 8000)}" for d in deps))
            if json.loads(t["reviewers"]):
                parts.append("Your result will be reviewed by: " + ", ".join(json.loads(t["reviewers"])) + ".")
        parts.append(f"The director is {director}. Suggested output folder in the shared workspace: `missions/{m['id']}/`. "
                     "Finish with `complete_task`." if t["kind"] != "review" else f"The director is {director}.")
        return "\n\n".join(parts), data, director

    # ================================================================== completion & review
    def _own_task(self, agent: dict, kind: str | None = None) -> dict:
        if not agent["task_id"]:
            raise OrchestrationError("you have no assigned task")
        t = self.store.task_row(agent["task_id"])
        if kind == "review" and t["kind"] != "review":
            raise OrchestrationError("your task is not a review; finish it with complete_task")
        if kind == "work" and t["kind"] == "review":
            raise OrchestrationError("your task is a review; finish it with submit_review")
        if t["status"] != "running":
            raise OrchestrationError(f"your task {t['key']} is {t['status']}, so it cannot be completed again right now")
        return t

    def complete_task(self, agent: dict, result: str, status: str = "done") -> dict:
        t = self._own_task(agent, "work")
        m = self.store.mission_row(t["mission_id"])
        if status == "failed":
            row = self.store.set_task(t["id"], status="failed", result=result)
            self._notify_director(m, f"Task {t['key']} \"{t['title']}\" ({t['role']}) FAILED.\n\nReported by {agent['name']}:\n{excerpt(result, 3000)}", row)
            self.app.lineage.ask_legacy(agent["id"], f"task {t['key']} was closed as failed")
        else:
            reviewers = json.loads(t["reviewers"])
            if reviewers:
                row = self.store.set_task(t["id"], status="review", result=result)
                for r in reviewers:
                    self.store.create_task(t["thread_id"], f"{prompts.role_label(r)} review of {t['key']}: {t['title']}",
                                           mission_id=t["mission_id"], kind="review", role=r, status="ready",
                                           review_of=t["id"], created_by="system",
                                           key=f"{t['key']}.r{t['attempt']}.{r}", data={"attempt": t["attempt"]})
            else:
                row = self.store.set_task(t["id"], status="done", result=result)
                self._notify_director(m, f"Task {t['key']} \"{t['title']}\" ({t['role']}) is done.\n\nResult from {agent['name']}:\n{excerpt(result, 3000)}", row)
                self.app.lineage.ask_legacy(agent["id"], f"task {t['key']} is done")
        self.schedule(t["mission_id"])
        return self.store.task_obj(row)

    def submit_review(self, agent: dict, verdict: str, findings: str) -> dict:
        rt = self._own_task(agent, "review")
        data = {**json.loads(rt["data"]), "verdict": verdict}
        row = self.store.set_task(rt["id"], status="done", result=f"**Verdict: {verdict}**\n\n{findings}", data=dumps(data))
        self.app.lineage.ask_legacy(agent["id"], f"your review {rt['key']} is recorded")
        self._resolve_reviews(rt["review_of"])
        return self.store.task_obj(row)

    def abandon_task(self, agent: dict, reason: str) -> None:
        """An agent cannot continue its task at all (e.g. the model refused). Never leave the queue hanging on it."""
        if not agent["task_id"]:
            return
        t = self.store.task_row(agent["task_id"])
        if t["status"] != "running":
            return
        if t["kind"] == "review":
            self.store.set_task(t["id"], status="failed", result=reason)
            self._resolve_reviews(t["review_of"])
        else:
            self.complete_task(agent, reason, "failed")

    def _resolve_reviews(self, target_id: str) -> None:
        """Once every reviewer of the current attempt has finished, settle the reviewed task."""
        target = self.store.task_row(target_id)
        m = self.store.mission_row(target["mission_id"])
        if target["status"] != "review":
            return
        reviews = [r for r in self.db.all("SELECT * FROM tasks WHERE review_of=?", target["id"])
                   if json.loads(r["data"]).get("attempt") == target["attempt"]]
        if any(r["status"] not in TERMINAL_TASK for r in reviews):
            return                                    # other reviewers are still working
        verdicts = [(r, json.loads(r["data"]).get("verdict", "approve")) for r in reviews if r["status"] == "done"]
        objections = [(r, v) for r, v in verdicts if v != "approve"]
        summary = "\n\n".join(f"### {prompts.role_label(r['role'])}\n{r['result']}" for r, _ in verdicts)
        missing = [r for r in reviews if r["status"] != "done"]
        gap = (f" Note: {len(missing)} of {len(reviews)} requested reviews could not be completed "
               f"({', '.join(r['role'] for r in missing)}).") if missing else ""
        if not objections:
            done = self.store.set_task(target["id"], status="done")
            outcome = "is done and passed review" if verdicts else "is done, but NO review could be completed"
            self._notify_director(m, f"Task {target['key']} \"{target['title']}\" ({target['role']}) {outcome} "
                                     f"(attempt {target['attempt']}).{gap}\n\nResult:\n{excerpt(target['result'], 3000)}", done)
            self._settled(target)
        elif target["attempt"] < self.store.limits()["max_review_rounds"]:
            self.store.set_task(target["id"], status="running", attempt=target["attempt"] + 1)
            feedback = "\n\n".join(f"### {prompts.role_label(r['role'])}\n{r['result']}" for r, _ in objections)
            self.store.push(target["assignee_agent_id"], "review_feedback",
                            f"Your result for task {target['key']} was reviewed and needs changes.\n\n{feedback}\n\n"
                            "Address each point, then call `complete_task` again with the updated result.",
                            sender="reviewers", data={"task_id": target["id"]})
        else:
            tdata = {**json.loads(target["data"]), "review_unresolved": True}
            done = self.store.set_task(target["id"], status="done", data=dumps(tdata))
            self._notify_director(m, f"Task {target['key']} \"{target['title']}\" used all {target['attempt']} review rounds and "
                                     f"reviewers still object. It is marked done with UNRESOLVED review findings; decide whether "
                                     f"to accept, re-plan, or caveat it in the report.{gap}\n\n{summary}\n\nLatest result:\n{excerpt(target['result'], 2500)}", done)
            self._settled(target)
        self.schedule(target["mission_id"])

    def _settled(self, task: dict) -> None:
        """A reviewed task has reached `done`: its author's work is finally settled, so ask it for its legacy."""
        if task["assignee_agent_id"]:
            self.app.lineage.ask_legacy(task["assignee_agent_id"], f"task {task['key']} is done and through review")

    def update_task(self, agent: dict, task_ref: str, **changes) -> dict:
        m = self._mission_of(agent)
        if agent["id"] != m["director_agent_id"]:
            raise OrchestrationError("only the director can modify tasks; ask the director with send_message")
        t = self.find_task(m["thread_id"], task_ref, m["id"])
        fields = {k: v for k, v in changes.items() if k in ("title", "description") and v}
        status = changes.get("status")
        if status == "cancelled":
            if t["status"] in TERMINAL_TASK:
                raise OrchestrationError(f"task {t['key']} is already {t['status']}")
            fields["status"] = "cancelled"
            if t["assignee_agent_id"]:
                self.app.runtime.interrupt(t["assignee_agent_id"])
        elif status == "reopen":
            if t["status"] not in ("done", "failed", "cancelled") or not t["assignee_agent_id"]:
                raise OrchestrationError("only a finished task that had an assignee can be reopened")
            fields.update(status="running", attempt=t["attempt"] + 1)
            self.store.push(t["assignee_agent_id"], "review_feedback",
                            f"The director reopened your task {t['key']}.\n\n{changes.get('note') or ''}\n\n"
                            "Continue the work, then call `complete_task` again.", sender=agent["name"], data={"task_id": t["id"]})
        elif status:
            raise OrchestrationError("status can only be set to 'cancelled' or 'reopen'")
        row = self.store.set_task(t["id"], **fields) if fields else t
        self.schedule(m["id"])
        return self.store.task_obj(row)

    def find_task(self, thread_id: str, ref: str, mission_id: str | None = None) -> dict:
        row = self.db.one("SELECT * FROM tasks WHERE thread_id=? AND id=?", thread_id, ref)
        if not row and mission_id:
            row = self.db.one("SELECT * FROM tasks WHERE mission_id=? AND key=?", mission_id, ref)
        if not row:
            row = self.db.one("SELECT * FROM tasks WHERE thread_id=? AND key=? ORDER BY created_at DESC", thread_id, ref)
        if not row:
            raise OrchestrationError(f"no task '{ref}' in this thread")
        return row

    def open_task_count(self, mission_id: str) -> int:
        return self.db.val("SELECT COUNT(*) FROM tasks WHERE mission_id=? AND status NOT IN ('done','failed','cancelled')", mission_id)

    def _notify_director(self, m: dict, body: str, task: dict | None = None) -> None:
        if not m["director_agent_id"] or m["status"] != "running":
            return
        rows = self.db.all("SELECT key, status FROM tasks WHERE mission_id=? AND kind='work' ORDER BY created_at, rowid", m["id"])
        board = ", ".join(f"{r['key']}={r['status']}" for r in rows)
        self.store.push(m["director_agent_id"], "task_update", f"{body}\n\nTask board: {board}", sender="task queue",
                        data={"task_id": task["id"] if task else None, "mission_id": m["id"]})

    # ================================================================== messaging (the thread bus)
    def send(self, sender: dict, to: str, body: str, mission_id: str | None = None) -> dict:
        """Route a message from one agent to others in the thread. Returns {delivered_to: [names]}."""
        thread = self.store.thread_row(sender["thread_id"])
        mid = mission_id or sender["mission_id"]
        if not mid:   # the lead: default to its most recent mission
            mid = self.db.val("SELECT id FROM missions WHERE thread_id=? ORDER BY (status IN ('queued','running')) DESC, "
                              "created_at DESC LIMIT 1", thread["id"])
        target = (to or "").strip()
        low = target.lower()
        wake = True
        if low == "lead":
            recipients, to_addr, to_name = [self.store.agent_row(thread["lead_agent_id"])], "lead", "Lead"
        elif low == "director":
            m = self.store.mission_row(mid) if mid else None
            if not m or not m["director_agent_id"]:
                raise OrchestrationError("there is no mission with a director to message yet")
            recipients, to_addr, to_name = [self.store.agent_row(m["director_agent_id"])], "director", "Director"
        elif low in ("all", "crew", "everyone"):
            if not mid:
                raise OrchestrationError("there is no mission crew to broadcast to")
            # A retired agent's seat is held by its heir, which is in this list in its own right.
            recipients = self.db.all(
                "SELECT a.* FROM agents a WHERE a.mission_id=? AND a.status != 'retired' AND (a.role='director' OR a.task_id IN "
                "(SELECT id FROM tasks WHERE status NOT IN ('done','failed','cancelled')))", mid)
            to_addr, to_name, wake = "all", "everyone", False
        else:
            role = low.removeprefix("role:")
            if role in prompts.ROLES and (low.startswith("role:") or not self._agent_by_ref(thread["id"], target)):
                recipients = self.db.all(
                    "SELECT a.* FROM agents a WHERE a.mission_id=? AND a.role=? AND a.status != 'retired' AND (a.role='director' OR a.task_id IN "
                    "(SELECT id FROM tasks WHERE status NOT IN ('done','failed','cancelled')))", mid, role)
                to_addr, to_name = f"role:{role}", f"all {prompts.role_label(role)}s"
                if not recipients:
                    raise OrchestrationError(f"no active agents with role '{role}' in this mission")
            else:
                agent = self._agent_by_ref(thread["id"], target)
                if not agent:
                    names = ", ".join(a["name"] for a in self.db.all(
                        "SELECT name FROM agents WHERE thread_id=? AND status != 'retired'", thread["id"]))
                    raise OrchestrationError(f"no agent '{to}'. Address 'lead', 'director', 'all', 'role:<role>', or one of: {names}")
                recipients, to_addr, to_name = [agent], agent["id"], agent["name"]
        recipients = [r for r in recipients if r["id"] != sender["id"]]
        if not recipients:
            raise OrchestrationError("that address resolves to nobody but yourself")
        self.store.add_bus(thread["id"], mid, sender["id"], sender["name"], to_addr, to_name, body)
        for r in recipients:
            self.store.push(r["id"], "message", body, sender=f"{sender['name']} ({sender['role']})",
                            data={"from_agent_id": sender["id"], "to": to_addr}, wake=wake)
        return {"delivered_to": [r["name"] for r in recipients], "wakes_recipients": wake}

    def _agent_by_ref(self, thread_id: str, ref: str) -> dict | None:
        """An agent of this thread by id or name. A retired agent resolves to whoever holds its seat now."""
        row = self.db.one("SELECT * FROM agents WHERE thread_id=? AND (id=? OR LOWER(name)=LOWER(?))", thread_id, ref, ref)
        if row and row["status"] == "retired":
            return self.store.living_heir(row["id"])
        return row

    def user_message_to_agent(self, agent_id: str, body: str, reply_to: str | None = None) -> None:
        """`reply_to` is the feed post the user was answering, if they replied to one there."""
        agent = self.store.agent_row(agent_id)
        if agent["status"] == "retired":
            heir = self.store.living_heir(agent_id)
            if not heir:
                raise OrchestrationError(f"{agent['name']} has retired and nobody holds its seat")
            agent, agent_id = heir, heir["id"]
        self.store.add_bus(agent["thread_id"], agent["mission_id"], None, "You", agent_id, agent["name"], body,
                           reply_to=reply_to)
        self.store.push(agent_id, "user_message" if agent["role"] == "lead" else "message", body, sender="user",
                        data={"direct": True})

    # ================================================================== holds
    # A hold records why an open mission is deliberately not being driven forward. It lives in the mission's
    # data, is shown in the UI, and never cancels anything.
    #   budget   paused at its spending budget; only the user lifts it (set_budget)
    #   waiting  the lead has a question open to the user on this mission's behalf (ask_user), or a crew member
    #            asked the lead something and has had no reply yet
    #   paused   the user stopped an agent that still owns open work
    #   error    an agent that owns open work stopped on an error it could not get past
    #   stalled  nobody is active and prompting changed nothing
    # Every hold except `budget` lifts by itself as soon as any agent on the mission is working again.
    @staticmethod
    def _hold_reason(m: dict) -> str | None:
        return (json.loads(m.get("data") or "{}").get("hold") or {}).get("reason")

    def _hold(self, m: dict, reason: str, detail: str = "") -> bool:
        """Put a mission on hold. Returns True when the reason is new (so whoever needs telling is told once)."""
        current = self.store.mission_data(m["id"]).get("hold") or {}
        if current.get("reason") == reason and current.get("detail") == detail:
            return False
        since = current.get("since") if current.get("reason") == reason else now()
        self.store.patch_mission_data(m["id"], hold={"reason": reason, "detail": detail, "since": since})
        return current.get("reason") != reason

    def _tell_lead(self, m: dict, body: str, wake: bool = True) -> None:
        lead = self.store.thread_row(m["thread_id"])["lead_agent_id"]
        self.store.push(lead, "mission_hold", body, sender="mission control", data={"mission_id": m["id"]}, wake=wake)

    def _board(self, mission_id: str) -> str:
        rows = self.db.all("SELECT key, title, status FROM tasks WHERE mission_id=? AND kind='work' ORDER BY created_at, rowid", mission_id)
        return "\n".join(f"- {r['key']} {r['title']}: {r['status']}" for r in rows) or "(no tasks planned yet)"

    # ================================================================== spending ceilings
    def daily_hold(self) -> bool:
        """True while today's spending is at or over the daily ceiling. Checked before every model call, so the
        answer is cached for a few seconds and dropped whenever usage is recorded."""
        if self._daily and time.monotonic() - self._daily[0] < 5:
            return self._daily[1]
        cap = float(self.store.limits().get("daily_budget_usd") or 0)
        over = bool(cap) and self.store.spent_today() >= cap
        self._daily = (time.monotonic(), over)
        return over

    def spending_hold(self, agent: dict) -> str | None:
        """Why this agent may not call the model right now: 'daily', 'budget', or None."""
        if self.daily_hold():
            return "daily"
        if agent["mission_id"] and self._hold_reason(self.store.mission_row(agent["mission_id"])) == "budget":
            return "budget"
        return None

    def announce_daily_hold(self, thread_id: str) -> None:
        """Say once per thread, per day, per ceiling that agents are paused, where the user will look for a reply."""
        cap = float(self.store.limits().get("daily_budget_usd") or 0)
        day = day_start()
        key = (thread_id, day, cap)
        if key in self._daily_announced:
            return
        self._daily_announced.add(key)
        meta = {"kind": "daily_limit", "cap": cap}
        if self.db.val("SELECT COUNT(*) FROM messages WHERE thread_id=? AND role='notice' AND created_at >= ? AND meta=?",
                       thread_id, day, dumps(meta)):
            return
        self.store.add_message(thread_id, "notice",
                               f"Daily spending limit reached: ${self.store.spent_today():.2f} of ${cap:.2f} today (estimated at "
                               "list prices). Agents are paused until midnight, or until you raise the limit in Settings.", meta=meta)

    def account(self, agent: dict) -> None:
        """Called after every model call: warn the director as the mission's budget runs down, pause it when spent."""
        self._daily = None
        if not agent["mission_id"]:
            return
        m = self.store.mission_row(agent["mission_id"])
        data = json.loads(m["data"] or "{}")
        budget = float(data.get("budget_usd") or 0)
        if m["status"] != "running" or not budget or self._hold_reason(m) == "budget":
            return
        spent = self.store.mission_spent(m["id"])
        if spent >= budget:
            self._hold(m, "budget", f"${spent:.2f} spent of a ${budget:.2f} budget")
            for a in self.db.all("SELECT id FROM agents WHERE mission_id=? AND status='queued'", m["id"]):
                self.store.set_agent(a["id"], status="waiting", activity="paused at the mission budget")
            self.store.add_message(m["thread_id"], "notice", f"Mission paused at its budget: {m['title']}",
                                   meta={"kind": "mission_hold", "mission_id": m["id"], "reason": "budget",
                                         "spent_usd": spent, "budget_usd": budget})
            self._tell_lead(m, f"Mission \"{m['title']}\" is paused: it has spent ${spent:.2f} of its ${budget:.2f} budget "
                               "(estimated at list prices). Nothing was cancelled and the work so far is in the workspace.\n\n"
                               f"{self._board(m['id'])}\n\n"
                               "Only the user can raise the budget, with the button on the pause notice in this thread or in "
                               "mission control; you cannot. Tell them it is paused, what is done and what is left, and "
                               "that they can raise the budget (a small amount is enough to let the crew wrap up and report) "
                               "or have you cancel it.")
        elif spent >= BUDGET_WARNING * budget and data.get("budget_warned") != budget:
            self.store.patch_mission_data(m["id"], emit=False, budget_warned=budget)
            self.store.push(m["director_agent_id"], "notice",
                            f"This mission has used ${spent:.2f} of its ${budget:.2f} budget. At ${budget:.2f} it is paused until "
                            "the user raises it. Finish what the brief most needs, cancel what it can do without, and deliver "
                            "the report while there is budget left to write it.", sender="mission control", wake=False)

    def set_budget(self, mission_id: str, budget_usd: float) -> dict:
        """The user's control (UI or API only; no agent tool reaches this). 0 removes the budget."""
        m = self.store.mission_row(mission_id)
        if m["status"] not in OPEN_MISSION:
            raise ValueError(f"mission is already {m['status']}")
        budget = round(max(0.0, float(budget_usd)), 2)
        spent = self.store.mission_spent(mission_id)
        resumed = self._hold_reason(m) == "budget" and (not budget or spent < budget)
        changes: dict = {"budget_usd": budget}
        if resumed:
            changes["hold"] = None
        self.store.patch_mission_data(mission_id, **changes)
        if resumed:
            limit = f"a budget of ${budget:.2f}" if budget else "no budget limit"
            self.store.add_message(m["thread_id"], "notice", f"Mission resumed with {limit}: {m['title']}",
                                   meta={"kind": "mission_resumed", "mission_id": mission_id, "budget_usd": budget})
            if m["director_agent_id"]:
                self.store.push(m["director_agent_id"], "notice",
                                f"The user raised this mission's budget: it now has {limit} (${spent:.2f} spent so far). "
                                "It was paused; pick up where the crew left off.", sender="mission control")
            self._tell_lead(m, f"The user raised the budget of mission \"{m['title']}\" ({limit}); it is running again.", wake=False)
            self.schedule(mission_id)
            self.app.runtime.poke()
        return self.store.mission_obj(mission_id)

    # ================================================================== watchdog
    def _owns_open_work(self, a: dict) -> bool:
        if a["role"] == "director":
            return True
        return bool(a["task_id"]) and self.db.val("SELECT status FROM tasks WHERE id=?", a["task_id"]) == "running"

    def _crew_question(self, m: dict, agents: list[dict]) -> dict | None:
        """The crew's latest message to the lead, answered or not."""
        ids = [a["id"] for a in agents]
        marks = ",".join("?" * len(ids))
        return self.db.one(f"SELECT *, rowid AS rid FROM bus WHERE thread_id=? AND to_addr='lead' AND from_agent_id IN ({marks}) "
                           "ORDER BY rowid DESC LIMIT 1", m["thread_id"], *ids)

    def _open_question(self, m: dict, agents: list[dict]) -> dict | None:
        """The crew's latest message to the lead, if neither the lead nor the user has said anything to the crew since."""
        ids = [a["id"] for a in agents]
        marks = ",".join("?" * len(ids))
        q = self._crew_question(m, agents)
        if not q:
            return None
        lead = self.store.thread_row(m["thread_id"])["lead_agent_id"]
        answered = self.db.val(f"SELECT COUNT(*) FROM bus WHERE thread_id=? AND rowid > ? AND (from_agent_id=? OR from_agent_id IS NULL) "
                               f"AND (mission_id=? OR to_addr IN ({marks}))", m["thread_id"], q["rid"], lead, m["id"], *ids)
        return None if answered else q

    def missions_waiting_on_lead(self, thread_id: str) -> list[str]:
        """Running missions in this thread whose crew has put a question to the lead and had no reply. A question the
        lead then asks the user is tied to these, so they keep waiting whatever the lead tells the crew meanwhile."""
        out = []
        # The lead often acknowledges the crew ("I'll ask") in the same breath as asking the user, and that reply
        # must not untie the question. So a crew message also counts while nothing has been said in the conversation
        # since it arrived: the question now being asked is then the lead's first word to the user about it.
        spoken = self.db.val("SELECT MAX(created_at) FROM messages WHERE thread_id=? AND role IN ('agent','user')", thread_id) or ""
        for m in self.db.all("SELECT * FROM missions WHERE thread_id=? AND status='running' ORDER BY created_at", thread_id):
            agents = self.db.all("SELECT * FROM agents WHERE mission_id=?", m["id"])
            q = self._crew_question(m, agents) if agents else None
            if q and (q["created_at"] > spoken or self._open_question(m, agents)):
                out.append(m["id"])
        return out

    def _user_question(self, m: dict) -> dict | None:
        """A question the lead has open to the user on this mission's behalf."""
        for q in self.store.open_questions(m["thread_id"]):
            if m["id"] in (q["meta"].get("mission_ids") or []):
                return q
        return None

    def _question_reminders(self) -> None:
        """If the user asked for it in Settings: once a question has sat unanswered for that long, have the lead
        remind them, once. The question itself stays open in the thread with its options."""
        minutes = int(self.store.limits().get("question_reminder_minutes") or 0)
        if not minutes:
            return
        for q in self.store.open_questions():
            age = time.time() - parse_ts(q["created_at"]).timestamp()
            if q["meta"].get("reminded_at") or age < minutes * 60:
                continue
            thread = self.db.one("SELECT lead_agent_id, archived FROM threads WHERE id=?", q["thread_id"])
            if not thread or thread["archived"]:
                continue
            if self.store.agent_row(thread["lead_agent_id"])["status"] in ("running", "queued"):
                continue          # it is mid-turn, possibly on this very thing; look again on the next round
            self.store.set_message_meta(q["id"], {**q["meta"], "reminded_at": now()})
            self.store.push(thread["lead_agent_id"], "question_reminder",
                            f"The user has not answered the question you put to them {int(age // 60)} minutes ago, and has "
                            "asked in Settings to be reminded once when that happens:\n\n"
                            f"{excerpt(q['content'], 1500)}\n\n"
                            "Remind them now in a sentence or two: what you need from them and what is waiting on it. The "
                            "question and its options are still open in the thread, so do not call `ask_user` again.",
                            sender="mission control", data={"question_id": q["id"]})

    def _progress_marker(self, mission_id: str) -> str:
        """Changes whenever the mission's tasks or conversation change. A prompt that produces no change leaves it alone,
        which is what lets the prompt counter reset on real progress without resetting on the prompts themselves."""
        row = self.db.one("SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), '') AS u FROM tasks WHERE mission_id=?", mission_id)
        return f"{row['n']}:{row['u']}:{self.db.val('SELECT COUNT(*) FROM bus WHERE mission_id=?', mission_id)}"

    def watchdog(self) -> None:
        """Missions must not silently stall, and must not be pushed or closed while they are legitimately waiting.

        A mission that has gone quiet is sorted into one of: paused on a spending limit or by the user (left alone),
        stopped on an error (the lead is told once), waiting on an answer from the lead or the user (left alone, with
        one reminder to the lead), or stuck (its assignees, then its director, are prompted; if that changes nothing
        it is parked and the lead is told). Nothing here cancels work: a held mission carries on the moment any of
        its agents is woken."""
        if self.daily_hold():
            return
        self._question_reminders()
        for m in self.db.all("SELECT * FROM missions WHERE status='running'"):
            data = json.loads(m["data"] or "{}")
            hold = data.get("hold") or {}
            if hold.get("reason") == "budget":
                continue
            agents = self.db.all("SELECT * FROM agents WHERE mission_id=?", m["id"])
            if not agents:
                continue
            if any(a["status"] in ("running", "queued") for a in agents):
                if hold:
                    self.store.patch_mission_data(m["id"], hold=None)
                continue
            # Only items that will wake someone count as pending work. A broadcast (wake=0) is read whenever its
            # recipient next runs, so it must not make a quiet mission look busy.
            if self.db.val("SELECT COUNT(*) FROM inbox WHERE delivered_at IS NULL AND wake=1 AND agent_id IN "
                           "(SELECT id FROM agents WHERE mission_id=?)", m["id"]):
                continue
            newest = max(parse_ts(a["last_active_at"]).timestamp() for a in agents)
            if time.time() - newest < STALL_SECONDS:
                continue
            # A retired agent owns nothing: its heir holds the seat and is in this list in its own right.
            owners = [a for a in agents if a["status"] != "retired" and self._owns_open_work(a)]

            errored = [a for a in owners if a["status"] == "error"]
            if errored:
                a = errored[0]
                new = self._hold(m, "error", f"{a['name']}: {excerpt(a['error'] or 'stopped on an error', 300)}")
                # A credential problem stops the lead too, and the thread already carries a notice about it.
                if new and any(self.store.agent_state(x["id"]).get("error_kind") != "auth" for x in errored):
                    self._tell_lead(m, f"Mission \"{m['title']}\" is stopped: {a['name']} hit an error it could not get past "
                                       f"({excerpt(a['error'] or 'unknown error', 400)}). Nothing was cancelled. If the cause is "
                                       f"fixed, message {a['name']} to try again; otherwise cancel the mission. Tell the user.")
                continue

            stopped = [a for a in owners if self.store.agent_state(a["id"]).get("stopped_by_user")]
            if stopped:
                self._hold(m, "paused", "you stopped " + ", ".join(a["name"] for a in stopped))
                continue          # the user's stop stands until they, or a colleague with a reason, message the agent

            asked = self._user_question(m)
            if asked:
                # Explicit: the mission waits for exactly as long as the question is open, whatever is said meanwhile.
                self._hold(m, "waiting", f"The lead asked you: {' '.join(asked['content'].split())[:200]}")
                continue
            question = self._open_question(m, agents)
            if question:
                self._hold(m, "waiting", f"{question['from_name']} asked: {' '.join(question['body'].split())[:200]}")
                age = time.time() - parse_ts(question["created_at"]).timestamp()
                if age > WAIT_REMINDER_SECONDS and data.get("wait_reminded") != question["id"]:
                    self.store.patch_mission_data(m["id"], emit=False, wait_reminded=question["id"])
                    self._tell_lead(m, f"The crew on mission \"{m['title']}\" is still waiting for an answer to a question "
                                       f"{question['from_name']} sent you {int(age // 60)} minutes ago:\n\n{excerpt(question['body'], 2000)}\n\n"
                                       f"Answer {question['from_name']} with `send_message` if you can. If only the user can "
                                       "answer, put it to them with `ask_user`, which also keeps the mission waiting until they do.")
                continue

            if hold and hold.get("reason") != "stalled":
                self.store.patch_mission_data(m["id"], hold=None)      # whatever it was held for no longer applies

            marker = self._progress_marker(m["id"])
            stall = data.get("stall") or {}
            if stall.get("marker") != marker:
                stall = {"marker": marker, "nudges": 0}
            nudged = False
            for t in self.db.all("SELECT * FROM tasks WHERE mission_id=? AND status='running' AND assignee_agent_id IS NOT NULL", m["id"]):
                tdata = json.loads(t["data"])
                if tdata.get("nudges", 0) < MAX_NUDGES:
                    tdata["nudges"] = tdata.get("nudges", 0) + 1
                    self.db.update("tasks", t["id"], data=dumps(tdata))
                    self.store.push(t["assignee_agent_id"], "nudge",
                                    f"Your task {t['key']} \"{t['title']}\" is still open and nothing is in progress. If you are "
                                    "waiting on someone, message them now. Otherwise finish the work and call `complete_task` "
                                    "(use status 'failed' with an explanation if you cannot).")
                    nudged = True
            if nudged:
                continue
            if stall["nudges"] < MAX_NUDGES:
                stall["nudges"] += 1
                self.store.patch_mission_data(m["id"], emit=False, stall=stall)
                self.store.push(m["director_agent_id"], "nudge",
                                f"No agent on this mission is active and nothing is queued.\n\n{self._board(m['id'])}\n\n"
                                "Decide the next step: plan or re-plan tasks, or call `complete_mission` if the goal is met. If "
                                "you cannot go on without a decision from the user, send the question to `lead` and end your "
                                "turn; the mission then waits until the lead comes back to you.")
            elif self._hold(m, "stalled", "no agent is active and prompts changed nothing"):
                self._tell_lead(m, f"Mission \"{m['title']}\" has gone quiet: no agent is active and its director did not act "
                                   f"on {MAX_NUDGES} prompts. Nothing was cancelled.\n\n{self._board(m['id'])}\n\n"
                                   "Message the director to get it moving again, or cancel the mission. Tell the user if "
                                   "they are waiting on this work.")
