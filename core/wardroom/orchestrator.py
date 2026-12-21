"""Missions, the thread task queue, review loops, and inter-agent messaging.

Nothing in here calls a model. It is the deterministic machinery around the agents:

  work order -> mission (queued) -> director agent picks it up -> tasks on the thread task queue
  -> a specialist agent per ready task -> optional review tasks -> revise loop -> director notified
  -> director hands in the report -> an independent inspector accepts it -> report lands in the lead's work queue.

  solo order -> mission (queued) -> one task, one specialist, no director -> its result is the report.

`Orchestrator` is assembled from mixins, one per concern, so that each file stays readable:

  orchestrator.py   missions, planning, staffing (fresh agents and agents that carry on), hand-offs, the bus
  reviews.py        review rounds: who reviews what, revise, reject, the bound on rounds
  acceptance.py     complete_mission and the independent check of a mission's report
  workstreams.py    parts of a mission with a director of their own
  solo.py           orders carried out by a single specialist
  watchdog.py       holds, spending ceilings, missions that have gone quiet

One rule runs through all of it: an agent holds at most one open task (running, or out for review) at a time, and
`agents.task_id` names it. Work that follows is queued until that task is settled, so nothing that reads `task_id`
can mistake one task's state for another's.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from typing import TYPE_CHECKING

from . import models, prompts
from .acceptance import AcceptanceMixin
from .crews import CrewsMixin
from .db import NotFound, dumps, new_id, now
from .goals import GoalsMixin
from .orch_common import (BUDGET_WARNING, JUDGING_KINDS, MAX_INSPECTIONS, MAX_NUDGES, OPEN_TASK,  # noqa: F401
                          STALL_SECONDS, WAIT_REMINDER_SECONDS, OrchestrationError, excerpt, quoted, task_data)
from .reviews import ReviewsMixin
from .solo import SoloMixin
from .store import OPEN_MISSION, SETTLED_FOR_AUTHOR, TERMINAL_TASK
from .watchdog import WatchdogMixin
from .workstreams import WorkstreamsMixin

if TYPE_CHECKING:
    from .app import App

BOARD_FULL = 40                # tasks listed one by one in every notice to a director; beyond that, a summary
RESERVED_KEY = re.compile(r"^(accept\.\d+|solo)$")      # task keys the system uses itself


class Orchestrator(ReviewsMixin, AcceptanceMixin, SoloMixin, WorkstreamsMixin, WatchdogMixin, CrewsMixin, GoalsMixin):
    def __init__(self, app: "App"):
        self.app = app
        self.db = app.db
        self.store = app.store
        self._daily_announced: set[tuple] = set()
        self._keys_announced: set[tuple] = set()

    # ================================================================== missions
    def submit(self, thread_id: str, title: str, brief: str, created_by: str, mode: str = "crew",
               role: str | None = None, reviewers: list | None = None, done_when: str | None = None,
               checks: list | None = None, profile: str = "standard") -> dict:
        """File a work order. mode 'crew': a director plans and staffs it. mode 'solo': one specialist of `role`
        does all of it, with no director, optionally reviewed by `reviewers`."""
        mode = (mode or "crew").strip().lower()
        if mode not in ("crew", "solo"):
            raise OrchestrationError("mode must be 'crew' or 'solo'")
        if profile not in ("standard", "long"):
            raise OrchestrationError("profile must be 'standard' or 'long'")
        limits = self.store.limits(self.store.owner_of(thread_id))
        budget = float(limits["mission_budget_usd"] or 0)
        if profile == "long" and float(limits.get("long_mission_budget_usd") or 0):
            budget = float(limits["long_mission_budget_usd"])       # set by the user; agents only say what kind of work it is
        data: dict = {"budget_usd": budget, "mode": mode, "profile": profile, "checks": self.clean_checks(checks)}
        if (done_when or "").strip():
            data["done_when"] = done_when.strip()
        if mode == "solo":
            data.update(self._solo_spec(role, reviewers))
        elif role or reviewers:
            raise OrchestrationError("`role` and `reviewers` belong to a solo order (mode 'solo'). In a crew mission the "
                                     "director decides who does the work and what is reviewed: leave them out")
        row = {"id": new_id("mi"), "thread_id": thread_id, "title": title.strip()[:200] or "Untitled mission",
               "brief": brief, "status": "queued", "created_by": created_by, "created_at": now(), "data": dumps(data)}
        self.db.insert("missions", row)
        obj = self.store.mission_obj(row["id"])
        self.app.events.emit("mission.created", {"mission": obj}, thread_id)
        self.app.events.emit("thread.updated", {"thread": self.store.thread_obj(thread_id)}, thread_id)
        return obj

    @staticmethod
    def clean_checks(checks: list | None) -> list[str]:
        if checks is None:
            return []
        if not isinstance(checks, list) or not all(isinstance(c, str) and c.strip() for c in checks):
            raise OrchestrationError("checks must be a list of shell commands")
        if len(checks) > 10 or any(len(c) > 2000 for c in checks):
            raise OrchestrationError("at most 10 checks of at most 2000 characters each; put longer ones in a script")
        return [c.strip() for c in checks]

    def tick(self) -> None:
        """Dispatcher: move queued work orders to a director (or, for a solo order, to its specialist) as capacity allows.
        A free place goes to the user with the fewest missions running, and to their oldest order."""
        queued = self.db.all("SELECT * FROM missions WHERE status='queued' ORDER BY created_at")
        if not queued:
            return
        limit = self.store.shared_limits()["max_concurrent_missions"]
        running = Counter(self.store.owner_of(m["thread_id"]) for m in
                          self.db.all("SELECT thread_id FROM missions WHERE status='running' AND parent_mission_id IS NULL"))
        while queued and running.total() < limit:
            m = min(queued, key=lambda q: running[self.store.owner_of(q["thread_id"])])       # the first, so the oldest, of equals
            queued.remove(m)
            self._start(m)
            running[self.store.owner_of(m["thread_id"])] += 1

    def _start(self, m: dict) -> None:
        if self.is_solo(m):
            self._start_solo(m)
            return
        with self.db.tx():             # all of it or none: a mission without its kick-off would wait for nothing
            director = self.store.create_agent(m["thread_id"], "director", mission_id=m["id"])
            self.store.set_mission(m["id"], status="running", director_agent_id=director["id"], started_at=now())
            self.store.add_message(m["thread_id"], "notice", f"Mission started: {m['title']}",
                                   meta={"kind": "mission_started", "mission_id": m["id"]})
            self.store.push(director["id"], "mission_kickoff", self.work_order(m), sender="lead", data={"mission_id": m["id"]})

    def work_order(self, m: dict) -> str:
        """What a director is handed for mission `m`: at kick-off, and again when an heir takes the seat over."""
        limits = self.store.limits(self.store.owner_of(m["thread_id"]))
        data = json.loads(m["data"] or "{}")
        body = f"# Work order: {m['title']}\n\n{m['brief']}\n\n"
        if data.get("done_when"):
            body += f"## Done when\n{data['done_when']}\n\n"
        body += (f"## Roles you can staff\n{prompts.roster_text()}\n\n"
                 f"## Limits\nUp to {limits['max_agents_per_mission']} agents working at once on this mission; "
                 f"up to {limits['max_review_rounds']} review rounds per task. "
                 f"Suggested output folder in the shared workspace: `missions/{m['id']}/`.")
        budget = float(data.get("budget_usd") or 0)
        if budget:
            body += (f"\n\n## Budget\nThe user allows about ${budget:.2f} of model usage for this mission (estimated at list "
                     f"prices, across every agent on it). Size the crew to fit. You will be told at {int(BUDGET_WARNING * 100)}%; "
                     "at 100% the mission pauses until the user raises the budget, so deliver before it runs out.")
        if data.get("checks"):
            body += ("\n\n## Checks\nWhen you call `complete_mission`, the system runs these commands on the workspace, each in a fresh copy:\n"
                     + "\n".join(f"- `{c}`" for c in data["checks"]))
        if data.get("profile") == "long":
            body += ("\n\n## A long mission\nThis is expected to take days. Divide it into workstreams (`open_workstream`), each a milestone with its "
                     "own `done_when` and checks, and keep your own board small. Put what others build to on the register "
                     "(`decision_record`). Order the work so that the riskiest assumption is tested first, and so that stopping after any "
                     "milestone leaves something usable.")
        if self._acceptance_on(m):
            body += ("\n\n## Acceptance\nWhen you call `complete_mission`, an independent inspector checks the result against "
                     "this work order" + (" and its \"Done when\"" if data.get("done_when") else "") + " before the report is "
                     f"delivered: at most {self.max_inspections(m)} checks, after which the report goes out with whatever was left "
                     "unresolved attached to it.")
        return body

    def fail_mission(self, mission_id: str, reason: str) -> None:
        m = self.store.mission_row(mission_id)
        if m["status"] not in OPEN_MISSION:
            return
        self._close_tasks(mission_id)
        self.store.set_mission(mission_id, status="failed", finished_at=now(), report=reason)
        self._report_to_lead(m, f"Mission \"{m['title']}\" failed: {reason}", "failed")
        if m["director_agent_id"]:
            self.app.lineage.ask_legacy(m["director_agent_id"], f"the mission \"{m['title']}\" failed", subject=f"mission:{m['id']}")
        self._ask_inspectors(m, "failed")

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
        if by != "parent":
            self._workstream_ended(m, "cancelled", "It was called off.")
        self._request_ended(m, "cancelled", "The thread that had taken it on called it off.")
        self.store.add_message(m["thread_id"], "notice", f"Mission cancelled: {m['title']}",
                               meta={"kind": "mission_finished", "mission_id": mission_id, "status": "cancelled"})
        if by == "user":
            lead = self.store.thread_row(m["thread_id"])["lead_agent_id"]
            self.store.push(lead, "notice", f"The user cancelled mission \"{m['title']}\" from the UI.", wake=False)
        return obj

    def _close_tasks(self, mission_id: str) -> None:
        self._withdraw_of(mission_id)
        for t in self.db.all(f"SELECT id FROM tasks WHERE mission_id=? AND {OPEN_TASK}", mission_id):
            self._cancel_child(self.store.set_task(t["id"], status="cancelled"))

    def _report_to_lead(self, m: dict, body: str, status: str, sender: str = "director") -> None:
        self.store.add_message(m["thread_id"], "notice", f"Mission {status}: {m['title']}",
                               meta={"kind": "mission_finished", "mission_id": m["id"], "status": status})
        self._request_ended(m, status, body)
        if self._workstream_ended(m, status, body):
            return                    # it reports to the director of the mission it is part of
        lead = self.store.thread_row(m["thread_id"])["lead_agent_id"]
        self.store.push(lead, "mission_report", body, sender=sender, data={"mission_id": m["id"], "status": status})

    def _mission_of(self, agent: dict) -> dict:
        if not agent["mission_id"]:
            raise OrchestrationError("this agent is not part of a mission")
        return self.store.mission_row(agent["mission_id"])

    def _steward(self, m: dict) -> str | None:
        """Who drives a mission and is told about its budget: its director, or for a solo order the specialist
        doing it (whoever holds that seat now)."""
        if m["director_agent_id"]:
            return m["director_agent_id"]
        return self.db.val("SELECT assignee_agent_id FROM tasks WHERE mission_id=? AND kind='work' AND assignee_agent_id "
                           "IS NOT NULL ORDER BY created_at, rowid LIMIT 1", m["id"])

    def _work_settled(self, m: dict, task: dict, body: str) -> None:
        """A work task has reached done or failed. In a crew its director is told and decides what follows; in a
        solo order the task is the whole mission, so the mission ends with it. Either way its reviewers' work is
        over too, and this is the one place every settlement passes through, so they are asked for their legacy here."""
        self._ask_reviewers(task)
        if self.is_solo(m):
            self._solo_settled(m, task)
        else:
            self._notify_director(m, body, task)

    # ================================================================== planning
    def plan_tasks(self, agent: dict, specs: list[dict]) -> list[dict]:
        m = self._mission_of(agent)
        if m["status"] != "running":
            raise OrchestrationError(f"mission is {m['status']}; no new tasks can be added")
        self._refuse_while_inspected(m)
        existing = {t["key"]: t["id"] for t in self.db.all("SELECT key, id FROM tasks WHERE mission_id=?", m["id"])}
        existing_ids = set(existing.values())
        seen: set[str] = set()
        targets: list[str | None] = []
        for s in specs:
            key = (s.get("key") or "").strip()
            if key:
                if key in existing or key in seen:
                    raise OrchestrationError(f"task key '{key}' is already used in this mission")
                if RESERVED_KEY.match(key):
                    raise OrchestrationError(f"task key '{key}' is reserved for the system; choose another")
                seen.add(key)
            role = s.get("role", "")
            problem = prompts.why_not_staffable(role)
            if problem:
                raise OrchestrationError(f"task '{key or s.get('title')}': {problem}")
            for r in s.get("reviewers") or []:
                self._check_reviewer(r)
            for d in s.get("depends_on") or []:
                if d not in existing and d not in existing_ids and d not in {x.get("key") for x in specs}:
                    raise OrchestrationError(f"task '{key or s.get('title')}' depends on unknown task '{d}'")
            targets.append(self._continuing_target(m, s, key or s.get("title") or ""))
        self._check_acyclic(specs)
        extras = [self._task_extras(s) for s in specs]
        replaced = [self._replaced_task(m, s, specs) for s in specs]
        created: list[dict] = []
        key_to_id = dict(existing)
        with self.db.tx():
            # Two passes so tasks may depend on tasks defined later in the same call.
            for s, target, extra in zip(specs, targets, extras):
                row = self.store.create_task(m["thread_id"], s["title"], mission_id=m["id"], kind="work",
                                             description=s.get("description", ""), role=s["role"], status="blocked",
                                             reviewers=list(dict.fromkeys(s.get("reviewers") or [])),
                                             created_by=agent["id"], key=(s.get("key") or "").strip() or None,
                                             data={**({"assign_to": target} if target else {}),
                                                   **({} if s.get("shared") else {"isolate": True}), **extra})
                key_to_id[row["key"]] = row["id"]
                created.append(row)
            for s, row in zip(specs, created):
                deps = [key_to_id.get(d, d) for d in (s.get("depends_on") or [])]
                if deps:
                    # through the store, so the live views learn what each task is waiting for
                    self.store.set_task(row["id"], depends_on=dumps(deps))
            for row, old in zip(created, replaced):
                if old:
                    self._repoint(m["id"], old["id"], row["id"])
            self._refuse_cycles(m["id"])
        for old in replaced:
            if old and old["status"] not in TERMINAL_TASK:
                self._cancel_task(m, old)
        self.schedule(m["id"])
        return [self.store.task_obj(self.store.task_row(r["id"])) for r in created]

    @staticmethod
    def _check_reviewer(role: str) -> None:
        if role in prompts.REVIEW_ROLE_IDS:
            return
        known = prompts.ROLES.get(role)
        why = prompts.why_not_staffable(role) if known and not known.staffable else f"'{role}' is not a review role"
        raise OrchestrationError(f"{why}. Review roles: {', '.join(prompts.REVIEW_ROLE_IDS)}")

    def _continuing_target(self, m: dict, spec: dict, label: str) -> str | None:
        """`assign_to` of one planned task, checked: the id of the living agent the task is meant for, or None."""
        name = (spec.get("assign_to") or "").strip() if isinstance(spec.get("assign_to") or "", str) else None
        if name is None:
            raise OrchestrationError(f"task '{label}': assign_to must be the name of an agent")
        if not name:
            return None
        role = spec["role"]
        if prompts.is_review_role(role):
            raise OrchestrationError(f"task '{label}': a {prompts.role_label(role)} is always a fresh agent, so that its "
                                     "judgement is independent. Leave assign_to out")
        row = self.db.one("SELECT * FROM agents WHERE thread_id=? AND (id=? OR LOWER(name)=LOWER(?))", m["thread_id"], name, name)
        same = ", ".join(a["name"] for a in self.db.all(
            "SELECT name FROM agents WHERE mission_id=? AND role=? AND status != 'retired' ORDER BY created_at, rowid", m["id"], role))
        hint = f" Agents of role '{role}' on this mission: {same}." if same else f" No agent of role '{role}' has worked on this mission yet."
        if not row:
            raise OrchestrationError(f"task '{label}': assign_to names '{name}', and there is no agent of that name in this "
                                     f"thread.{hint} Leave assign_to out for a fresh agent")
        if row["mission_id"] != m["id"]:
            raise OrchestrationError(f"task '{label}': {row['name']} is not on this mission, and work is only carried on by an "
                                     f"agent of the same mission.{hint}")
        if row["role"] != role:
            raise OrchestrationError(f"task '{label}': {row['name']} has the role '{row['role']}' and this task is for role "
                                     f"'{role}'. assign_to must name an agent of the task's own role.{hint}")
        living = self.store.living_heir(row["id"])
        if not living:
            raise OrchestrationError(f"task '{label}': {row['name']} has retired and nobody holds its seat.{hint}")
        return living["id"]

    def _task_extras(self, spec: dict) -> dict:
        """`model`, `effort` and `checks` of one planned task, checked."""
        out: dict = {}
        if spec.get("model"):
            out["model"] = models.resolve(str(spec["model"]))
            if not out["model"]:
                raise OrchestrationError(f"unknown model '{spec['model']}'. Available: {', '.join(models.CATALOG)}")
        if spec.get("effort"):
            if spec["effort"] not in models.EFFORTS:
                raise OrchestrationError(f"effort must be one of {', '.join(models.EFFORTS)}")
            out["effort"] = spec["effort"]
        if spec.get("checks"):
            out["checks"] = self.clean_checks(spec["checks"])
        return out

    def _replaced_task(self, m: dict, spec: dict, specs: list[dict]) -> dict | None:
        """`replaces` of one planned task, checked: the task of this mission whose place it takes."""
        ref = spec.get("replaces")
        if not ref:
            return None
        old = self.db.one("SELECT * FROM tasks WHERE mission_id=? AND kind='work' AND (key=? OR id=?)", m["id"], ref, ref)
        if not old:
            raise OrchestrationError(f"`replaces` names '{ref}', and there is no work task of that key in this mission")
        if old["status"] == "done":
            raise OrchestrationError(f"task {old['key']} is done, so there is nothing to replace; plan follow-up work instead")
        if sum(1 for x in specs if x.get("replaces") == ref) > 1:
            raise OrchestrationError(f"two tasks in this plan replace '{ref}'; only one can take its place")
        return old

    def _repoint(self, mission_id: str, old_id: str, new_id_: str) -> None:
        """Whatever was waiting for the old task now waits for the new one."""
        for t in self.db.all("SELECT * FROM tasks WHERE mission_id=? AND status IN ('blocked','ready') AND id != ?", mission_id, new_id_):
            deps = json.loads(t["depends_on"])
            if old_id in deps:
                self._set_deps(t, [new_id_ if d == old_id else d for d in deps])

    def _set_deps(self, t: dict, deps: list[str]) -> None:
        data = task_data(t)
        data.pop("dep_failed_notified", None)
        self.store.set_task(t["id"], depends_on=dumps(list(dict.fromkeys(deps))), status="blocked", data=dumps(data))

    def _refuse_cycles(self, mission_id: str) -> None:
        """Over the whole board, not just one call's specs. Raising undoes the caller's transaction."""
        rows = {t["id"]: t for t in self.db.all("SELECT id, key, depends_on FROM tasks WHERE mission_id=?", mission_id)}
        state: dict[str, int] = {}
        for root in rows:
            stack = [(root, iter(json.loads(rows[root]["depends_on"])))] if root not in state else []
            if stack:
                state[root] = 1
            while stack:
                node, it = stack[-1]
                nxt = next((d for d in it if d in rows and state.get(d) != 2), None)
                if nxt is None:
                    state[node] = 2
                    stack.pop()
                elif state.get(nxt) == 1:
                    raise OrchestrationError(f"dependency cycle involving task '{rows[nxt]['key']}'")
                else:
                    state[nxt] = 1
                    stack.append((nxt, iter(json.loads(rows[nxt]["depends_on"]))))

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
        cap = self.store.limits(self.store.owner_of(m["thread_id"]))["max_agents_per_mission"]
        active = sum(1 for t in tasks if t["status"] == "running")
        for t in tasks:
            if t["status"] == "ready" and not t["assignee_agent_id"]:
                if active >= cap:
                    break
                if self._staff(m, t, by_id):
                    active += 1

    def _staff(self, m: dict, t: dict, by_id: dict[str, dict]) -> bool:
        """Put an agent on a ready task: a fresh one, or the agent the task is meant for. Returns False when that
        agent still holds another open task: the task then stays ready and unassigned, takes no place under the
        agent cap, and is staffed by a later call (every settlement of a task ends in one, and so does the watchdog)."""
        data = task_data(t)
        if data.get("workstream"):
            self._start_workstream(m, t, by_id)
            return True
        target = data.get("assign_to")
        if target:
            agent = self._carrying_on(m, target)
            if agent is None:
                # The agent it was meant for cannot take it (it is gone, or stopped on an error). A fresh one does,
                # and is told that it is standing in.
                data.pop("assign_to")
                data["instead_of"] = self.db.val("SELECT name FROM agents WHERE id=?", target) or "an agent that no longer exists"
                t.update(self.store.set_task(t["id"], data=dumps(data)))
            elif self.store.open_task_of(agent["id"]):
                return False
            else:
                self._assign_existing(m, t, agent, by_id)
                return True
        self._assign(m, t, by_id)
        return True

    def _carrying_on(self, m: dict, agent_id: str) -> dict | None:
        """The agent that now holds the seat `agent_id` named, if it can be given more work on this mission."""
        agent = self.store.living_heir(agent_id)
        if not agent or agent["status"] == "error" or agent["mission_id"] != m["id"]:
            return None
        return agent

    def _assign(self, m: dict, t: dict, by_id: dict[str, dict]) -> None:
        """A fresh agent for task `t`. Everything it needs is built first and written together, so there is never
        a running task whose agent was not told about it."""
        body, data, sender = self.assignment(m, t, by_id)
        with self.db.tx():
            chosen = task_data(t)
            agent = self.store.create_agent(m["thread_id"], t["role"], mission_id=m["id"], task_id=t["id"],
                                            model=chosen.get("model"), effort=chosen.get("effort"))
            t.update(self.store.set_task(t["id"], status="running", assignee_agent_id=agent["id"]))
            self.store.push(agent["id"], "task_assignment", body, sender=sender, data=data)

    def _assign_existing(self, m: dict, t: dict, agent: dict, by_id: dict[str, dict]) -> None:
        """Give task `t` to an agent that already exists and holds no other open task: follow-up work to the agent
        that did the original, a second review round to the reviewer who objected in the first."""
        if t["kind"] == "review":
            kind, body = "review_request", self._review_request(m, t, agent)
        else:
            kind, body = "task_assignment", self._follow_up(m, t, agent, by_id)
        data = {"task_id": t["id"], "mission_id": m["id"], "continues": True}
        with self.db.tx():
            t.update(self.store.set_task(t["id"], status="running", assignee_agent_id=agent["id"]))
            self.store.set_agent(agent["id"], task_id=t["id"])
            self.store.push(agent["id"], kind, body, sender=self._director_name(m), data=data)

    def _director_name(self, m: dict) -> str:
        if self.is_solo(m):
            return "lead"
        return self.store.agent_row(m["director_agent_id"])["name"] if m["director_agent_id"] else "the director"

    def _whom_to_ask(self, m: dict) -> str:
        if self.is_solo(m):
            return "This is a solo order: there is no director. Questions go to `lead`."
        return f"The director is {self._director_name(m)}."

    def _deps_section(self, t: dict, by_id: dict[str, dict]) -> str | None:
        deps = [by_id[d] for d in json.loads(t["depends_on"]) if d in by_id]
        if not deps:
            return None
        def part(d: dict) -> str:
            text = f"## {d['key']}: {d['title']} ({d['role']})\n"
            if task_data(d).get("review_unresolved"):
                why = task_data(d).get("accepted_note") or "no reason was given"
                text += (f"**Reviewers still objected to this when the director accepted it** ({why}). Their findings:\n"
                         f"{quoted(self._last_objections(d), 2500)}\n\n")
            return text + excerpt(d["result"], 8000)
        return "# Results of the tasks yours depends on\n\n" + "\n\n".join(part(d) for d in deps)

    def assignment(self, m: dict, t: dict, by_id: dict[str, dict] | None = None) -> tuple[str, dict, str]:
        """What a specialist is handed for task `t`: (text, item data, the sender's name). Built when the task is
        first staffed, and again when an heir takes the seat over, so both read exactly the same brief."""
        if by_id is None:
            by_id = {r["id"]: r for r in self.db.all("SELECT * FROM tasks WHERE mission_id=?", m["id"])}
        data: dict = {"task_id": t["id"], "mission_id": m["id"]}
        sender = self._director_name(m)
        if t["kind"] == "acceptance":
            return self._inspection_assignment(m, t), data, sender
        if t["kind"] == "review":
            return self._review_assignment(m, t, data), data, sender
        if self.is_solo(m):
            return self._solo_assignment(m, t), data, sender
        parts = [f"# Mission: {m['title']}\n\n{m['brief']}",
                 f"# Your task ({t['key']}): {t['title']}\n\n{t['description'] or '(no further description)'}"]
        deps = self._deps_section(t, by_id)
        if deps:
            parts.append(deps)
        if task_data(t).get("isolate"):
            parts.append(self.app.workspaces.context(t))
        stand_in = task_data(t).get("instead_of")
        if stand_in:
            parts.append(f"This task follows on from earlier work by {stand_in}, who was meant to carry it on but is not "
                         "available, so you are starting fresh. Read the results above and what is in the workspace "
                         "before you change anything.")
        parts += self._checks_note(t)
        if json.loads(t["reviewers"]):
            parts.append("Your result will be reviewed by: " + ", ".join(json.loads(t["reviewers"])) + ".")
        parts.append(f"{self._whom_to_ask(m)} Suggested output folder in the shared workspace: `missions/{m['id']}/`. "
                     "Finish with `complete_task`.")
        return "\n\n".join(parts), data, sender

    @staticmethod
    def _checks_note(t: dict) -> list[str]:
        checks = task_data(t).get("checks")
        return ["When you hand this in, the system runs these commands on a fresh copy of your files (dependencies are not in it, so a command "
                "installs what it needs), and the hand-in is refused while any fails:\n" + "\n".join(f"- `{c}`" for c in checks)
                + "\nIf a check itself is wrong, tell the director."] if checks else []

    def _follow_up(self, m: dict, t: dict, agent: dict, by_id: dict[str, dict]) -> str:
        """The assignment of a further task to an agent that already worked on this mission. It has the mission
        brief in its context already, so the brief is not repeated."""
        earlier = [r["key"] for r in self.db.all("SELECT key FROM tasks WHERE assignee_agent_id=? AND id != ? AND kind='work' "
                                                 "ORDER BY created_at, rowid", agent["id"], t["id"])]
        parts = [f"# A further task for you ({t['key']}): {t['title']}\n\n{t['description'] or '(no further description)'}"]
        deps = self._deps_section(t, by_id)
        if deps:
            parts.append(deps)
        if task_data(t).get("isolate"):
            parts.append("Your earlier work has been merged into the workspace. " + self.app.workspaces.context(t))
        parts.append(f"You keep the context of your earlier work on this mission ({', '.join(earlier) or 'your earlier task'}): "
                     "the mission brief has not changed and is not repeated here.")
        parts += self._checks_note(t)
        if json.loads(t["reviewers"]):
            parts.append("Your result will be reviewed by: " + ", ".join(json.loads(t["reviewers"])) + ".")
        parts.append(f"{self._whom_to_ask(m)} Finish with `complete_task`.")
        return "\n\n".join(parts)

    def queued_for(self, agent_id: str) -> list[dict]:
        """Tasks that are planned for this agent and not yet given to it (blocked or ready, with `assign_to` naming
        its seat). While there are any, its work on the mission is not settled."""
        mission_id = self.db.val("SELECT mission_id FROM agents WHERE id=?", agent_id)
        if not mission_id:
            return []
        out = []
        for t in self.db.all("SELECT * FROM tasks WHERE mission_id=? AND status IN ('blocked','ready') AND assignee_agent_id IS NULL "
                             "AND assign_to IS NOT NULL ORDER BY created_at, rowid", mission_id):
            holder = self.store.living_heir(t["assign_to"])
            if holder and holder["id"] == agent_id:
                out.append(t)
        return out

    def has_more_work(self, agent_id: str, settled_task_id: str) -> bool:
        """Whether an agent whose task has just settled already has more to do on its mission: another task open,
        or one queued for it. Such an agent is asked for its legacy later, when that work settles."""
        return bool(self.store.open_task_of(agent_id, other_than=settled_task_id)) or bool(self.queued_for(agent_id))

    def _flush_deferred_legacy(self, mission_id: str) -> None:
        """Ask the agents whose legacy request was put off for follow-up work that will now never reach them (it
        was cancelled, or the mission is over)."""
        for a in self.db.all("SELECT id, legacy_deferred FROM agents WHERE mission_id=? AND legacy_deferred IS NOT NULL "
                             "AND status NOT IN ('retired','error')", mission_id):
            task = self.db.one("SELECT id, key, status FROM tasks WHERE id=?", a["legacy_deferred"])
            if not task or task["status"] not in ("done", "failed") or self.has_more_work(a["id"], task["id"]):
                continue
            self.app.lineage.ask_legacy(a["id"], f"task {task['key']} is {'done' if task['status'] == 'done' else 'closed as failed'}, "
                                                 "and the follow-up work planned for you was called off", subject=task["id"])

    # ================================================================== hand-offs
    def _own_task(self, agent: dict, kind: str | None = None) -> dict:
        """The task this agent is handing in: the one `agents.task_id` names, which must be running. An agent that
        has held several tasks can only ever hand in the one it holds now."""
        if not agent["task_id"]:
            raise OrchestrationError("you have no assigned task")
        t = self.store.task_row(agent["task_id"])
        judging = t["kind"] in JUDGING_KINDS
        if kind == "review" and not judging:
            raise OrchestrationError("your task is not a review; finish it with complete_task")
        if kind == "work" and judging:
            raise OrchestrationError("your task is a review; finish it with submit_review")
        if t["status"] != "running":
            raise OrchestrationError(f"your task {t['key']} is {t['status']}, so it cannot be completed again right now")
        if t["assignee_agent_id"] != agent["id"]:
            raise OrchestrationError(f"task {t['key']} is not assigned to you any more")
        return t

    def check_revision(self, agent: dict, revision: int | None) -> None:
        """A task whose instructions changed while it was being done is handed in only by someone who has read them."""
        t = self._own_task(agent, "work")
        current = int(task_data(t).get("revision") or 1)
        if current > 1 and revision != current:
            raise OrchestrationError(f"the instructions of task {t['key']} were changed while you worked on it (revision "
                                     f"{current}). They now read:\n\n# {t['title']}\n\n{t['description']}\n\nMake sure your "
                                     f"result meets them, then call `complete_task` again with `revision`: {current}")

    def complete_task(self, agent: dict, result: str, status: str = "done", revision: int | None = None) -> dict:
        if status != "failed":
            self.check_revision(agent, revision)
        t = self._own_task(agent, "work")
        m = self.store.mission_row(t["mission_id"])
        if status == "failed":
            row = self.store.set_task(t["id"], status="failed", result=result)
            self._work_settled(m, row, f"Task {t['key']} \"{t['title']}\" ({t['role']}) FAILED.\n\nReported by {agent['name']}:\n{excerpt(result, 3000)}")
            self.app.lineage.ask_legacy(agent["id"], f"task {t['key']} was closed as failed", subject=t["id"])
        elif json.loads(t["reviewers"]) and not task_data(t).get("merge_only"):
            row = self._start_reviews(t, result)
        else:
            blocked = self._land(m, t)
            if blocked:
                raise OrchestrationError(blocked)
            row = self.store.set_task(t["id"], status="done", result=result)
            self._work_settled(m, row, f"Task {t['key']} \"{t['title']}\" ({t['role']}) is done.\n\nResult from {agent['name']}:\n{excerpt(result, 3000)}")
            self.app.lineage.ask_legacy(agent["id"], f"task {t['key']} is done", subject=t["id"])
        self.schedule(t["mission_id"])
        return self.store.task_obj(row)

    def _land(self, m: dict, t: dict) -> str | None:
        """Merge a finished task's working copy into the workspace. Returns why it could not be, or None."""
        paths = self.app.workspaces.land(t)
        if not paths:
            data = task_data(t)
            if data.pop("merge_only", None) or data.pop("conflicts", None):
                data.pop("conflicts", None)
                self.db.update("tasks", t["id"], data=dumps(data))
            return None
        return ("the workspace changed while this was being finished, and these files now conflict: " + ", ".join(paths[:20])
                + ". Call `complete_task` again: it brings the changes into your copy for you to resolve")

    def abandon_task(self, agent: dict, reason: str) -> None:
        """An agent cannot continue its task at all (e.g. the model refused). Never leave the queue hanging on it."""
        if not agent["task_id"]:
            return
        t = self.store.task_row(agent["task_id"])
        if t["status"] != "running" or t["assignee_agent_id"] != agent["id"]:
            return
        if t["kind"] == "review":
            self.store.set_task(t["id"], status="failed", result=reason)
            self._resolve_reviews(t["review_of"])
        elif t["kind"] == "acceptance":
            self.store.set_task(t["id"], status="failed", result=reason)
            self._inspection_unavailable(self.store.mission_row(t["mission_id"]), reason)
        else:
            self.complete_task(agent, reason, "failed")

    def update_task(self, agent: dict, task_ref: str, **changes) -> dict:
        m = self._mission_of(agent)
        if agent["id"] != m["director_agent_id"]:
            raise OrchestrationError("only the director can modify tasks; ask the director with send_message")
        self._refuse_while_inspected(m)
        t = self.find_task(m["thread_id"], task_ref, m["id"])
        if t["kind"] == "acceptance":
            raise OrchestrationError("the independent check of the mission belongs to the system: it cannot be edited, cancelled or reopened")
        fields = {k: v for k, v in changes.items() if k in ("title", "description") and v}
        status = changes.get("status")
        if changes.get("depends_on") is not None:
            if t["status"] not in ("blocked", "ready") or t["assignee_agent_id"]:
                raise OrchestrationError(f"task {t['key']} is {t['status']}: dependencies can only change before work starts")
            board = {x["key"]: x["id"] for x in self.db.all("SELECT key, id FROM tasks WHERE mission_id=?", m["id"])}
            unknown = [d for d in changes["depends_on"] if d not in board and d not in board.values()]
            if unknown:
                raise OrchestrationError(f"unknown task(s) in depends_on: {', '.join(map(str, unknown))}")
            with self.db.tx():
                self._set_deps(t, [board.get(d, d) for d in changes["depends_on"]])
                self._refuse_cycles(m["id"])
            t = self.store.task_row(t["id"])
        if status == "cancelled":
            if t["status"] in TERMINAL_TASK:
                raise OrchestrationError(f"task {t['key']} is already {t['status']}")
            self._cancel_task(m, t)
        elif status == "accept":
            return self._accept_disputed(m, t, changes.get("note") or "")
        elif status == "reopen":
            fields.update(self._reopen(agent, t, changes.get("note") or ""))
        elif status:
            raise OrchestrationError("status can only be set to 'cancelled', 'reopen' or 'accept'")
        if changes.get("checks") is not None:
            t = {**t, "data": dumps({**task_data(t), "checks": self.clean_checks(changes["checks"])})}
            self.db.update("tasks", t["id"], data=t["data"])
        edited = [k for k in ("title", "description") if k in fields and fields[k] != t[k]]
        if edited and not status and t["assignee_agent_id"] and t["status"] in ("running", "review"):
            data = task_data(t)
            data["revision"] = int(data.get("revision") or 1) + 1
            fields["data"] = dumps(data)
        row = self.store.set_task(t["id"], **fields) if fields else self.store.task_row(t["id"])
        if "data" in fields and edited:
            self.store.push(t["assignee_agent_id"], "task_changed",
                            f"The director changed your task {row['key']} (revision {task_data(row)['revision']}). It now reads:\n\n"
                            f"# {row['title']}\n\n{row['description']}\n\nWork to this from now on. When you hand it in, pass "
                            f"`revision`: {task_data(row)['revision']} to `complete_task` to confirm you have read it.",
                            sender=agent["name"], data={"task_id": t["id"]}, wake=t["status"] == "running")
        self.schedule(m["id"])
        return self.store.task_obj(self.store.task_row(t["id"]))

    def _cancel_task(self, m: dict, t: dict) -> None:
        row = self.store.set_task(t["id"], status="cancelled")
        self._cancel_child(row)
        if t["assignee_agent_id"]:
            self.app.runtime.interrupt(t["assignee_agent_id"])
        self._cancelled(m, row)

    def _accept_disputed(self, m: dict, t: dict, note: str) -> dict:
        """The director overrules the reviewers of a disputed task, on the record."""
        if t["status"] != "disputed":
            raise OrchestrationError(f"task {t['key']} is {t['status']}; only a disputed task can be accepted")
        if not note.strip():
            raise OrchestrationError("say in `note` why the reviewers' objections do not stand in the way; it is shown to whoever builds on this")
        paths = self.app.workspaces.land(t)
        if paths:
            raise OrchestrationError(f"task {t['key']} cannot be merged into the workspace as it is: {', '.join(paths[:20])} changed there since. "
                                     "Reopen it so its author can resolve that, or replace it")
        row = self.store.set_task(t["id"], status="done", data=dumps({**task_data(t), "accepted_note": note.strip()[:2000]}))
        self._ask_reviewers(row)
        self._settled(row)
        self.schedule(m["id"])
        return self.store.task_obj(row)

    def _reopen(self, director: dict, t: dict, note: str) -> dict:
        """Send a finished work task back to whoever did it. Refused while that agent holds another task: it works
        on one thing at a time, and a reopened task alongside a running one could be handed in as the other."""
        if task_data(t).get("workstream"):
            raise OrchestrationError("a workstream is not reopened: open a new one for what is left to do")
        if t["kind"] != "work":
            raise OrchestrationError("only a work task can be reopened; a review is settled together with the task it reviewed")
        if t["status"] not in SETTLED_FOR_AUTHOR or not t["assignee_agent_id"]:
            raise OrchestrationError("only a finished task that had an assignee can be reopened")
        holder = self.store.living_heir(t["assignee_agent_id"])
        if not holder:
            raise OrchestrationError(f"the agent that did {t['key']} is gone and nobody holds its seat; plan a new task instead")
        busy = self.store.open_task_of(holder["id"], other_than=t["id"])
        if busy:
            raise OrchestrationError(f"{holder['name']} is working on task {busy['key']} now, and an agent holds one task at a time. "
                                     f"Wait until {busy['key']} is settled, or plan the extra work as a new task with "
                                     f"assign_to \"{holder['name']}\": it takes that up as soon as it is free")
        data = task_data(t)
        for stale in ("rereview", "review_unresolved", "rejected_by", "accepted_note"):      # the next round of reviews starts afresh
            data.pop(stale, None)
        self.store.set_agent(holder["id"], task_id=t["id"])
        self.store.push(holder["id"], "review_feedback",
                        f"The director reopened your task {t['key']}.\n\n{note}\n\n"
                        "Continue the work, then call `complete_task` again.", sender=director["name"], data={"task_id": t["id"]})
        return {"status": "running", "attempt": t["attempt"] + 1, "data": dumps(data), "assignee_agent_id": holder["id"]}

    def _cancelled(self, m: dict, t: dict) -> None:
        """What a cancelled task leaves behind must not hang: the reviews of a task that was under review go with
        it, a cancelled review lets its target settle on the reviews that remain, and an agent that was waiting for
        this task as its follow-up is asked for its legacy now."""
        for r in self.db.all(f"SELECT * FROM tasks WHERE review_of=? AND {OPEN_TASK}", t["id"]):
            self.store.set_task(r["id"], status="cancelled")
            if r["assignee_agent_id"]:
                self.app.runtime.interrupt(r["assignee_agent_id"])
        if t["kind"] == "review" and t["review_of"]:
            self._resolve_reviews(t["review_of"])
        self._flush_deferred_legacy(m["id"])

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
        return self.db.val(f"SELECT COUNT(*) FROM tasks WHERE mission_id=? AND {OPEN_TASK}", mission_id)

    def _notify_director(self, m: dict, body: str, task: dict | None = None) -> None:
        if not m["director_agent_id"] or m["status"] != "running":
            return
        rows = self.db.all("SELECT key, status FROM tasks WHERE mission_id=? AND kind='work' ORDER BY created_at, rowid", m["id"])
        board = ", ".join(f"{r['key']}={r['status']}" for r in rows)
        if len(rows) > BOARD_FULL:
            tally: dict[str, int] = {}
            for r in rows:
                tally[r["status"]] = tally.get(r["status"], 0) + 1
            live = [r for r in rows if r["status"] not in ("done", "cancelled", "blocked")]
            board = (", ".join(f"{n} {s}" for s, n in sorted(tally.items())) + ". Not settled: "
                     + (", ".join(f"{r['key']}={r['status']}" for r in live[:BOARD_FULL]) or "none")
                     + (f" and {len(live) - BOARD_FULL} more" if len(live) > BOARD_FULL else "") + " (list_tasks has the rest)")
        self.store.push(m["director_agent_id"], "task_update", f"{body}\n\nTask board: {board}", sender="task queue",
                        data={"task_id": task["id"] if task else None, "mission_id": m["id"]})

    # ================================================================== messaging (the thread bus)
    def send(self, sender: dict, to: str, body: str, mission_id: str | None = None) -> dict:
        """Route a message from one agent to others in the thread, or to one in another thread of the same namespace.
        Returns {delivered_to: [names]}."""
        thread = self.store.thread_row(sender["thread_id"])
        outside = self._elsewhere(thread, (to or "").strip())
        if outside:
            return self._send_outside(sender, thread, outside, body)
        if mission_id and not self.db.val("SELECT 1 FROM missions WHERE id=? AND thread_id=?", mission_id, thread["id"]):
            raise NotFound(f"mission {mission_id} not found")
        mid = mission_id or sender["mission_id"]
        if not mid:   # the lead: default to its most recent mission
            mid = self.db.val("SELECT id FROM missions WHERE thread_id=? AND parent_mission_id IS NULL "
                              "ORDER BY (status IN ('queued','running')) DESC, created_at DESC LIMIT 1", thread["id"])
        target = (to or "").strip()
        low = target.lower()
        wake = True
        note = None
        if low == "lead":
            recipients, to_addr, to_name = [self.store.agent_row(thread["lead_agent_id"])], "lead", "Lead"
        elif low == "director":
            m = self.store.mission_row(mid) if mid else None
            if m and not m["director_agent_id"] and self.is_solo(m):
                recipients, to_addr, to_name, note = self._solo_director(thread, m, sender)
            elif not m or not m["director_agent_id"]:
                raise OrchestrationError("there is no mission with a director to message yet")
            else:
                up = self.parent_of(m) if sender["id"] == m["director_agent_id"] else None
                if up:                # the director of a workstream answers to the director of the mission it is part of
                    boss = self.store.agent_row(self.store.mission_row(up["mission"])["director_agent_id"])
                    recipients, to_addr, to_name = [boss], boss["id"], boss["name"]
                else:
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
        out = {"delivered_to": [r["name"] for r in recipients], "wakes_recipients": wake}
        if note:
            out["note"] = note
        return out

    def _agent_by_ref(self, thread_id: str, ref: str) -> dict | None:
        """An agent of this thread by id or name. A retired agent resolves to whoever holds its seat now."""
        row = self.db.one("SELECT * FROM agents WHERE thread_id=? AND (id=? OR LOWER(name)=LOWER(?))", thread_id, ref, ref)
        if row and row["status"] == "retired":
            return self.store.living_heir(row["id"])
        return row

    def user_message_to_agent(self, agent_id: str, body: str, reply_to: str | None = None, by: dict | None = None) -> None:
        """`reply_to` is the feed post the user was answering, if they replied to one there."""
        agent = self.store.agent_row(agent_id)
        if agent["status"] == "retired":
            heir = self.store.living_heir(agent_id)
            if not heir:
                raise OrchestrationError(f"{agent['name']} has retired and nobody holds its seat")
            agent, agent_id = heir, heir["id"]
        self.store.add_bus(agent["thread_id"], agent["mission_id"], None, by["name"] if by else "You", agent_id, agent["name"], body,
                           reply_to=reply_to)
        self.store.push(agent_id, "user_message" if agent["role"] == "lead" else "message", body, sender="user",
                        data={"direct": True, **({"by": by} if by else {})})
