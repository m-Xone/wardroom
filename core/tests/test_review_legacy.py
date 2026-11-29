"""When the agents that judge work are asked for their legacy: a reviewer once, when the task it reviewed is
finally settled, whatever number of rounds it took part in and however the task settled; an inspector once, when
its mission ends. Never after a mere verdict, and never never. Driven without the runtime."""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402
from wardroom.feed import Feed  # noqa: E402

from helpers_lineage import call, state  # noqa: E402
from helpers_roles import agent, assignee, briefed_crew, finish, hand_in, inspect, items, plan, review, reviewed, solo, spec, task  # noqa: E402
from test_pipeline import make_app  # noqa: E402
from test_succession import hand_over  # noqa: E402


def asked(app: App, *agent_ids: str) -> list[int]:
    return [len(items(app, a, "legacy")) for a in agent_ids]


def under_review(app: App, c: dict, reviewers: tuple = ("reviewer", "challenger"), key: str = "doc") -> tuple[str, str, dict]:
    """A task with reviewers, handed in once. Returns (task id, its author, {role: the round-1 reviewer})."""
    doc, writer = reviewed(app, c, key, reviewers=reviewers)
    app.orch.complete_task(agent(app, writer), "draft 1")
    return doc, writer, {role: assignee(app, c["mid"], f"{key}.r1.{role}")["id"] for role in reviewers}


def director(app: App, c: dict) -> dict:
    return agent(app, c["director"])


def test_reviewers_are_asked_once_when_the_task_settles_not_after_each_verdict(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    doc, writer, r = under_review(app, c)
    review(app, c, "doc.r1.challenger", "approve")
    assert asked(app, r["challenger"]) == [0]                      # approved, but the other reviewer is still out
    review(app, c, "doc.r1.reviewer", "revise")
    assert asked(app, r["reviewer"], r["challenger"]) == [0, 0]    # sent back: the objector will look again, and the
    app.orch.complete_task(agent(app, writer), "draft 2")          # approver's task is not settled either
    assert task(app, c["mid"], "doc.r2.reviewer")["assignee_agent_id"] == r["reviewer"]
    assert asked(app, r["reviewer"], r["challenger"]) == [0, 0]
    time.sleep(0.03)
    review(app, c, "doc.r2.reviewer", "approve")
    assert task(app, c["mid"], "doc")["status"] == "done"
    assert asked(app, r["reviewer"], r["challenger"], writer) == [1, 1, 1]      # two rounds or one: once each
    body = items(app, r["reviewer"], "legacy")[0]["body"]
    assert 'task doc "Task doc", which you reviewed, is done' in body and "`bequeath` once" in body
    assert state(app, r["reviewer"])["legacy_asked"] == f"review:{doc}" and state(app, r["reviewer"])["legacy_requests"] == 1

    # In the feed its one legacy sits under the last verdict it gave.
    time.sleep(0.03)
    lesson = {"action": "add", "scope": "family", "title": "Check only what you raised", "content": "A second round is not a second review."}
    assert call(app, r["reviewer"], "bequeath", lessons=[lesson])[0]["recorded"]
    posts = Feed(app).page(thread_id=c["tid"], types=["legacy"])["posts"]
    assert [(p["author"]["agent_id"], p["reply_to"]) for p in posts] == [(r["reviewer"], task(app, c["mid"], "doc.r2.reviewer")["id"])]

    # One round, every reviewer approving: still at the settlement, not at the verdict.
    two, author, r2 = under_review(app, c, key="two")
    review(app, c, "two.r1.reviewer", "approve")
    assert asked(app, r2["reviewer"]) == [0]
    review(app, c, "two.r1.challenger", "approve")
    assert asked(app, r2["reviewer"], r2["challenger"]) == [1, 1]
    # With legacies switched off nobody is asked, at any point.
    app.apply_global_settings({"limits": {"legacy_reflection": 0}})
    _, _, r3 = under_review(app, c, ("reviewer",), key="three")
    review(app, c, "three.r1.reviewer", "approve")
    assert asked(app, r3["reviewer"]) == [0] and task(app, c["mid"], "three")["status"] == "done"


def test_settled_by_the_bound_on_rounds_or_by_a_rejection(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"max_review_rounds": 2}})
    c = briefed_crew(app)
    doc, writer, r = under_review(app, c, ("reviewer",))
    review(app, c, "doc.r1.reviewer", "revise")
    app.orch.complete_task(agent(app, writer), "draft 2")
    assert asked(app, r["reviewer"]) == [0]
    review(app, c, "doc.r2.reviewer", "revise")                    # the rounds run out: disputed, so not settled yet
    assert task(app, c["mid"], "doc")["status"] == "disputed" and asked(app, r["reviewer"], writer) == [0, 0]
    app.orch.update_task(agent(app, c["director"]), "doc", status="accept", note="the point is cosmetic")
    assert task(app, c["mid"], "doc")["status"] == "done" and asked(app, r["reviewer"], writer) == [1, 1]

    # A rejection in the second round: the rejecter, the reviewer whose second look was cut short by it, and the
    # reviewer who had approved in the first round are each asked once. One that never gave a verdict is not.
    app.apply_global_settings({"limits": {"max_review_rounds": 3}})
    two, author, r = under_review(app, c, ("reviewer", "challenger", "fact_checker"), key="two")
    review(app, c, "two.r1.reviewer", "revise")
    review(app, c, "two.r1.challenger", "approve")
    review(app, c, "two.r1.fact_checker", "revise")
    app.orch.complete_task(agent(app, author), "draft 2")
    assert asked(app, *r.values()) == [0, 0, 0]
    review(app, c, "two.r2.reviewer", "reject", "the approach is wrong")
    assert task(app, c["mid"], "two")["status"] == "failed" and task(app, c["mid"], "two.r2.fact_checker")["status"] == "cancelled"
    assert asked(app, *r.values(), author) == [1, 1, 1, 1]
    assert 'which you reviewed, is closed as failed' in items(app, r["fact_checker"], "legacy")[0]["body"]
    three, _, r = under_review(app, c, key="three")
    review(app, c, "three.r1.reviewer", "reject")                  # in round one, with the challenger still out
    assert asked(app, r["reviewer"], r["challenger"]) == [1, 0]    # the challenger's review was cancelled, verdict-less


