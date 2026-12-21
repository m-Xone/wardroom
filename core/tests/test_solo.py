"""Solo orders: one specialist, no director. Everything that used to assume a director (assignment, the bus,
budgets, the watchdog, cancellation, succession, the timeline) must work without one. No runtime, no model."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import orchestrator  # noqa: E402
from wardroom.llm import LLMError  # noqa: E402
from wardroom.orch_common import OrchestrationError  # noqa: E402
from wardroom.timeline import mission_timeline  # noqa: E402

from helpers_roles import BRIEF, agent, assignee, briefed_crew, call, items, last, mission, patrol, quiet, review, solo, task  # noqa: E402
from test_holds import hold, inbox, spend  # noqa: E402
from test_pipeline import make_app  # noqa: E402
from test_succession import hand_over  # noqa: E402


def test_a_solo_order_is_dispatched_to_one_specialist_with_no_director(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"mission_budget_usd": 20}})
    thread = app.store.create_thread("Solo")
    tid, lead = thread["id"], thread["lead_agent_id"]
    out, err = call(app, lead, "submit_work_order", title="Fix the importer", brief=BRIEF, mode="solo", role="engineer",
                    done_when="DONE-WHEN-3C: the importer reads the sample file.")
    assert not err and (out["status"], out["mode"]) == ("queued", "solo")
    assert "One specialist (Engineer) takes it, with no director, and reports to you" in out["note"]
    m = mission(app, out["mission_id"])
    assert (m["mode"], m["role"], m["director_agent_id"], m["done_when"]) == ("solo", "engineer", None, "DONE-WHEN-3C: the importer reads the sample file.")
    assert not app.db.val("SELECT COUNT(*) FROM tasks WHERE mission_id=?", m["id"])          # nothing exists until it is dispatched

    app.orch.tick()
    m = mission(app, m["id"])
    assert (m["status"], m["director_agent_id"], m["acceptance"], bool(m["started_at"])) == ("running", None, None, True)
    rows = app.db.all("SELECT * FROM tasks WHERE mission_id=?", m["id"])
    assert len(rows) == 1 and (rows[0]["key"], rows[0]["kind"], rows[0]["role"], rows[0]["status"]) == ("solo", "work", "engineer", "running")
    assert rows[0]["description"] == BRIEF and rows[0]["title"] == "Fix the importer"
    crew = app.db.all("SELECT * FROM agents WHERE mission_id=?", m["id"])
    assert [(a["name"], a["role"], a["task_id"]) for a in crew] == [("Engineer 1", "engineer", rows[0]["id"])]   # no director anywhere
    item = last(app, crew[0]["id"], "task_assignment")
    body = item["body"]
    for expected in ("# Work order: Fix the importer", "## Done when\nDONE-WHEN-3C", "on your own, for the lead agent",
                     "There is no director and no crew", "Questions go to `lead`", "Finish with `complete_task`", "$20.00"):
        assert expected in body, expected
    assert body.count(BRIEF) == 1 and item["sender"] == "lead" and "The director is" not in body
    notice = app.db.one("SELECT content, meta FROM messages WHERE thread_id=? AND role='notice'", tid)
    assert notice["content"] == "Mission started: Fix the importer" and '"mode":"solo"' in notice["meta"]

    # What a solo order may and may not ask for.
    for kwargs, why in (({"mode": "solo"}, "needs `role`"), ({"mode": "solo", "role": "planner"}, "Use `architect` instead"),
                        ({"mode": "solo", "role": "creator"}, "`designer`"), ({"mode": "solo", "role": "reviewer"}, "is a review role"),
                        ({"mode": "solo", "role": "inspector"}, "staffed only by the system"), ({"mode": "solo", "role": "director"}, "unknown role"),
                        ({"mode": "solo", "role": "engineer", "reviewers": ["inspector"]}, "staffed only by the system"),
                        ({"mode": "solo", "role": "engineer", "reviewers": ["engineer"]}, "is not a review role"),
                        ({"mode": "crew", "role": "engineer"}, "belong to a solo order"), ({"mode": "squad"}, "must be one of")):
        text, err = call(app, lead, "submit_work_order", title="T", brief="B", **kwargs)
        assert err and why in str(text), (kwargs, text)
    assert app.db.val("SELECT COUNT(*) FROM missions WHERE thread_id=?", tid) == 1


def test_solo_orders_queue_under_the_same_mission_limit_as_crews(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"max_concurrent_missions": 1}})
    first = solo(app, title="First")
    second = solo(app, title="Second", start=False)
    app.orch.tick()
    assert mission(app, second["mid"])["status"] == "queued" and not app.db.val("SELECT COUNT(*) FROM agents WHERE mission_id=?", second["mid"])
    app.orch.complete_task(agent(app, first["worker"]), "done")
    app.orch.tick()
    assert mission(app, second["mid"])["status"] == "running" and assignee(app, second["mid"], "solo")["role"] == "engineer"


def test_the_task_result_is_the_report_and_a_failure_fails_the_mission(tmp_path):
    app = make_app(tmp_path)
    s = solo(app, "analyst")
    out, err = call(app, s["worker"], "complete_task", result="RESULT-8T: the median is 42.")
    assert not err and out == {"task": "solo", "status": "done", "note": "Recorded. The lead has been notified."}
    m = mission(app, s["mid"])
    assert (m["status"], m["report"], m["acceptance"], bool(m["finished_at"])) == ("done", "RESULT-8T: the median is 42.", None, True)
    report = items(app, s["lead"], "mission_report")
    assert len(report) == 1 and report[0]["sender"] == "Analyst 1" and '"status":"done"' in report[0]["data"]
    assert report[0]["body"] == "Solo order \"Solo order\" finished. Analyst 1 (Analyst) reports:\n\nRESULT-8T: the median is 42."
    assert not app.db.val("SELECT COUNT(*) FROM agents WHERE role IN ('inspector','director')")       # no acceptance check, no director
    assert len(items(app, s["worker"], "legacy")) == 1 and agent(app, s["worker"])["status"] == "queued"
    assert [n["content"] for n in app.db.all("SELECT content FROM messages WHERE thread_id=? AND role='notice' ORDER BY seq", s["tid"])] == \
        ["Mission started: Solo order", "Mission done: Solo order"]

    f = solo(app, title="Fails")
    app.orch.complete_task(agent(app, f["worker"]), "REASON-2B: the sample file is missing.", "failed")
    m = mission(app, f["mid"])
    assert (m["status"], m["report"]) == ("failed", "REASON-2B: the sample file is missing.")
    told = last(app, f["lead"], "mission_report")["body"]
    assert "Solo order \"Fails\" failed" in told and "REASON-2B" in told and "resubmit it with `submit_work_order` as a crew" in told
    assert len(items(app, f["worker"], "legacy")) == 1

    e = solo(app, title="Errors")                                  # a specialist the API will not run: failed, not stranded
    app.runtime._model_failed(agent(app, e["worker"]), LLMError("bad_request", "The API rejected the request: boom"))
    assert mission(app, e["mid"])["status"] == "failed" and "boom" in last(app, e["lead"], "mission_report")["body"]
    for agent_id, name in ((s["worker"], "complete_mission"), (s["worker"], "plan_tasks"), (s["worker"], "update_task")):
        args = {"report": "r"} if name == "complete_mission" else {"tasks": [{"title": "t", "role": "engineer"}]} if name == "plan_tasks" else {"task": "solo"}
        assert call(app, agent_id, name, **args)[1] is True         # there is no director's work for a specialist to do


def test_reviews_of_a_solo_order_converge_like_any_others(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"max_review_rounds": 2}})
    s = solo(app, "writer", reviewers=["reviewer"])
    assert "Your result will be reviewed by: reviewer." in last(app, s["worker"], "task_assignment")["body"]
    app.orch.complete_task(agent(app, s["worker"]), "draft 1")
    assert mission(app, s["mid"])["status"] == "running" and not items(app, s["lead"], "mission_report")
    body = last(app, assignee(app, s["mid"], "solo.r1.reviewer")["id"], "task_assignment")["body"]
    assert "This is a solo order: there is no director. Questions go to `lead`." in body and "The director is" not in body
    reviewer = review(app, s, "solo.r1.reviewer", "revise", "REVIEW-FINDING-1")
    app.orch.complete_task(agent(app, s["worker"]), "draft 2")
    assert review(app, s, "solo.r2.reviewer", "approve") == reviewer                   # the same reviewer looked again
    m = mission(app, s["mid"])
    assert (m["status"], m["report"]) == ("done", "draft 2") and len(items(app, s["worker"], "legacy")) == 1

    u = solo(app, "writer", title="Unresolved", reviewers=["reviewer"])               # the rounds run out with an objection standing
    for n in (1, 2):
        app.orch.complete_task(agent(app, u["worker"]), f"draft {n}")
        review(app, u, f"solo.r{n}.reviewer", "revise", f"STILL-WRONG-{n}")
    m = mission(app, u["mid"])
    assert m["status"] == "done" and m["report"].startswith("## Unresolved review findings") and m["report"].endswith("draft 2")
    assert "STILL-WRONG-2" in m["report"] and "STILL-WRONG-1" not in m["report"]
    assert m["report"] in last(app, u["lead"], "mission_report")["body"]

    r = solo(app, "writer", title="Rejected", reviewers=["reviewer", "challenger"])
    app.orch.complete_task(agent(app, r["worker"]), "draft")
    review(app, r, "solo.r1.challenger", "reject", "WRONG-APPROACH")
    m = mission(app, r["mid"])
    assert m["status"] == "failed" and "WRONG-APPROACH" in m["report"] and task(app, r["mid"], "solo.r1.reviewer")["status"] == "cancelled"
    assert "resubmit it" in last(app, r["lead"], "mission_report")["body"]


def test_a_message_to_the_director_reaches_the_lead(tmp_path):
    app = make_app(tmp_path)
    s = solo(app)
    out, err = call(app, s["worker"], "send_message", to="director", body="QUESTION-5M: which port?")
    assert not err and out["delivered_to"] == ["Lead"] and "there is no director" in out["note"] and "delivered to the lead" in out["note"]
    assert last(app, s["lead"], "message")["body"] == "QUESTION-5M: which port?"
    said = app.db.one("SELECT to_addr, to_name, mission_id FROM bus WHERE thread_id=? ORDER BY rowid DESC", s["tid"])
    assert (said["to_addr"], said["to_name"], said["mission_id"]) == ("lead", "Lead", s["mid"])
    quiet(app, s)
    patrol(app, s, 6)                                              # an unanswered question to the lead: waiting, not stalled
    assert hold(app, {"id": s["mid"]})["reason"] == "waiting" and "QUESTION-5M" in hold(app, {"id": s["mid"]})["detail"]
    assert not inbox(app, s["worker"], "nudge")
    # From the lead, `director` means whoever is doing the order.
    out, err = call(app, s["lead"], "send_message", to="director", body="Port 8443.", mission_id=s["mid"])
    assert not err and out["delivered_to"] == ["Engineer 1"] and "no director" in out["note"]
    assert last(app, s["worker"], "message")["body"] == "Port 8443."
    assert call(app, s["worker"], "send_message", to="all", body="anyone?")[1] is True      # nobody but itself on this mission
    c = briefed_crew(app)                                          # in a crew, `director` is still the director
    out, _ = call(app, c["worker"], "send_message", to="director", body="hello")
    assert out["delivered_to"] == ["Director"] and "note" not in out


def test_the_budget_warning_goes_to_the_specialist_and_the_pause_works_as_ever(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"mission_budget_usd": 20}})
    s = solo(app)
    spend(app, s["worker"], 17)                                    # 85% of $20
    warned = inbox(app, s["worker"], "notice")
    assert len(warned) == 1 and warned[0]["wake"] == 0 and "has used $17" in warned[0]["body"]
    spend(app, s["worker"], 5)
    assert hold(app, {"id": s["mid"]})["reason"] == "budget" and app.orch.spending_hold(agent(app, s["worker"])) == "budget"
    assert "Only the user can raise the budget" in last(app, s["lead"], "mission_hold")["body"]
    quiet(app, s)
    patrol(app, s, 5)
    assert hold(app, {"id": s["mid"]})["reason"] == "budget" and not inbox(app, s["worker"], "nudge")
    obj = app.orch.set_budget(s["mid"], 40)
    assert obj["hold"] is None and app.orch.spending_hold(agent(app, s["worker"])) is None
    resumed = last(app, s["worker"], "notice")
    assert "raised this mission's budget" in resumed["body"] and resumed["wake"] == 1 and agent(app, s["worker"])["status"] == "queued"


def test_the_watchdog_prompts_the_specialist_then_tells_the_lead(tmp_path):
    app = make_app(tmp_path)
    s = solo(app)
    quiet(app, s)
    patrol(app, s, orchestrator.MAX_NUDGES)
    assert len(inbox(app, s["worker"], "nudge")) == orchestrator.MAX_NUDGES and hold(app, {"id": s["mid"]}) is None
    patrol(app, s, 4)                                              # no director to prompt next: parked, and the lead told once
    assert hold(app, {"id": s["mid"]})["reason"] == "stalled" and mission(app, s["mid"])["status"] == "running"
    told = inbox(app, s["lead"], "mission_hold")
    assert len(told) == 1 and "Solo order \"Solo order\" has gone quiet" in told[0]["body"] and "Engineer 1" in told[0]["body"]
    assert "Nothing was cancelled" in told[0]["body"] and len(inbox(app, s["worker"], "nudge")) == orchestrator.MAX_NUDGES
    assert task(app, s["mid"], "solo")["status"] == "running"
    app.orch.complete_task(agent(app, s["worker"]), "done after all")       # and it can still finish
    assert mission(app, s["mid"])["status"] == "done"


def test_cancellation_succession_and_the_timeline_need_no_director(tmp_path):
    app = make_app(tmp_path)
    s = solo(app)
    old = s["worker"]
    heir = hand_over(app, old)                                     # the specialist grows old and hands its seat over
    assert task(app, s["mid"], "solo")["assignee_agent_id"] == heir["id"] and app.orch._steward(app.store.mission_row(s["mid"])) == heir["id"]
    inherited = last(app, heir["id"], "inheritance")["body"]
    assert "# Work order: Solo order" in inherited and "on your own, for the lead agent" in inherited and "it is yours to finish" in inherited
    lanes = mission_timeline(app, s["mid"])["lanes"]
    assert [(x["name"], x["role"]) for x in lanes] == [("Engineer 1", "engineer"), ("Engineer 1 II", "engineer")]
    app.orch.complete_task(agent(app, heir["id"]), "RESULT from the heir")
    assert mission(app, s["mid"])["status"] == "done" and last(app, s["lead"], "mission_report")["sender"] == "Engineer 1 II"

    x = solo(app, title="Called off")
    with pytest.raises(OrchestrationError, match="only the mission's director"):
        app.orch.complete_mission(agent(app, x["worker"]), "report")
    assert app.orch.cancel_mission(x["mid"], by="user")["status"] == "cancelled"
    assert task(app, x["mid"], "solo")["status"] == "cancelled" and not items(app, x["lead"], "mission_report")
    assert not items(app, x["worker"], "legacy")
    app.orch.fail_mission(x["mid"], "too late")                    # closed is closed
    assert mission(app, x["mid"])["status"] == "cancelled"
