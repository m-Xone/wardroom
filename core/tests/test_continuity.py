"""Continuity: follow-up work goes to the agent that did the original (`assign_to`), waits while that agent is
busy, and never gets mixed up with the task the agent finished before. Driven without the runtime."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402
from wardroom.orch_common import OrchestrationError  # noqa: E402
from wardroom.timeline import mission_timeline  # noqa: E402

from helpers_lineage import crew  # noqa: E402
from helpers_roles import (BRIEF, agent, assignee, briefed_crew, call, items, last, plan, quiet, review, reviewed,  # noqa: E402
                           spec, task)
from test_holds import inbox  # noqa: E402
from test_pipeline import make_app  # noqa: E402
from test_succession import hand_over  # noqa: E402


def director(app: App, c: dict) -> dict:
    return agent(app, c["director"])


def count(app: App, table: str, c: dict) -> int:
    return app.db.val(f"SELECT COUNT(*) FROM {table} WHERE mission_id=?", c["mid"])


def test_assign_to_is_checked_when_the_plan_is_filed(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)                                  # Director, Engineer 1 (on w0)
    crew(app, tid=c["tid"], title="Other")                 # the same thread's other mission: Director 2, Engineer 2
    plan(app, c, spec("doc", "writer"))                    # Writer 1, on this mission
    tasks, agents = count(app, "tasks", c), count(app, "agents", c)
    refusals = [
        (spec("x", assign_to="Engineer 9"), "there is no agent of that name"),                        # unknown
        (spec("x", assign_to="Engineer 2"), "Engineer 2 is not on this mission"),                     # another mission
        (spec("x", assign_to="Writer 1"), "Writer 1 has the role 'writer' and this task is for role 'engineer'"),
        (spec("x", assign_to="Director"), "Director has the role 'director'"),
        (spec("x", "reviewer", assign_to="Engineer 1"), "always a fresh agent"),                      # independence
        (spec("x", "fact_checker", assign_to="Engineer 1"), "always a fresh agent"),
        (spec("x", assign_to=7), "must be the name of an agent"),
    ]
    for bad, why in refusals:
        with pytest.raises(OrchestrationError, match=why) as refused:
            plan(app, c, spec("fine"), bad)                # a good task in the same call is not filed either
        assert "task 'x'" in str(refused.value)
    with pytest.raises(OrchestrationError, match="Agents of role 'engineer' on this mission: Engineer 1"):
        plan(app, c, spec("x", assign_to="nobody"))
    with pytest.raises(OrchestrationError, match="staffed only by the system"):      # an inspector can be neither planned
        plan(app, c, spec("x", "inspector", assign_to="Engineer 1"))                 # nor continued
    assert (count(app, "tasks", c), count(app, "agents", c)) == (tasks, agents)

    # By exact name, in any case, or by id; an empty value means a fresh agent.
    for n, name in enumerate(("Engineer 1", "engineer 1", c["worker"])):
        assert plan(app, c, spec(f"ok{n}", assign_to=name))[0]["assign_to"] == c["worker"]
    assert plan(app, c, spec("fresh", "writer", assign_to="  "))[0]["assign_to"] is None


def test_follow_up_work_goes_to_the_agent_that_did_the_original(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    worker = c["worker"]
    app.orch.complete_task(agent(app, worker), "RESULT-W0")
    agents = count(app, "agents", c)
    created = plan(app, c, spec("fix", assign_to="Engineer 1", depends_on=["w0"], reviewers=["reviewer"]), spec("other"))
    fix = task(app, c["mid"], "fix")
    assert (fix["status"], fix["assignee_agent_id"], created[0]["assign_to"]) == ("running", worker, worker)
    assert (agent(app, worker)["task_id"], agent(app, worker)["status"]) == (fix["id"], "queued")
    assert count(app, "agents", c) == agents + 1                   # one fresh agent, for the task that named nobody

    item = last(app, worker, "task_assignment")
    body = item["body"]
    for expected in ("# A further task for you (fix): Task fix\n\nDESCRIPTION-OF-fix", "# Results of the tasks yours depends on",
                     "## w0: Work 0 (engineer)\nRESULT-W0", "You keep the context of your earlier work on this mission (w0)",
                     "Your result will be reviewed by: reviewer.", "The director is Director. Finish with `complete_task`."):
        assert expected in body, expected
    assert BRIEF not in body and "# Mission:" not in body          # the brief is not repeated to an agent that has it
    assert json.loads(item["data"]) == {"task_id": fix["id"], "mission_id": c["mid"], "continues": True} and item["sender"] == "Director"
    fresh = last(app, assignee(app, c["mid"], "other")["id"], "task_assignment")["body"]
    assert BRIEF in fresh and "# Mission:" in fresh and "keep the context" not in fresh

    # Through the tool, the director is told whom each task is for and that a busy agent's task waits.
    out, err = call(app, c["director"], "plan_tasks", tasks=[spec("more", assign_to="Engineer 1")])
    assert not err and out["created"] == [{"key": "more", "status": "ready", "role": "engineer", "for": "Engineer 1"}]
    assert "starts when that agent's current task is settled" in out["note"]
    assert task(app, c["mid"], "more")["assignee_agent_id"] is None and agent(app, worker)["task_id"] == fix["id"]


def test_a_follow_up_waits_for_a_busy_agent_and_takes_no_place_under_the_cap(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"max_agents_per_mission": 2}})
    c = briefed_crew(app)
    worker = c["worker"]                                           # busy with w0
    plan(app, c, spec("f1", assign_to="Engineer 1"), spec("f2", assign_to="Engineer 1"), spec("fresh"))
    status = lambda: {t["key"]: (t["status"], t["assignee_agent_id"] == worker) for t in app.db.all(
        "SELECT key, status, assignee_agent_id FROM tasks WHERE mission_id=? ORDER BY created_at, rowid", c["mid"])}
    # Both follow-ups wait, ready and unassigned; the fresh task behind them is staffed, because a waiting task
    # counts nothing toward the cap of two (w0 + fresh).
    assert status() == {"w0": ("running", True), "f1": ("ready", False), "f2": ("ready", False), "fresh": ("running", False)}
    assert agent(app, worker)["task_id"] == c["task"] and not items(app, worker, "task_assignment")
    plan(app, c, spec("fresh2"))
    assert status()["fresh2"] == ("ready", False)                  # the cap itself still holds for running work

    app.orch.complete_task(agent(app, worker), "w0 done")          # the scheduler picks the follow-up up at once
    assert status() == {"w0": ("done", True), "f1": ("running", True), "f2": ("ready", False), "fresh": ("running", False),
                        "fresh2": ("ready", False)}                # f1 now takes a place under the cap; f2 waits its turn
    assert agent(app, worker)["task_id"] == task(app, c["mid"], "f1")["id"] and len(items(app, worker, "task_assignment")) == 1
    app.orch.complete_task(assignee(app, c["mid"], "fresh"), "fresh done")
    assert status()["f2"] == ("ready", False) and status()["fresh2"][0] == "running"       # one task at a time per agent
    app.orch.complete_task(agent(app, worker), "f1 done")
    assert status()["f2"] == ("running", True) and agent(app, worker)["task_id"] == task(app, c["mid"], "f2")["id"]
    assert not items(app, worker, "legacy")                        # more was queued for it each time, so it is not asked yet
    app.orch.complete_task(agent(app, worker), "f2 done")
    assert len(items(app, worker, "legacy")) == 1 and "task f2 is done" in last(app, worker, "legacy")["body"]


def test_a_follow_up_whose_moment_was_missed_is_picked_up_by_the_watchdog(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    plan(app, c, spec("f1", assign_to="Engineer 1"))
    app.db.update("tasks", c["task"], status="done", result="settled behind the scheduler's back")
    assert task(app, c["mid"], "f1")["status"] == "ready"
    quiet(app, c)
    app.orch.watchdog()
    assert (task(app, c["mid"], "f1")["status"], task(app, c["mid"], "f1")["assignee_agent_id"]) == ("running", c["worker"])
    assert not inbox(app, c["director"], "nudge") and app.store.mission_obj(c["mid"])["hold"] is None


def test_an_agent_that_takes_a_second_task_keeps_it_apart_from_its_first(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    t1, worker = reviewed(app, c, "t1", role="engineer")           # Engineer 2; reviewed
    app.orch.complete_task(agent(app, worker), "RESULT-T1")
    first_reviewer = review(app, c, "t1.r1.reviewer", "approve")
    assert task(app, c["mid"], "t1")["status"] == "done" and len(items(app, worker, "legacy")) == 1

    plan(app, c, spec("t2", assign_to=agent(app, worker)["name"], reviewers=["reviewer"], depends_on=["t1"]))
    t2 = task(app, c["mid"], "t2")["id"]
    assert agent(app, worker)["task_id"] == t2 and task(app, c["mid"], "t2")["status"] == "running"
    unchanged = lambda: (task(app, c["mid"], "t1")["status"], task(app, c["mid"], "t1")["result"], task(app, c["mid"], "t1")["attempt"])
    assert unchanged() == ("done", "RESULT-T1", 1)

    app.orch.complete_task(agent(app, worker), "RESULT-T2")        # what it hands in now is T2, and only T2
    assert (task(app, c["mid"], "t2")["status"], task(app, c["mid"], "t2")["result"]) == ("review", "RESULT-T2")
    assert unchanged() == ("done", "RESULT-T1", 1) and app.runtime._rest_status(agent(app, worker)) == "waiting"
    with pytest.raises(OrchestrationError, match="your task t2 is review"):
        app.orch.complete_task(agent(app, worker), "again")
    assert assignee(app, c["mid"], "t2.r1.reviewer")["id"] != first_reviewer       # a new task: a fresh reviewer

    # The finished task cannot be reopened under the open one, and editing it does not release the agent.
    with pytest.raises(OrchestrationError, match="is working on task t2 now") as refused:
        app.orch.update_task(director(app, c), "t1", status="reopen", note="one more thing")
    assert 'assign_to "Engineer 2"' in str(refused.value) and unchanged() == ("done", "RESULT-T1", 1)
    assert agent(app, worker)["task_id"] == t2 and not items(app, worker, "review_feedback")
    app.db.update("agents", worker, status="waiting")
    app.orch.update_task(director(app, c), "t1", title="T1, renamed")
    assert agent(app, worker)["status"] == "waiting"

    review(app, c, "t2.r1.reviewer", "revise", "FIX-T2")           # feedback is about T2 and goes to the same agent
    feedback = last(app, worker, "review_feedback")
    assert "task t2" in feedback["body"] and "FIX-T2" in feedback["body"] and json.loads(feedback["data"]) == {"task_id": t2}
    assert (task(app, c["mid"], "t2")["status"], task(app, c["mid"], "t2")["attempt"]) == ("running", 2)
    assert unchanged() == ("done", "RESULT-T1", 1) and app.orch._owns_open_work(agent(app, worker))

    app.orch.abandon_task(agent(app, worker), "could not go on")   # a failure now fails T2, not T1
    assert task(app, c["mid"], "t2")["status"] == "failed" and unchanged() == ("done", "RESULT-T1", 1)
    assert 'Task t2 "Task t2" (engineer) FAILED' in last(app, c["director"], "task_update")["body"]
    assert not app.orch._owns_open_work(agent(app, worker)) and app.runtime._rest_status(agent(app, worker)) == "idle"
    asked = items(app, worker, "legacy")
    assert len(asked) == 2 and "task t2 was closed as failed" in asked[1]["body"]        # once for each task it settled

    lane = next(x for x in mission_timeline(app, c["mid"])["lanes"] if x["agent_id"] == worker)
    assert [t["key"] for t in lane["tasks"]] == ["t1", "t2"] and lane["task"] == "Task t2"

    # With T2 settled, T1 can be reopened: it is the agent's task again, and its next review round starts afresh.
    app.orch.update_task(director(app, c), "t1", status="reopen", note="one more thing")
    assert agent(app, worker)["task_id"] == t1 and task(app, c["mid"], "t1")["attempt"] == 2
    assert "reopened your task t1" in last(app, worker, "review_feedback")["body"]
    app.orch.complete_task(agent(app, worker), "RESULT-T1, extended")
    assert task(app, c["mid"], "t1")["status"] == "review" and task(app, c["mid"], "t2")["status"] == "failed"
    assert assignee(app, c["mid"], "t1.r2.reviewer")["id"] not in (first_reviewer, assignee(app, c["mid"], "t2.r1.reviewer")["id"])
    review(app, c, "t1.r2.reviewer", "approve")
    assert task(app, c["mid"], "t1")["status"] == "done" and len(items(app, worker, "legacy")) == 2      # t1 was asked about before


def test_a_follow_up_follows_the_seat_through_a_succession(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    old = c["worker"]
    plan(app, c, spec("f1", assign_to="Engineer 1"))               # queued behind w0
    heir = hand_over(app, old)                                     # Engineer 1 retires mid-task; Engineer 1 II holds w0
    f1 = task(app, c["mid"], "f1")
    assert (f1["status"], f1["assignee_agent_id"]) == ("ready", None)
    assert [t["key"] for t in app.orch.queued_for(heir["id"])] == ["f1"] and app.orch.queued_for(old) == []
    text, err = call(app, old, "complete_task", result="still here")      # the retired agent can hand nothing in
    assert err and "You have retired" in text and task(app, c["mid"], "w0")["status"] == "running"
    with pytest.raises(OrchestrationError, match="is not assigned to you any more"):     # nor behind the tools' back:
        app.orch.complete_task(agent(app, old), "still here")                           # the task is its heir's now
    app.orch.abandon_task(agent(app, old), "gave up")
    assert task(app, c["mid"], "w0")["status"] == "running" and task(app, c["mid"], "w0")["assignee_agent_id"] == heir["id"]
    app.orch.complete_task(agent(app, heir["id"]), "RESULT-W0")
    f1 = task(app, c["mid"], "f1")
    assert (f1["status"], f1["assignee_agent_id"], agent(app, heir["id"])["task_id"]) == ("running", heir["id"], f1["id"])
    assert "# A further task for you (f1)" in last(app, heir["id"], "task_assignment")["body"]
    assert not items(app, heir["id"], "legacy") and not items(app, old, "task_assignment")

    # A plan that still names the retired agent reaches whoever holds its seat.
    assert plan(app, c, spec("f2", assign_to="Engineer 1"))[0]["assign_to"] == heir["id"]
    third = hand_over(app, heir["id"])                             # and again, with f1 running and f2 queued
    app.orch.complete_task(agent(app, third["id"]), "RESULT-F1")
    assert task(app, c["mid"], "f2")["assignee_agent_id"] == third["id"] and agent(app, third["id"])["task_id"] == task(app, c["mid"], "f2")["id"]
