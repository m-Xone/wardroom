"""Review rounds that converge: the reviewers who objected look again themselves, approvals stand, a rejection
fails the task instead of bouncing it, and the bound on rounds still ends the loop. Driven without the runtime."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402
from wardroom.orch_common import OrchestrationError  # noqa: E402

from helpers_roles import BRIEF, agent, assignee, briefed_crew, items, last, plan, review, reviewed, spec, task  # noqa: E402
from test_pipeline import make_app  # noqa: E402
from test_succession import hand_over  # noqa: E402


def reviews(app: App, c: dict, key: str = "doc") -> dict[str, str]:
    """{review task key: status} for every review of task `key`."""
    return {r["key"]: r["status"] for r in app.db.all("SELECT key, status FROM tasks WHERE review_of=? ORDER BY created_at, rowid",
                                                      task(app, c["mid"], key)["id"])}


def agents(app: App, c: dict) -> int:
    return app.db.val("SELECT COUNT(*) FROM agents WHERE mission_id=?", c["mid"])


def test_the_reviewers_who_objected_look_again_themselves_and_approvals_stand(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    doc, writer = reviewed(app, c, reviewers=("reviewer", "challenger", "fact_checker"))
    app.orch.complete_task(agent(app, writer), "FIRST-DRAFT")
    first = {role: assignee(app, c["mid"], f"doc.r1.{role}") for role in ("reviewer", "challenger", "fact_checker")}
    assert len({a["id"] for a in first.values()}) == 3 and all(a["turns"] == 0 for a in first.values())    # round 1: one fresh agent each
    body = last(app, first["reviewer"]["id"], "task_assignment")["body"]
    assert BRIEF in body and "FIRST-DRAFT" in body and "You cannot change the work" in body and "/workspace is read-only" in body
    review(app, c, "doc.r1.reviewer", "revise", "REVIEWER-SAYS: tighten the conclusion.")
    review(app, c, "doc.r1.challenger", "approve", "CHALLENGER-SAYS: it holds.")
    assert task(app, c["mid"], "doc")["status"] == "review" and not items(app, writer, "review_feedback")   # one is still out
    review(app, c, "doc.r1.fact_checker", "revise", "CHECKER-SAYS: the date is wrong.")
    feedback = last(app, writer, "review_feedback")["body"]
    assert "REVIEWER-SAYS" in feedback and "CHECKER-SAYS" in feedback and "CHALLENGER-SAYS" not in feedback
    assert (task(app, c["mid"], "doc")["status"], task(app, c["mid"], "doc")["attempt"]) == ("running", 2)

    crew_size = agents(app, c)
    app.orch.complete_task(agent(app, writer), "SECOND-DRAFT")
    assert reviews(app, c) == {"doc.r1.reviewer": "done", "doc.r1.challenger": "done", "doc.r1.fact_checker": "done",
                               "doc.r2.reviewer": "running", "doc.r2.fact_checker": "running"}       # no second challenger review
    assert agents(app, c) == crew_size                              # nobody new: the same two agents look again
    for role in ("reviewer", "fact_checker"):
        again = task(app, c["mid"], f"doc.r2.{role}")
        assert again["assignee_agent_id"] == first[role]["id"] and agent(app, first[role]["id"])["task_id"] == again["id"]
        assert len(items(app, first[role]["id"], "task_assignment")) == 1       # the round-1 brief; round 2 is a review_request
    assert not [i for a in first.values() for i in items(app, a["id"], "legacy")]       # nobody's reviewing is over yet
    request = last(app, first["reviewer"]["id"], "review_request")
    for expected in ("# Review again (doc.r2.reviewer): task doc \"Task doc\", attempt 2", "## Your earlier findings (attempt 1)",
                     "REVIEWER-SAYS: tighten the conclusion.", "## The revised result\nSECOND-DRAFT",
                     "Judge whether each of your findings was addressed", "Raise something new only if the revision itself introduced it"):
        assert expected in request["body"], expected
    assert "CHECKER-SAYS" not in request["body"] and BRIEF not in request["body"]        # its own findings; no brief again
    assert json.loads(request["data"])["task_id"] == task(app, c["mid"], "doc.r2.reviewer")["id"]

    review(app, c, "doc.r2.reviewer", "approve", "Addressed.")
    assert task(app, c["mid"], "doc")["status"] == "review"
    review(app, c, "doc.r2.fact_checker", "approve", "Corrected.")
    assert task(app, c["mid"], "doc")["status"] == "done" and len(items(app, writer, "legacy")) == 1
    told = last(app, c["director"], "task_update")["body"]
    assert "is done and passed review (attempt 2)" in told and "SECOND-DRAFT" in told
    # Each reviewer is asked for its legacy once, now that the task is settled: two rounds or one, objector or not.
    assert [len(items(app, a["id"], "legacy")) for a in first.values()] == [1, 1, 1]


def test_reject_fails_the_task_and_hands_it_back_to_the_director(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    doc, writer = reviewed(app, c, reviewers=("reviewer", "challenger"))
    plan(app, c, spec("after", depends_on=["doc"]))
    app.orch.complete_task(agent(app, writer), "THE-DRAFT")
    challenger = assignee(app, c["mid"], "doc.r1.challenger")
    rejecter = review(app, c, "doc.r1.reviewer", "reject", "WRONG-APPROACH: this should not be a document at all.")
    row = task(app, c["mid"], "doc")
    assert (row["status"], row["attempt"]) == ("failed", 1)                  # settled at once, not after the other review
    assert row["result"].startswith("THE-DRAFT") and "## Rejected in review" in row["result"]
    assert "> WRONG-APPROACH: this should not be a document at all." in row["result"] and "Reviewer 1 (Reviewer)" in row["result"]
    assert reviews(app, c) == {"doc.r1.reviewer": "done", "doc.r1.challenger": "cancelled"}
    with pytest.raises(OrchestrationError, match="is cancelled"):            # the other reviewer's verdict is no longer wanted
        app.orch.submit_review(agent(app, challenger["id"]), "approve", "too late")
    assert task(app, c["mid"], "doc")["status"] == "failed"

    # Nothing goes back to the author; the director is told, with the findings, to re-plan.
    assert not items(app, writer, "review_feedback") and agent(app, writer)["task_id"] == doc
    updates = [u["body"] for u in items(app, c["director"], "task_update")]
    told = next(u for u in updates if "REJECTED" in u)
    for expected in ('Task doc "Task doc" (writer) was REJECTED in review by Reviewer 1 (Reviewer) and is closed as FAILED',
                     "WRONG-APPROACH: this should not be a document at all.", "Re-plan it", "doc=failed"):
        assert expected in told, expected
    assert any('Task after "Task after" cannot start: its dependency doc did not complete' in u for u in updates)
    assert len(items(app, writer, "legacy")) == 1 and "rejected in review and closed as failed" in last(app, writer, "legacy")["body"]
    assert len(items(app, rejecter, "legacy")) == 1 and not items(app, challenger["id"], "legacy")      # cancelled work is not asked about
    with pytest.raises(OrchestrationError, match="your task doc is failed"):
        app.orch.complete_task(agent(app, writer), "a revision nobody asked for")


def test_the_bound_on_rounds_still_ends_the_loop(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"max_review_rounds": 2}})
    c = briefed_crew(app)
    doc, writer = reviewed(app, c)
    app.orch.complete_task(agent(app, writer), "draft 1")
    reviewer = review(app, c, "doc.r1.reviewer", "revise", "ROUND-ONE: not yet.")
    app.orch.complete_task(agent(app, writer), "draft 2")
    assert review(app, c, "doc.r2.reviewer", "revise", "ROUND-TWO: still not.") == reviewer      # the same agent throughout
    row = task(app, c["mid"], "doc")
    assert (row["status"], row["attempt"], json.loads(row["data"])["review_unresolved"]) == ("disputed", 2, True)
    told = last(app, c["director"], "task_update")["body"]
    assert "used all 2 review rounds" in told and "DISPUTED" in told and "ROUND-TWO: still not." in told
    assert reviews(app, c) == {"doc.r1.reviewer": "done", "doc.r2.reviewer": "done"}             # and no third round
    assert len(items(app, writer, "review_feedback")) == 1 and len(items(app, writer, "legacy")) == 0      # not settled yet
    with pytest.raises(OrchestrationError):
        app.orch.complete_task(agent(app, writer), "draft 3")

    # The director decides: it reopens the task. That is new work, reviewed afresh, and what was unresolved before
    # is not held against a result that now passes.
    app.orch.update_task(agent(app, c["director"]), "doc", status="reopen", note="take the reviewer's second point")
    assert "review_unresolved" not in json.loads(task(app, c["mid"], "doc")["data"])
    app.orch.complete_task(agent(app, writer), "draft 3")
    assert review(app, c, "doc.r3.reviewer", "approve") != reviewer
    row = task(app, c["mid"], "doc")
    assert (row["status"], row["attempt"]) == ("done", 3) and "review_unresolved" not in json.loads(row["data"])
    assert "is done and passed review (attempt 3)" in last(app, c["director"], "task_update")["body"]

    # A task cancelled while it was back with its author, then reopened, also starts its reviews afresh.
    two, author = reviewed(app, c, "two", reviewers=("reviewer", "challenger"))
    app.orch.complete_task(agent(app, author), "draft")
    objector = review(app, c, "two.r1.reviewer", "revise")
    review(app, c, "two.r1.challenger", "approve")
    app.orch.update_task(agent(app, c["director"]), "two", status="cancelled")
    app.orch.update_task(agent(app, c["director"]), "two", status="reopen", note="after all")
    app.orch.complete_task(agent(app, author), "draft, again")
    assert {k for k in reviews(app, c, "two") if ".r3." in k} == {"two.r3.reviewer", "two.r3.challenger"}     # every role, not the objector alone
    assert assignee(app, c["mid"], "two.r3.reviewer")["id"] != objector


def test_a_reviewer_that_cannot_be_reused_is_replaced_and_its_stand_in_is_told(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    doc, writer = reviewed(app, c, reviewers=("reviewer", "challenger"))
    app.orch.complete_task(agent(app, writer), "draft 1")
    stopped = review(app, c, "doc.r1.reviewer", "revise", "EARLIER-FINDING: cite the source.")
    gone = review(app, c, "doc.r1.challenger", "revise", "EARLIER-ATTACK: the sample is too small.")
    app.db.update("agents", stopped, status="error", error="stopped on an error")
    app.db.run("DELETE FROM agents WHERE id=?", gone)
    app.orch.complete_task(agent(app, writer), "draft 2")
    for role, old, name in (("reviewer", stopped, "Reviewer 1"), ("challenger", gone, "an agent that no longer exists")):
        again = task(app, c["mid"], f"doc.r2.{role}")
        stand_in = agent(app, again["assignee_agent_id"])
        assert again["status"] == "running" and stand_in["id"] != old and stand_in["turns"] == 0 and stand_in["role"] == role
        body = last(app, stand_in["id"], "task_assignment")["body"]
        assert BRIEF in body and "draft 2" in body and "## Findings from the round before" in body
        assert f"{name} raised the findings below on attempt 1, and is not available to look again" in body
        assert "you are reviewing in its place" in body and "Judge first whether these findings were addressed" in body
    assert "> EARLIER-FINDING: cite the source." in last(app, assignee(app, c["mid"], "doc.r2.reviewer")["id"], "task_assignment")["body"]
    assert not items(app, stopped, "review_request")

    # A reviewer that retired is not replaced: its heir holds the seat, and the second round goes to the heir.
    c2 = briefed_crew(app, title="Heir")
    reviewed(app, c2)
    app.orch.complete_task(assignee(app, c2["mid"], "doc"), "draft 1")
    heir = hand_over(app, assignee(app, c2["mid"], "doc.r1.reviewer")["id"])     # retires in the middle of its review
    review(app, c2, "doc.r1.reviewer", "revise", "HEIR-FINDING")
    app.orch.complete_task(assignee(app, c2["mid"], "doc"), "draft 2")
    assert task(app, c2["mid"], "doc.r2.reviewer")["assignee_agent_id"] == heir["id"]
    assert "HEIR-FINDING" in last(app, heir["id"], "review_request")["body"]


def test_a_role_whose_review_never_happened_is_tried_again_with_a_fresh_reviewer(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    doc, writer = reviewed(app, c, reviewers=("reviewer", "challenger"))
    app.orch.complete_task(agent(app, writer), "draft 1")
    failed = assignee(app, c["mid"], "doc.r1.challenger")
    app.orch.abandon_task(failed, "the model refused")             # no verdict from the challenger at all
    reviewer = review(app, c, "doc.r1.reviewer", "revise", "not yet")
    app.orch.complete_task(agent(app, writer), "draft 2")
    assert reviews(app, c) == {"doc.r1.reviewer": "done", "doc.r1.challenger": "failed", "doc.r2.reviewer": "running", "doc.r2.challenger": "running"}
    assert task(app, c["mid"], "doc.r2.reviewer")["assignee_agent_id"] == reviewer
    fresh = assignee(app, c["mid"], "doc.r2.challenger")
    assert fresh["id"] != failed["id"] and "An earlier review by your role could not be completed" in last(app, fresh["id"], "task_assignment")["body"]
    # With no objection in a round, a review that could not be completed does not start another: the gap is reported.
    review(app, c, "doc.r2.reviewer", "approve")
    app.orch.abandon_task(agent(app, fresh["id"]), "refused again")
    assert task(app, c["mid"], "doc")["status"] == "done"
    assert "1 of 2 requested reviews could not be completed (challenger)" in last(app, c["director"], "task_update")["body"]


def test_cancelling_reviews_and_reviewed_tasks_leaves_nothing_hanging(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    director = lambda: agent(app, c["director"])
    doc, writer = reviewed(app, c, reviewers=("reviewer", "challenger"))
    app.orch.complete_task(agent(app, writer), "draft")
    review(app, c, "doc.r1.reviewer", "approve")
    app.orch.update_task(director(), "doc.r1.challenger", status="cancelled")       # the last review out is called off
    assert task(app, c["mid"], "doc")["status"] == "done"                           # the task settles on the reviews it has
    assert "1 of 2 requested reviews could not be completed" in last(app, c["director"], "task_update")["body"]
    with pytest.raises(OrchestrationError, match="only a work task can be reopened"):
        app.orch.update_task(director(), "doc.r1.reviewer", status="reopen")

    two, author = reviewed(app, c, "two")
    app.orch.complete_task(agent(app, author), "draft")
    app.orch.update_task(director(), "two", status="cancelled")                     # a task under review is called off
    assert reviews(app, c, "two") == {"two.r1.reviewer": "cancelled"} and app.orch.open_task_count(c["mid"]) == 1     # only w0 is left

    # A reopened task is new work: every requested role reviews it again, with fresh eyes.
    first_reviewer = assignee(app, c["mid"], "doc.r1.reviewer")["id"]
    app.orch.update_task(director(), "doc", status="reopen", note="add a section")
    app.orch.complete_task(agent(app, writer), "draft with a section")
    assert {k: v for k, v in reviews(app, c).items() if ".r2." in k} == {"doc.r2.reviewer": "running", "doc.r2.challenger": "running"}
    assert assignee(app, c["mid"], "doc.r2.reviewer")["id"] != first_reviewer