def test_settled_because_the_author_failed_or_a_review_never_came(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    doc, writer, r = under_review(app, c)
    review(app, c, "doc.r1.reviewer", "revise")
    review(app, c, "doc.r1.challenger", "approve")
    assert asked(app, *r.values()) == [0, 0]
    app.orch.abandon_task(agent(app, writer), "the model refused")              # the author cannot revise: the task fails
    assert task(app, c["mid"], "doc")["status"] == "failed" and asked(app, *r.values()) == [1, 1]

    # A review that is abandoned lets the task settle on the others: those who gave a verdict are asked.
    two, _, r = under_review(app, c, key="two")
    review(app, c, "two.r1.reviewer", "approve")
    assert asked(app, r["reviewer"]) == [0]
    app.orch.abandon_task(agent(app, r["challenger"]), "could not review")
    assert task(app, c["mid"], "two")["status"] == "done" and asked(app, r["reviewer"], r["challenger"]) == [1, 0]
    # An objector whose own second look is abandoned had still judged the work: asked, once.
    three, author, r = under_review(app, c, ("reviewer",), key="three")
    review(app, c, "three.r1.reviewer", "revise")
    app.orch.complete_task(agent(app, author), "draft 2")
    app.orch.abandon_task(agent(app, r["reviewer"]), "refused the second time")
    assert task(app, c["mid"], "three")["status"] == "done" and asked(app, r["reviewer"]) == [1]
    # The same when the director calls the last review off.
    four, _, r = under_review(app, c, key="four")
    review(app, c, "four.r1.reviewer", "approve")
    app.orch.update_task(director(app, c), "four.r1.challenger", status="cancelled")
    assert task(app, c["mid"], "four")["status"] == "done" and asked(app, r["reviewer"], r["challenger"]) == [1, 0]
    # A reviewer's request is never put off the way an author's is when more work is queued for it: nothing would
    # come back to ask it later. Even holding some other open task (which the system never arranges), it is asked.
    five, _, r = under_review(app, c, ("reviewer",), key="five")
    app.db.update("tasks", c["task"], assignee_agent_id=r["reviewer"])
    review(app, c, "five.r1.reviewer", "approve")
    assert asked(app, r["reviewer"]) == [1] and not state(app, r["reviewer"]).get("legacy_deferred")


def test_cancelled_work_earns_no_request_and_reopened_work_asks_everyone_once(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    doc, writer, r = under_review(app, c, ("reviewer",))
    old = r["reviewer"]
    review(app, c, "doc.r1.reviewer", "revise")
    app.orch.update_task(director(app, c), "doc", status="cancelled")           # called off while back with its author
    assert asked(app, old, writer) == [0, 0]                       # cancelled work: nobody is asked, as for everyone
    app.orch.update_task(director(app, c), "doc", status="reopen", note="after all")
    app.orch.complete_task(agent(app, writer), "draft, again")
    new = assignee(app, c["mid"], "doc.r3.reviewer")["id"]         # reopened work is reviewed afresh
    assert new != old and asked(app, old, new) == [0, 0]
    review(app, c, "doc.r3.reviewer", "approve")
    assert task(app, c["mid"], "doc")["status"] == "done"
    assert asked(app, old, new, writer) == [1, 1, 1]               # everyone who judged it on the way, now that it is settled

    # A finished task reopened by the director: its first reviewer was asked when it first settled, and is not
    # asked again; the reviewer of the new round is asked when it settles again.
    app.orch.update_task(director(app, c), "doc", status="reopen", note="one more section")
    app.orch.complete_task(agent(app, writer), "draft with a section")
    newest = assignee(app, c["mid"], "doc.r4.reviewer")["id"]
    assert asked(app, old, new, newest) == [1, 1, 0]
    review(app, c, "doc.r4.reviewer", "approve")
    assert asked(app, old, new, newest, writer) == [1, 1, 1, 1]

    # A mission that ends with a task still under review cancels it: no request for that review.
    two, _, r = under_review(app, c, ("reviewer",), key="two")
    review(app, c, "two.r1.reviewer", "revise")
    app.apply_global_settings({"limits": {"acceptance": 0}})
    assert hand_in(app, c, abandon_open_tasks=True)["status"] == "done"
    assert task(app, c["mid"], "two")["status"] == "cancelled" and asked(app, r["reviewer"]) == [0]


def test_a_reviewer_that_was_succeeded_or_reviews_a_solo_order(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    doc, writer, r = under_review(app, c, ("reviewer",))
    heir = hand_over(app, r["reviewer"])["id"]                     # the reviewer hands its seat over mid-review
    review(app, c, "doc.r1.reviewer", "revise")
    app.orch.complete_task(agent(app, writer), "draft 2")
    review(app, c, "doc.r2.reviewer", "approve")
    assert asked(app, heir, r["reviewer"]) == [1, 0]               # whoever holds the seat, once; the retired agent never

    s = solo(app, "writer", reviewers=["reviewer"])
    app.orch.complete_task(agent(app, s["worker"]), "draft 1")
    reviewer = review(app, s, "solo.r1.reviewer", "revise")
    assert asked(app, reviewer) == [0]
    app.orch.complete_task(agent(app, s["worker"]), "draft 2")
    review(app, s, "solo.r2.reviewer", "approve")
    assert app.store.mission_obj(s["mid"])["status"] == "done" and asked(app, reviewer, s["worker"]) == [1, 1]
    # A review-role agent given a task of its own to do is asked like any author, when that task settles.
    plan(app, c, spec("audit", "reviewer"))
    auditor = assignee(app, c["mid"], "audit")["id"]
    app.orch.complete_task(agent(app, auditor), "audited")
    assert asked(app, auditor) == [1] and state(app, auditor)["legacy_asked"] == task(app, c["mid"], "audit")["id"]


def ready(app: App, title: str) -> dict:
    c = briefed_crew(app, title=title)
    finish(app, c)
    hand_in(app, c)
    return c


def test_an_inspector_is_asked_once_when_its_mission_ends(tmp_path):
    app = make_app(tmp_path)
    c = ready(app, "Accepted")
    first = inspect(app, c, 1, "revise", "not yet")
    assert asked(app, first) == [0]                                # sent back: the mission is not over
    hand_in(app, c)
    assert asked(app, first) == [0]
    second = inspect(app, c, 2, "approve", "now it is")
    assert app.store.mission_obj(c["mid"])["status"] == "done" and asked(app, first, second, c["director"]) == [1, 1, 1]
    assert 'the mission "Accepted mission", which you checked, has been delivered' in items(app, first, "legacy")[0]["body"]
    assert state(app, first)["legacy_asked"] == f"mission:{c['mid']}"

    c = ready(app, "Forced")                                       # two send-backs, then delivered unaccepted
    first = inspect(app, c, 1, "revise", "no")
    hand_in(app, c)
    second = inspect(app, c, 2, "revise", "still no")
    assert asked(app, first, second) == [0, 0]
    assert hand_in(app, c)["status"] == "done" and asked(app, first, second) == [1, 1]

    c = ready(app, "Unchecked")                                    # the second check cannot be carried out
    first = inspect(app, c, 1, "revise", "no")
    hand_in(app, c)
    second = assignee(app, c["mid"], "accept.2")["id"]
    app.orch.abandon_task(agent(app, second), "the model refused")
    assert app.store.mission_obj(c["mid"])["status"] == "done" and asked(app, first, second) == [1, 0]      # no verdict, no request

    c = ready(app, "Failed")                                       # the mission fails after a check sent it back
    first = inspect(app, c, 1, "revise", "no")
    hand_in(app, c)
    pending = assignee(app, c["mid"], "accept.2")["id"]
    app.orch.fail_mission(c["mid"], "the director's model declined")
    assert asked(app, first, pending) == [1, 0] and "which you checked, failed" in items(app, first, "legacy")[0]["body"]
    app.orch.fail_mission(c["mid"], "again")
    assert asked(app, first) == [1]

    c = ready(app, "Cancelled")                                    # cancelled work earns no request, as for everyone
    first = inspect(app, c, 1, "revise", "no")
    app.orch.cancel_mission(c["mid"], by="user")
    assert asked(app, first, c["director"]) == [0, 0]
