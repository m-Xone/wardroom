"""Solo orders: a work order carried out by one specialist, with no director.

The smallest job that leaves the lead's own turn should not pay for a director to plan a single task. A solo
mission has `director_agent_id` null, is running from the moment it is dispatched (same concurrency limit and
queueing as crew missions), and has exactly one work task, keyed `solo`, whose description is the brief. When that
task settles the mission ends with it: done, with the task's result as the report, or failed, with the reason.
Reviews work as they do in a crew. There is no independent acceptance check: nobody planned anything to check.

Everything else that assumes a director asks `Orchestrator._steward` or `is_solo` instead of dereferencing one.

A mixin of `Orchestrator` (orchestrator.py); see orch_common.py for why.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from . import prompts
from .db import now
from .orch_common import BUDGET_WARNING, OrchestrationError, quoted, task_data

if TYPE_CHECKING:
    from .app import App

SOLO_KEY = "solo"


class SoloMixin:
    app: "App"

    def is_solo(self, mission: dict | str | None) -> bool:
        """Whether a mission (its row, its API object, or its id) is a solo order."""
        if not mission:
            return False
        if isinstance(mission, str):
            return self.store.mission_data(mission).get("mode") == "solo"
        if "data" in mission:
            return json.loads(mission["data"] or "{}").get("mode") == "solo"
        return mission.get("mode") == "solo"

    def _solo_spec(self, role: str | None, reviewers: list | None) -> dict:
        """The checked `role` and `reviewers` of a solo order, as they are stored on the mission."""
        role = (role or "").strip()
        if not role:
            raise OrchestrationError("a solo order needs `role`: the specialist who does the work. One of: "
                                     + ", ".join(prompts.WORKING_ROLE_IDS))
        problem = prompts.why_not_staffable(role)
        if problem:
            raise OrchestrationError(f"a solo order cannot go to that role: {problem}")
        if role not in prompts.WORKING_ROLE_IDS:
            raise OrchestrationError(f"a solo order is carried out by a working role, and '{role}' is a review role. Working "
                                     f"roles: {', '.join(prompts.WORKING_ROLE_IDS)}. Name review roles in `reviewers`")
        if reviewers is not None and not isinstance(reviewers, list):
            raise OrchestrationError("`reviewers` must be a list of review roles")
        reviewers = list(dict.fromkeys(reviewers or []))
        for r in reviewers:
            self._check_reviewer(r)
        return {"role": role, "reviewers": reviewers}

    def _start_solo(self, m: dict) -> None:
        """Dispatch a solo order: the mission is running and its one task exists, together or not at all, and the
        task is staffed at once."""
        data = json.loads(m["data"] or "{}")
        with self.db.tx():
            self.store.set_mission(m["id"], status="running", started_at=now())
            self.store.create_task(m["thread_id"], m["title"], mission_id=m["id"], kind="work", description=m["brief"],
                                   role=data["role"], status="ready", reviewers=list(data.get("reviewers") or []),
                                   created_by="system", key=SOLO_KEY)
            self.store.add_message(m["thread_id"], "notice", f"Mission started: {m['title']}",
                                   meta={"kind": "mission_started", "mission_id": m["id"], "mode": "solo"})
        self.schedule(m["id"])

    def _solo_assignment(self, m: dict, t: dict) -> str:
        """What the specialist of a solo order is handed. The brief is the task, so it is given once."""
        data = json.loads(m["data"] or "{}")
        parts = [f"# Work order: {m['title']}\n\n{m['brief']}"]
        if data.get("done_when"):
            parts.append(f"## Done when\n{data['done_when']}")
        parts.append("You are doing this order on your own, for the lead agent, which commissioned it on the user's behalf. "
                     "There is no director and no crew: nobody has planned this for you, so decide the approach yourself "
                     "and carry it through. Questions go to `lead` with `send_message` (a message addressed to `director` "
                     "reaches the lead as well); ask only what you cannot settle yourself, and keep working on whatever "
                     "does not depend on the answer.")
        budget = float(data.get("budget_usd") or 0)
        if budget:
            parts.append(f"The user allows about ${budget:.2f} of model usage for this order (estimated at list prices). You "
                         f"will be told at {int(BUDGET_WARNING * 100)}%; at 100% the order pauses until the user raises it.")
        if json.loads(t["reviewers"]):
            parts.append("Your result will be reviewed by: " + ", ".join(json.loads(t["reviewers"])) + ".")
        parts.append(f"Suggested output folder in the shared workspace: `missions/{m['id']}/`. Finish with `complete_task`: "
                     "your result is the report the lead relays to the user, so lead with the outcome and say where the "
                     "artifacts are. If it cannot be done, call `complete_task` with status `failed` and say why.")
        return "\n\n".join(parts)

    def _solo_director(self, thread: dict, m: dict, sender: dict) -> tuple[list[dict], str, str, str]:
        """Where a message addressed to `director` goes in a mission that has none: (recipients, address, name,
        what to tell the sender). From the specialist or its reviewers it goes to the lead; from the lead, to the
        specialist doing the order."""
        if sender["id"] == thread["lead_agent_id"]:
            holder = self.store.living_heir(self._steward(m) or "")
            if not holder:
                raise OrchestrationError("that mission is a solo order with no director, and its specialist has not started yet")
            return [holder], holder["id"], holder["name"], (f"This is a solo order with no director: your message went to "
                                                             f"{holder['name']}, the specialist doing it.")
        return [self.store.agent_row(thread["lead_agent_id"])], "lead", "Lead", (
            "This is a solo order: there is no director. Your message was delivered to the lead, which commissioned it.")

    def _solo_settled(self, m: dict, task: dict) -> None:
        """The one task of a solo order has reached done or failed, and the mission ends with it."""
        m = self.store.mission_row(m["id"])
        if m["status"] != "running":
            return
        holder = self.db.one("SELECT name, role FROM agents WHERE id=?", task["assignee_agent_id"] or "") or {}
        who = holder.get("name") or "the specialist"
        role = prompts.role_label(holder.get("role") or task["role"])
        if task["status"] == "done":
            report = (task["result"] or "").strip() or "(the specialist handed in an empty result)"
            if task_data(task).get("review_unresolved"):
                report = ("## Unresolved review findings\nThe review rounds ran out with the reviewers still objecting. "
                          f"Their last findings:\n\n{quoted(self._last_objections(task))}\n\n---\n\n{report}")
            self._close_tasks(m["id"])
            self.store.set_mission(m["id"], status="done", finished_at=now(), report=report)
            self._report_to_lead(m, f"Solo order \"{m['title']}\" finished. {who} ({role}) reports:\n\n{report}", "done", sender=who)
        else:
            reason = (task["result"] or "").strip() or "no reason was given"
            self._close_tasks(m["id"])
            self.store.set_mission(m["id"], status="failed", finished_at=now(), report=reason)
            self._report_to_lead(m, f"Solo order \"{m['title']}\" failed. {who} ({role}) could not complete it:\n\n{reason}\n\n"
                                    "It was given to a single specialist with no director, so nobody could plan around the "
                                    "problem. If it deserves another attempt, resubmit it with `submit_work_order` as a crew "
                                    "mission (mode 'crew'), and tell the user what happened.", "failed", sender=who)
