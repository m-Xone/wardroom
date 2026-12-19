"""Independent acceptance of a mission.

A director plans the work and judges it; it should not also be the one who declares it finished. So when it calls
`complete_mission` the report is not delivered. The mission stays `running`, its data records
`acceptance = {state: "pending", round: n, report: <the proposed report>}`, and one task of kind `acceptance`
(key `accept.<n>`) goes to a fresh agent of the role `inspector`, which took no part in the work. It verifies the
result against the brief and finishes with `submit_review`:

  approve          the mission completes as it always did, and the report ends with what the inspector found.
  revise | reject  the director is woken with the findings (`acceptance_feedback`) and the mission carries on;
                   state `sent_back`. It may add or reopen tasks, then calls `complete_mission` again.

This cannot go round for ever and cannot hide a failed check:

  * at most `max_inspections` inspections (a setting; two more for a long mission) are started for one mission. A `complete_mission` after that delivers the
    report without another, and if the last inspection sent the work back, the report ends with a section headed
    "Not independently accepted" that quotes those findings (state `skipped`).
  * an inspector that cannot do its job (refusal, API error, crash, no verdict after being prompted) does not hold
    the report back: the mission completes with a note that the check could not be carried out, and why (state
    `unavailable`). The watchdog treats the inspector like any assignee, and never parks the mission as stalled
    while an inspection is pending.
  * while an inspection is pending the task board is frozen: nothing can be planned, reopened or cancelled, so
    what the inspector judges is what gets delivered.

`complete_mission` also no longer cancels open tasks silently: it is refused while any task is open, unless the
director passes `abandon_open_tasks`, and the inspector is shown which tasks were abandoned.

Solo orders, and missions that are cancelled or fail, have no acceptance check. The limit `acceptance` (0 | 1)
switches it off; it is read when the report is handed in.

A mixin of `Orchestrator` (orchestrator.py); see orch_common.py for why.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from .db import dumps, now
from .orch_common import MAX_INSPECTIONS, OPEN_TASK, OrchestrationError, quoted, task_data
from .reviews import READ_AND_RUN

if TYPE_CHECKING:
    from .app import App

FROZEN = ("an independent check of the report you handed in is in progress, and until it is finished the task board is "
          "frozen so that what is checked is what gets delivered. You will be woken with the inspector's findings if the "
          "mission is sent back, and can re-plan then. If the user's needs have changed meanwhile, tell `lead`")


class AcceptanceMixin:
    app: "App"

    def _acceptance_on(self, m: dict) -> bool:
        return bool(int(self.store.limits(self.store.owner_of(m["thread_id"])).get("acceptance", 1) or 0))

    def max_inspections(self, m: dict) -> int:
        """How many independent checks a mission's report may get. A long mission, whose report covers more, gets more."""
        extra = 2 if json.loads(m["data"] or "{}").get("profile") == "long" and not self.parent_of(m) else 0
        return max(1, int(self.store.limits(self.store.owner_of(m["thread_id"])).get("max_inspections") or MAX_INSPECTIONS)) + extra

    def _check(self, mission_id: str) -> dict:
        """The acceptance record of a mission, {} when there is none."""
        return dict(self.store.mission_data(mission_id).get("acceptance") or {})

    def _inspection_pending(self, mission_id: str) -> bool:
        return self._check(mission_id).get("state") == "pending"

    def _refuse_while_inspected(self, m: dict) -> None:
        if self._inspection_pending(m["id"]):
            raise OrchestrationError(FROZEN)

    # ================================================================== handing the report in
    def complete_mission(self, agent: dict, report: str, abandon_open_tasks: bool = False) -> dict:
        m = self._mission_of(agent)
        if agent["id"] != m["director_agent_id"]:
            raise OrchestrationError("only the mission's director can complete it")
        if m["status"] != "running":
            raise OrchestrationError(f"mission is already {m['status']}")
        if not (report or "").strip():
            raise OrchestrationError("the report is empty")
        check = self._check(m["id"])
        if check.get("state") == "pending":
            raise OrchestrationError("the report you handed in is already with an independent inspector. There is nothing to "
                                     "do until that check is finished: end your turn, and you will be woken if it sends the "
                                     "mission back")
        still_open = self.db.all(f"SELECT id, key, title, status, assignee_agent_id FROM tasks WHERE mission_id=? AND {OPEN_TASK} "
                                 "ORDER BY created_at, rowid", m["id"])
        if still_open and not abandon_open_tasks:
            listing = "\n".join(f"- {t['key']} \"{t['title']}\": {t['status']}" for t in still_open)
            raise OrchestrationError(f"the mission still has {len(still_open)} open task{'' if len(still_open) == 1 else 's'}, so it "
                                     f"cannot be closed yet:\n{listing}\nWait for them to finish; or cancel the ones that no longer "
                                     "matter with `update_task` (status 'cancelled'); or call `complete_mission` again with "
                                     "`abandon_open_tasks: true` and explain in the report why they were abandoned")
        if still_open:
            for t in still_open:
                if t["assignee_agent_id"]:
                    self.app.runtime.interrupt(t["assignee_agent_id"])
            self._close_tasks(m["id"])
            abandoned = list(self.store.mission_data(m["id"]).get("abandoned_tasks") or []) + [t["key"] for t in still_open]
            self.store.patch_mission_data(m["id"], emit=False, abandoned_tasks=abandoned)
        for t in still_open:
            self._cancel_child(self.store.task_row(t["id"]))
        started = int(check.get("round") or 0)
        if not self._acceptance_on(m) or self.is_solo(m) or started >= self.max_inspections(m):
            return self._deliver(m, report)
        return self._start_inspection(m, report, started + 1)

    def _start_inspection(self, m: dict, report: str, round_no: int) -> dict:
        """Put the report in front of a fresh inspector. The record and its task are written together, so a pending
        check always has a task; staffing it is the scheduler's job, and the watchdog's if that fails."""
        check = {**self._check(m["id"]), "state": "pending", "round": round_no, "report": report}
        with self.db.tx():
            self.store.patch_mission_data(m["id"], acceptance=check)
            self.store.create_task(m["thread_id"], f"Independent acceptance check of the mission: {m['title']}",
                                   mission_id=m["id"], kind="acceptance", role="inspector", status="ready",
                                   created_by="system", key=f"accept.{round_no}", data={"round": round_no})
        self.schedule(m["id"])
        return self.store.mission_obj(m["id"])

    def _inspection_assignment(self, m: dict, t: dict) -> str:
        """Everything an inspector gets: the brief verbatim, the criteria, the proposed report, the task board."""
        data = json.loads(m["data"] or "{}")
        check = data.get("acceptance") or {}
        round_no = int(task_data(t).get("round") or check.get("round") or 1)
        abandoned = set(data.get("abandoned_tasks") or [])
        board = []
        for r in self.db.all("SELECT * FROM tasks WHERE mission_id=? AND kind='work' ORDER BY created_at, rowid", m["id"]):
            extra = task_data(r)
            notes = [n for n, on in (("finished with review findings UNRESOLVED", extra.get("review_unresolved")),
                                     ("REJECTED in review", extra.get("rejected_by")),
                                     ("ABANDONED by the director when it handed the report in", r["key"] in abandoned)) if on]
            board.append(f"- {r['key']} ({r['role']}) \"{r['title']}\": {r['status']}" + ("; " + "; ".join(notes) if notes else ""))
        parts = [f"# Independent acceptance check ({t['key']}) of the mission: {m['title']}\n\nThe director has declared this "
                 "mission finished. You took no part in it. Decide whether it did what was asked, before the report below is "
                 f"delivered to the user. This is check {round_no} of at most {self.max_inspections(m)}.",
                 f"## The mission brief (verbatim)\n{m['brief']}",
                 "## Done when (the acceptance criteria)\n" + (data.get("done_when") or
                                                                "The work order states no separate criteria: take the definition of done from the brief."),
                 f"## The report the director proposes to deliver\n{check.get('report') or '(no report on record)'}",
                 "## The task board\n" + ("\n".join(board) or "No tasks were planned: the director did the work itself, or judged that none was needed.")]
        if round_no > 1 and check.get("findings"):
            parts.append("## What the check before yours found\nAn earlier inspector sent the mission back with the findings "
                         "below, and the director has handed it in again. Check that each was dealt with; beyond that, hold "
                         f"the mission to the brief as you would on a first look.\n\n{quoted(check['findings'])}")
        parts.append("## What to do\nVerify rather than trust. Open the artifacts the report names (`fs_read`, `fs_list`, "
                     "`fs_search`; `get_task` returns any task's full result and its reviews), run what can be run, and check "
                     f"each of the report's claims against the brief's definition of done. {READ_AND_RUN} Finish with "
                     "`submit_review`: `approve` if the mission did what was asked and the report claims nothing the work "
                     "does not show; `revise` if not, with findings the director can act on. Either way, what you find is "
                     "attached to the report the user reads.")
        parts.append(self._whom_to_ask(m))
        return "\n\n".join(parts)

    # ================================================================== the verdict
    def _inspection_verdict(self, agent: dict, rt: dict, verdict: str, findings: str) -> dict:
        verdict = "approve" if verdict == "approve" else "revise"      # an inspector cannot reject a mission: it sends it back
        row = self.store.set_task(rt["id"], status="done", result=f"**Verdict: {verdict}**\n\n{findings}",
                                  data=dumps({**task_data(rt), "verdict": verdict}))
        # The inspector is asked for its legacy when the mission it checked ends (`_ask_inspectors`), not here.
        m = self.store.mission_row(rt["mission_id"])
        check = self._check(m["id"])
        if m["status"] != "running" or check.get("state") != "pending" or check.get("round") != task_data(rt).get("round"):
            return self.store.task_obj(row)           # the mission moved on without this check (cancelled, failed, delivered)
        if verdict == "approve":
            self._deliver(m, check.get("report") or "", accepted=findings)
            return self.store.task_obj(row)
        round_no = int(check["round"])
        self.store.patch_mission_data(m["id"], acceptance={**check, "state": "sent_back", "findings": findings, "unresolved": True})
        if round_no < self.max_inspections(m):
            after = "A fresh inspector will then check it once more."
        else:
            after = ("That was the last independent check. Your next `complete_mission` delivers the report to the lead as you "
                     "write it, with these findings attached under \"Not independently accepted\" for the user to read, so "
                     "fix what can be fixed and say in the report what was done about each finding.")
        self.store.push(m["director_agent_id"], "acceptance_feedback",
                        f"The independent check of your report (check {round_no} of at most {self.max_inspections(m)}) did not accept "
                        "the mission. It is still open, and nothing has been delivered to the lead.\n\n"
                        f"## The inspector's findings\n{findings}\n\n"
                        "Deal with each finding: plan the missing work (`plan_tasks`; use `assign_to` to give a fix to the agent "
                        "who built the thing), reopen a task, or correct the report where it claimed more than the work shows. "
                        f"Then call `complete_mission` again. {after}",
                        sender=agent["name"], data={"mission_id": m["id"], "round": round_no})
        return self.store.task_obj(row)

    def _inspection_unavailable(self, m: dict, why: str) -> None:
        """The check cannot be carried out. The mission must not hang on it: deliver the report, and say so."""
        m = self.store.mission_row(m["id"])
        check = self._check(m["id"])
        if m["status"] != "running" or check.get("state") != "pending":
            return
        for t in self.db.all(f"SELECT id, assignee_agent_id FROM tasks WHERE mission_id=? AND kind='acceptance' AND {OPEN_TASK}", m["id"]):
            self.store.set_task(t["id"], status="failed", result=f"The check could not be carried out: {why}")
            if t["assignee_agent_id"]:
                self.app.runtime.interrupt(t["assignee_agent_id"])
        self._deliver(m, check.get("report") or "", unavailable=why)

    # ================================================================== delivery
    def _deliver(self, m: dict, report: str, accepted: str | None = None, unavailable: str | None = None) -> dict:
        """Close the mission and send the report to the lead, ending with the truth about its independent check:
        what the inspector found (`accepted`), that the check could not be carried out (`unavailable`), or, when the
        last inspection sent the work back and none has accepted it since, that it was not accepted."""
        m = self.store.mission_row(m["id"])
        if m["status"] != "running":
            return self.store.mission_obj(m)
        check = self._check(m["id"])
        open_findings = check.get("findings") if check.get("unresolved") else None
        state, section = check.get("state"), ""
        if accepted is not None:
            state = "accepted"
            check.update(findings=accepted, unresolved=False)
            section = ("\n\n## Independent check\nBefore this report was delivered, an inspector that took no part in the work "
                       f"checked the result against the brief and accepted it (check {check.get('round')} of at most "
                       f"{self.max_inspections(m)}). Its findings:\n\n{quoted(accepted)}")
        elif unavailable is not None:
            state = "unavailable"
            section = ("\n\n## Independent check not carried out\nThis report was to be checked by an independent inspector "
                       f"before delivery, and that check could not be carried out: {unavailable}. The report is delivered as "
                       "the director wrote it.")
            if open_findings:
                section += ("\n\n## Not independently accepted\nAn earlier check sent the mission back with the findings below, "
                            f"and no later check confirmed that they were resolved:\n\n{quoted(open_findings)}")
        elif open_findings:
            state = "skipped"
            section = ("\n\n## Not independently accepted\nThis report was delivered without passing its independent check. "
                       f"The mission was inspected {check.get('round')} time{'' if check.get('round') == 1 else 's'}; the last "
                       "inspection sent the work back and no further inspection was run. The inspector's last findings, "
                       f"which nobody has confirmed as resolved:\n\n{quoted(open_findings)}")
        final = (report or "").rstrip() + section
        self._close_tasks(m["id"])
        if check:
            check.pop("report", None)
            self.store.patch_mission_data(m["id"], emit=False, acceptance={**check, "state": state})
        obj = self.store.set_mission(m["id"], status="done", finished_at=now(), report=final)
        self._report_to_lead(m, f"Mission \"{m['title']}\" finished.\n\n{final}", "done")
        if m["director_agent_id"]:
            self.app.lineage.ask_legacy(m["director_agent_id"], f"the mission \"{m['title']}\" is complete", subject=f"mission:{m['id']}")
        self._ask_inspectors(m, "has been delivered")
        self._flush_deferred_legacy(m["id"])
        return obj

    def _ask_inspectors(self, m: dict, outcome: str) -> None:
        """The mission is over (delivered, or failed): ask each inspector that delivered a verdict on it what to
        pass on, once. Not when its verdict went in, because a mission that is sent back is not finished, and the
        outcome is part of what an inspector learns. One whose check could not be carried out has no verdict and
        is not asked; nor is anyone when a mission is cancelled."""
        for holder in dict.fromkeys(t["assignee_agent_id"] for t in self.db.all(
                "SELECT assignee_agent_id FROM tasks WHERE mission_id=? AND kind='acceptance' AND status='done' "
                "AND assignee_agent_id IS NOT NULL ORDER BY created_at, rowid", m["id"])):
            self.app.lineage.ask_legacy(holder, f"the mission \"{m['title']}\", which you checked, {outcome}",
                                        subject=f"mission:{m['id']}")

    def acceptance_note(self, m: dict) -> str | None:
        """Where the independent check stands, for a director that takes the seat over mid-mission."""
        check = self._check(m["id"])
        if check.get("state") == "pending":
            return (f"## Acceptance\nThe report has been handed in and an independent inspector is checking it (check "
                    f"{check.get('round')} of at most {self.max_inspections(m)}). There is nothing to do until that is finished; you "
                    "are woken with the findings if the mission is sent back.")
        if check.get("state") == "sent_back":
            return (f"## Acceptance\nThe independent check (check {check.get('round')} of at most {self.max_inspections(m)}) sent the "
                    f"mission back with these findings, which are yours to deal with before calling `complete_mission` again:\n\n"
                    f"{quoted(check.get('findings'))}")
        return None
