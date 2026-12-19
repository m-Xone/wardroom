"""Review rounds that converge.

A task may require approval from review roles. The rounds are built so that each one narrows the question:

  round 1    one fresh reviewer per requested role.
  revise     the result goes back to its author (same session). When the author hands it in again, only the
             reviewers who objected look again, and each is the SAME agent as before: it is shown its own findings
             and the new result, and asked whether those findings were addressed. Approvals from earlier rounds
             stand. A role whose earlier review could not be completed at all gets a fresh reviewer.
  reject     the approach itself is wrong. The task is settled as `failed` with the rejection attached, the other
             reviews of that attempt are cancelled, and the director is told to re-plan. Nothing goes back to
             the author.
  the bound  after `max_review_rounds` attempts with objections outstanding the task is `disputed`: its director
             decides, and nothing that depends on it starts before that. (A solo order is delivered with
             `review_unresolved`, and the lead decides.)

A second-round review is an ordinary review task (key `T.r<attempt>.<role>`) whose data names the reviewer it is
meant for (`assign_to`) and the review it follows (`prior`); the scheduler gives it to that agent, or to a fresh
one, who is told so, if that agent cannot be reused.

A mixin of `Orchestrator` (orchestrator.py); see orch_common.py for why.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from . import prompts
from .db import dumps
from .orch_common import OPEN_TASK, OrchestrationError, excerpt, quoted, task_data
from .store import TERMINAL_TASK

if TYPE_CHECKING:
    from .app import App

READ_AND_RUN = ("Verify by reading and running: inspect the referenced artifacts in the shared workspace yourself, and run "
                "what can be run. You cannot change the work: your commands run in a sandbox of their own where /workspace "
                "is read-only (write to /scratch), and the tools that write files, create sandboxes or deploy are refused "
                "for your role. Put what should change in your findings.")


class ReviewsMixin:
    app: "App"

    # ================================================================== starting a round
    def _start_reviews(self, t: dict, result: str) -> dict:
        """The author handed in a task that has reviewers: put the result out for review."""
        data = task_data(t)
        again = data.pop("rereview", None)      # set when the last round sent the task back to its author
        row = self.store.set_task(t["id"], status="review", result=result, data=dumps(data))
        if again:
            for item in again:
                extra = {k: item[k] for k in ("prior", "missed") if item.get(k)}
                if item.get("agent"):
                    extra["assign_to"] = item["agent"]
                self._create_review(row, item["role"], extra)
        else:
            for role in json.loads(t["reviewers"]):
                self._create_review(row, role, {})
        return row

    def _create_review(self, t: dict, role: str, extra: dict) -> dict:
        return self.store.create_task(t["thread_id"], f"{prompts.role_label(role)} review of {t['key']}: {t['title']}",
                                      mission_id=t["mission_id"], kind="review", role=role, status="ready",
                                      review_of=t["id"], created_by="system", key=f"{t['key']}.r{t['attempt']}.{role}",
                                      data={"attempt": t["attempt"], **extra})

    def _reviews_of(self, target: dict) -> list[dict]:
        """The review tasks of the target's current attempt."""
        return [r for r in self.db.all("SELECT * FROM tasks WHERE review_of=? ORDER BY created_at, rowid", target["id"])
                if task_data(r).get("attempt") == target["attempt"]]

    def _last_objections(self, target: dict) -> str:
        """The findings of the reviewers who objected in the target's last round, for whoever has to decide."""
        rows = [r for r in self._reviews_of(target) if r["status"] == "done" and task_data(r).get("verdict", "approve") != "approve"]
        return "\n\n".join(f"### {prompts.role_label(r['role'])}\n{r['result']}" for r in rows) or "(no findings were recorded)"

    # ================================================================== what a reviewer is told
    def _review_assignment(self, m: dict, t: dict, data: dict) -> str:
        """The first message of a fresh reviewer: a first-round review, or one standing in for an earlier reviewer."""
        target = self.store.task_row(t["review_of"])
        author = self.store.agent_row(target["assignee_agent_id"])["name"] if target["assignee_agent_id"] else "unknown"
        data["reviewed_attempt"] = target["attempt"]
        extra = task_data(t)
        parts = [f"# Mission: {m['title']}\n\n{m['brief']}",
                 f"# Your task ({t['key']}): {t['title']}\n\nYou are reviewing the result of task {target['key']} "
                 f"\"{target['title']}\", produced by {author} (attempt {target['attempt']}).\n\n"
                 f"## The task that was assigned\n{target['description'] or '(no further description)'}\n\n"
                 f"## The result under review\n{target['result'] or '(empty result)'}"]
        prior = self.db.one("SELECT * FROM tasks WHERE id=?", extra["prior"]) if extra.get("prior") else None
        if prior:
            parts.append(f"## Findings from the round before\nThis result is a revision. {extra.get('instead_of') or 'The reviewer'} "
                         f"raised the findings below on attempt {task_data(prior).get('attempt')}, and is not available to look "
                         "again, so you are reviewing in its place with fresh eyes. Judge first whether these findings were "
                         "addressed; raise something of your own only if it would stop the result meeting the brief.\n\n"
                         f"{quoted(prior['result'])}")
        elif extra.get("missed"):
            parts.append("An earlier review by your role could not be completed, so yours is the first look this role has "
                         "had at the task. Other reviewers have asked for changes since; judge the result as it stands now.")
        parts.append(f"{READ_AND_RUN} Finish with `submit_review`.")
        parts.append(self._whom_to_ask(m))
        return "\n\n".join(parts)

    def _review_request(self, m: dict, t: dict, reviewer: dict) -> str:
        """What a reviewer is sent when the work it objected to comes back revised. It already has the brief, the
        task and its own reasoning in context, so it is given only what is new."""
        target = self.store.task_row(t["review_of"])
        author = self.store.agent_row(target["assignee_agent_id"])["name"] if target["assignee_agent_id"] else "The author"
        prior = self.db.one("SELECT * FROM tasks WHERE id=?", task_data(t).get("prior") or "") or {}
        return (f"# Review again ({t['key']}): task {target['key']} \"{target['title']}\", attempt {target['attempt']}\n\n"
                f"{author} has revised the result you reviewed and handed it in again. It is the same task, and you keep "
                "what you learned the first time.\n\n"
                f"## Your earlier findings (attempt {task_data(prior).get('attempt', target['attempt'] - 1)})\n"
                f"{prior.get('result') or '(not on record; see your own earlier turn)'}\n\n"
                f"## The revised result\n{target['result'] or '(empty result)'}\n\n"
                "Judge whether each of your findings was addressed: look at the artifacts again and run what can be run "
                "(as before, you read and run and cannot change the work). Raise something new only if the revision "
                "itself introduced it: whatever else you might add now was already there when you let it pass. Finish "
                "with `submit_review`: `approve` if your findings were dealt with, `revise` with what still stands.")

    # ================================================================== verdicts
    def submit_review(self, agent: dict, verdict: str, findings: str) -> dict:
        rt = self._own_task(agent, "review")
        if verdict not in ("approve", "revise", "reject"):
            raise OrchestrationError("verdict must be approve, revise or reject")
        if rt["kind"] == "acceptance":
            return self._inspection_verdict(agent, rt, verdict, findings)
        data = {**task_data(rt), "verdict": verdict}
        row = self.store.set_task(rt["id"], status="done", result=f"**Verdict: {verdict}**\n\n{findings}", data=dumps(data))
        # A verdict is not the end of a reviewer's work: it may be shown the revision. It is asked for its legacy
        # when the task it judged is finally settled (`_ask_reviewers`).
        if verdict == "reject":
            self._rejected(row, agent)
        else:
            self._resolve_reviews(rt["review_of"])
        return self.store.task_obj(row)

    def _rejected(self, review: dict, reviewer: dict) -> None:
        """A reviewer judged the approach itself wrong. That is not something a revision by the same author on the
        same lines can fix, so the task fails here and now and goes back to whoever plans the work."""
        target = self.store.task_row(review["review_of"])
        if target["status"] != "review":
            return                                    # already settled by something else
        m = self.store.mission_row(target["mission_id"])
        for other in self.db.all(f"SELECT * FROM tasks WHERE review_of=? AND id != ? AND {OPEN_TASK}", target["id"], review["id"]):
            self.store.set_task(other["id"], status="cancelled")
            if other["assignee_agent_id"]:
                self.app.runtime.interrupt(other["assignee_agent_id"])
        label = prompts.role_label(review["role"])
        data = {**task_data(target), "rejected_by": review["id"]}
        data.pop("rereview", None)
        result = (f"{target['result'] or '(empty result)'}\n\n---\n\n## Rejected in review\n{reviewer['name']} ({label}) judged "
                  "the approach itself to be wrong, so this task was closed as failed instead of being sent back for "
                  f"revision.\n\n{quoted(review['result'])}")
        failed = self.store.set_task(target["id"], status="failed", result=result, data=dumps(data))
        self._work_settled(m, failed, f"Task {target['key']} \"{target['title']}\" ({target['role']}) was REJECTED in review by "
                                      f"{reviewer['name']} ({label}) and is closed as FAILED (attempt {target['attempt']}). The "
                                      "reviewer judged the approach itself wrong, so the result was not sent back to its "
                                      f"author.\n\n{review['result']}\n\nRe-plan it: file a replacement task that takes a "
                                      "different approach (a fresh agent is usually the right choice here), or cancel what "
                                      "depended on it. Reopening it as it was will only repeat the result.")
        self._settled(failed, f"task {target['key']} was rejected in review and closed as failed")
        self.schedule(target["mission_id"])

    def _resolve_reviews(self, target_id: str) -> None:
        """Once every reviewer of the current attempt has finished, settle the reviewed task."""
        target = self.store.task_row(target_id)
        m = self.store.mission_row(target["mission_id"])
        if target["status"] != "review":
            return
        reviews = self._reviews_of(target)
        if any(r["status"] not in TERMINAL_TASK for r in reviews):
            return                                    # other reviewers are still working
        verdicts = [(r, task_data(r).get("verdict", "approve")) for r in reviews if r["status"] == "done"]
        objections = [(r, v) for r, v in verdicts if v != "approve"]
        summary = "\n\n".join(f"### {prompts.role_label(r['role'])}\n{r['result']}" for r, _ in verdicts)
        missing = [r for r in reviews if r["status"] != "done"]
        gap = (f" Note: {len(missing)} of {len(reviews)} requested reviews could not be completed "
               f"({', '.join(r['role'] for r in missing)}).") if missing else ""
        paths = self.app.workspaces.land(target) if not objections else []
        if paths:
            # Approved, but somebody else's work on the same lines landed first. The author resolves that; the reviewers
            # have had their say, so the result is not sent round again.
            self.store.set_task(target["id"], status="running", data=dumps({**task_data(target), "merge_only": True}))
            self.store.push(target["assignee_agent_id"], "merge_conflict",
                            f"Your result for task {target['key']} passed review, but other work was merged into the workspace meanwhile "
                            f"and these files conflict: {', '.join(paths[:20])}.\n\nCall `complete_task`: it brings the other side into "
                            "your copy and tells you what to resolve. Change nothing else, then call it again.", sender="workspace",
                            data={"task_id": target["id"]})
            self._notify_director(m, f"Task {target['key']} \"{target['title']}\" passed review but conflicts with work merged meanwhile "
                                     f"({', '.join(paths[:8])}). Its author is resolving that; the resolution itself is not reviewed.", target)
        elif not objections:
            done = self.store.set_task(target["id"], status="done")
            outcome = "is done and passed review" if verdicts else "is done, but NO review could be completed"
            self._work_settled(m, done, f"Task {target['key']} \"{target['title']}\" ({target['role']}) {outcome} "
                                        f"(attempt {target['attempt']}).{gap}\n\nResult:\n{excerpt(target['result'], 3000)}")
            self._settled(done)
        elif target["attempt"] < self.store.limits(self.store.owner_of(target["thread_id"]))["max_review_rounds"]:
            # Back to the author. Remember who has to look again: the objectors, each as the same agent, and any
            # role whose review never produced a verdict. Reviewers who approved are not asked again.
            again = [{"role": r["role"], "prior": r["id"], "agent": r["assignee_agent_id"]} for r, _ in objections]
            again += [{"role": r["role"], "missed": True} for r in missing]
            data = {**task_data(target), "rereview": again}
            self.store.set_task(target["id"], status="running", attempt=target["attempt"] + 1, data=dumps(data))
            feedback = "\n\n".join(f"### {prompts.role_label(r['role'])}\n{r['result']}" for r, _ in objections)
            self.store.push(target["assignee_agent_id"], "review_feedback",
                            f"Your result for task {target['key']} was reviewed and needs changes.\n\n{feedback}\n\n"
                            "Address each point, then call `complete_task` again with the updated result. The reviewers "
                            "who raised these points will look at the revision, at whether they were addressed.",
                            sender="reviewers", data={"task_id": target["id"]})
        else:
            tdata = {**task_data(target), "review_unresolved": True}
            if not self.is_solo(m):
                self.store.set_task(target["id"], status="disputed", data=dumps(tdata))
                self._notify_director(m, f"Task {target['key']} \"{target['title']}\" used all {target['attempt']} review rounds and "
                                         "reviewers still object, so it is DISPUTED, not done. Nothing that depends on it starts "
                                         "until you decide with `update_task`: status 'accept' (with a note saying why the "
                                         "objections do not matter), 'reopen' (with a note), or 'cancelled'; or file a "
                                         f"replacement with `plan_tasks` and `replaces`.{gap}\n\n{summary}\n\nLatest result:\n"
                                         f"{excerpt(target['result'], 2500)}", target)
                self.schedule(target["mission_id"])
                return
            done = self.store.set_task(target["id"], status="done", data=dumps(tdata))
            self._work_settled(m, done, f"Task {target['key']} \"{target['title']}\" used all {target['attempt']} review rounds and "
                                        f"reviewers still object. It is marked done with UNRESOLVED review findings; decide whether "
                                        f"to accept, re-plan, or caveat it in the report.{gap}\n\n{summary}\n\nLatest result:\n{excerpt(target['result'], 2500)}")
            self._settled(done)
        self.schedule(target["mission_id"])

    def _ask_reviewers(self, target: dict) -> None:
        """A work task has finally settled, as done or failed: ask everyone who judged it what to pass on. Each is
        asked once for the task, however many rounds it reviewed and whatever its verdicts were, and not before:
        until now any of them might have been shown a revision. What counts is a verdict delivered, in any round, so
        a reviewer whose later review was cancelled or could not be completed is still asked, and one that never
        delivered a verdict is not. Called for every settlement of a work task (`Orchestrator._work_settled`); a task
        that is cancelled earns no request, here as for its author, and if it is reopened and settles later, everyone
        who judged it on the way is asked then."""
        outcome = "done" if target["status"] == "done" else "closed as failed"
        for holder in dict.fromkeys(r["assignee_agent_id"] for r in self.db.all(
                "SELECT assignee_agent_id FROM tasks WHERE review_of=? AND kind='review' AND status='done' "
                "AND assignee_agent_id IS NOT NULL ORDER BY created_at, rowid", target["id"])):
            self.app.lineage.ask_legacy(holder, f"task {target['key']} \"{target['title']}\", which you reviewed, is {outcome}",
                                        subject=f"review:{target['id']}")

    def _settled(self, task: dict, why: str | None = None) -> None:
        """A reviewed task has reached its end: its author's work is finally settled, so ask it for its legacy."""
        if task["assignee_agent_id"]:
            self.app.lineage.ask_legacy(task["assignee_agent_id"], why or f"task {task['key']} is done and through review",
                                        subject=task["id"])
