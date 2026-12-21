"""Acceptance when things go wrong or are switched off: an inspector that cannot do its job never strands the
mission, a pending inspection is never parked as a stall, and the check can be turned off without hiding what an
earlier check found."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import orchestrator  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.llm import LLMError, LLMResult  # noqa: E402
from wardroom.orch_common import OrchestrationError  # noqa: E402
from wardroom.db import LOCAL  # noqa: E402

from helpers_roles import (REPORT, acceptance_states, agent, assignee, briefed_crew, finish, hand_in, inspect, items,  # noqa: E402
                           last, mission, patrol, quiet, task)
from test_holds import hold, inbox, spend  # noqa: E402
from test_pipeline import make_app  # noqa: E402

F1 = "FINDING-ONE: the table is printed in feet, and the brief asks for metres."


def pending(app: App) -> tuple[dict, dict]:
    """A crew whose report is with its first inspector. Returns (crew, the inspector's row)."""
    c = briefed_crew(app)
    finish(app, c)
    hand_in(app, c)
    return c, assignee(app, c["mid"], "accept.1")


@pytest.mark.parametrize("how", ["api_error", "refusal", "crash"])
def test_an_inspector_that_cannot_run_does_not_strand_the_mission(tmp_path, how):
    app = make_app(tmp_path)
    c, inspector = pending(app)
    if how == "api_error":
        app.runtime._model_failed(inspector, LLMError("bad_request", "The API rejected the request: boom"))
    elif how == "refusal":
        app.runtime._refused(inspector, LLMResult([], "refusal", {}, "m", {"category": "test"}))
    else:
        app.runtime._give_up_task(inspector["id"], "boom: a handler crashed")
    m = mission(app, c["mid"])
    assert (m["status"], m["acceptance"]["state"], m["acceptance"]["round"]) == ("done", "unavailable", 1)
    assert m["report"].startswith(REPORT) and "## Independent check not carried out" in m["report"]
    assert ("boom" in m["report"]) or ("declined to continue" in m["report"])                # and why
    assert "## Independent check\n" not in m["report"] and "Not independently accepted" not in m["report"]
    assert task(app, c["mid"], "accept.1")["status"] == "failed"
    told = items(app, c["lead"], "mission_report")
    assert len(told) == 1 and "could not be carried out" in told[0]["body"]
    assert len(items(app, c["director"], "legacy")) == 1 and not items(app, inspector["id"], "legacy")
    assert acceptance_states(app, c["mid"]) == [None, "pending", "unavailable"]


def test_a_failed_second_check_does_not_hide_what_the_first_one_found(tmp_path):
    app = make_app(tmp_path)
    c, _ = pending(app)
    inspect(app, c, 1, "revise", F1)
    hand_in(app, c)
    app.orch.abandon_task(assignee(app, c["mid"], "accept.2"), "the model refused")
    report = mission(app, c["mid"])["report"]
    assert mission(app, c["mid"])["acceptance"] == {"state": "unavailable", "round": 2, "findings": F1}
    assert "## Independent check not carried out" in report and "the model refused" in report
    assert "## Not independently accepted" in report and report.endswith(f"> {F1}")


def test_a_silent_inspector_is_prompted_and_then_the_report_is_delivered_unchecked(tmp_path):
    app = make_app(tmp_path)
    c, inspector = pending(app)
    quiet(app, c)
    patrol(app, c, orchestrator.MAX_NUDGES)                        # the inspector holds the open work, so it is prompted
    nudges = inbox(app, inspector["id"], "nudge")
    assert len(nudges) == orchestrator.MAX_NUDGES and "`submit_review`" in nudges[0]["body"] and "complete_task" not in nudges[0]["body"]
    assert not inbox(app, c["director"], "nudge") and hold(app, {"id": c["mid"]}) is None
    assert mission(app, c["mid"])["status"] == "running" and mission(app, c["mid"])["acceptance"]["state"] == "pending"
    patrol(app, c, 1)                                              # prompts changed nothing: deliver, and say so
    m = mission(app, c["mid"])
    assert (m["status"], m["acceptance"]["state"]) == ("done", "unavailable")
    assert "did not deliver a verdict" in m["report"] and f"prompted {orchestrator.MAX_NUDGES} times" in m["report"]
    # At no point was the mission parked as stalled, and nobody but the inspector was prompted.
    assert not inbox(app, c["director"], "nudge") and not inbox(app, c["lead"], "mission_hold")
    assert not app.db.val("SELECT COUNT(*) FROM events WHERE type='mission.updated' AND data LIKE '%\"reason\":\"stalled\"%'")
    assert len(items(app, c["lead"], "mission_report")) == 1


def test_a_check_nobody_was_staffed_for_is_picked_up_by_the_watchdog(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    finish(app, c)
    real, app.orch.schedule = app.orch.schedule, lambda mission_id: None      # staffing fails at the moment of hand-in
    hand_in(app, c)
    app.orch.schedule = real
    assert (task(app, c["mid"], "accept.1")["status"], task(app, c["mid"], "accept.1")["assignee_agent_id"]) == ("ready", None)
    quiet(app, c)
    app.orch.watchdog()
    assert task(app, c["mid"], "accept.1")["status"] == "running" and assignee(app, c["mid"], "accept.1")["role"] == "inspector"
    assert mission(app, c["mid"])["status"] == "running" and hold(app, {"id": c["mid"]}) is None


def test_a_paused_or_errored_inspector_holds_the_mission_like_any_agent(tmp_path):
    app = make_app(tmp_path)
    c, inspector = pending(app)
    # A missing credential stops every agent and is the user's to fix: the check waits, it is not written off.
    app.runtime._model_failed(inspector, LLMError("auth", "No usable Claude credentials."))
    quiet(app, c)
    patrol(app, c, 4)
    m = mission(app, c["mid"])
    assert (m["status"], m["hold"]["reason"], m["acceptance"]["state"]) == ("running", "error", "pending")
    assert task(app, c["mid"], "accept.1")["status"] == "running" and not items(app, c["lead"], "mission_report")
    app.runtime.resume_errors()
    assert agent(app, inspector["id"])["status"] == "queued"
    app.orch.watchdog()
    assert hold(app, {"id": c["mid"]}) is None                     # someone is working again
    inspect(app, c, 1, "approve", "fine")
    assert mission(app, c["mid"])["status"] == "done"

    # A stop from the user stands: the inspector is neither prompted nor replaced.
    c2, inspector2 = pending(app)
    app.runtime.turns[inspector2["id"]] = None
    app.runtime.user_stop(inspector2["id"])
    del app.runtime.turns[inspector2["id"]]
    quiet(app, c2)
    patrol(app, c2, 8)
    m = mission(app, c2["mid"])
    assert (m["status"], m["hold"]["reason"], m["acceptance"]["state"]) == ("running", "paused", "pending")
    assert not inbox(app, inspector2["id"], "nudge") and "Inspector" in m["hold"]["detail"]


def test_a_budget_hold_delays_the_check_and_raising_it_starts_it(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"mission_budget_usd": 20}})
    c = briefed_crew(app)
    finish(app, c)
    spend(app, c["worker"], 25)                                    # over the $20 budget: nothing new is staffed
    assert hold(app, {"id": c["mid"]})["reason"] == "budget"
    hand_in(app, c)                                                # (a call that was already in flight when the pause began)
    assert (task(app, c["mid"], "accept.1")["status"], task(app, c["mid"], "accept.1")["assignee_agent_id"]) == ("ready", None)
    quiet(app, c)
    patrol(app, c, 6)
    m = mission(app, c["mid"])
    assert (m["status"], m["hold"]["reason"], m["acceptance"]["state"]) == ("running", "budget", "pending")
    assert not app.db.val("SELECT COUNT(*) FROM agents WHERE mission_id=? AND role='inspector'", c["mid"])
    app.orch.set_budget(c["mid"], 50)
    assert assignee(app, c["mid"], "accept.1")["role"] == "inspector" and mission(app, c["mid"])["hold"] is None


def test_switched_off_the_report_is_delivered_at_once(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"acceptance": 0}})
    assert app.store.limits(LOCAL)["acceptance"] == 0
    c = briefed_crew(app)
    finish(app, c)
    out = hand_in(app, c)
    assert (out["status"], out["report"], out["acceptance"]) == ("done", REPORT, None)       # exactly as before acceptance existed
    assert last(app, c["lead"], "mission_report")["body"] == f"Mission \"Crew mission\" finished.\n\n{REPORT}"
    assert not app.db.val("SELECT COUNT(*) FROM agents WHERE role='inspector'") and len(items(app, c["director"], "legacy")) == 1
    assert not app.db.val("SELECT COUNT(*) FROM tasks WHERE kind='acceptance'")
    with pytest.raises(OrchestrationError, match="open task"):     # the open-task rule does not depend on acceptance
        hand_in(app, briefed_crew(app, title="Open"))

    # Switched off after a check had sent the mission back: delivered without another, and the findings go with it.
    app.apply_global_settings({"limits": {"acceptance": 1}})
    c2, _ = pending(app)
    inspect(app, c2, 1, "revise", F1)
    app.apply_global_settings({"limits": {"acceptance": 0}})
    out = hand_in(app, c2)
    assert (out["status"], out["acceptance"]) == ("done", {"state": "skipped", "round": 1, "findings": F1})
    assert "## Not independently accepted" in out["report"] and out["report"].endswith(f"> {F1}") and "inspected 1 time;" in out["report"]
    assert app.db.val("SELECT COUNT(*) FROM tasks WHERE mission_id=? AND kind='acceptance'", c2["mid"]) == 1
    assert app.apply_global_settings({"limits": {"acceptance": 7}}) is None and app.store.limits(LOCAL)["acceptance"] == 1     # clamped to 0 | 1


def test_cancelled_and_failed_missions_have_no_check(tmp_path):
    app = make_app(tmp_path)
    c, inspector = pending(app)
    app.orch.cancel_mission(c["mid"], by="user")
    m = mission(app, c["mid"])
    assert (m["status"], m["acceptance"], m["report"]) == ("cancelled", None, None)           # a pending check never happened
    assert task(app, c["mid"], "accept.1")["status"] == "cancelled" and not items(app, c["lead"], "mission_report")
    with pytest.raises(OrchestrationError, match="is cancelled"):
        app.orch.submit_review(agent(app, inspector["id"]), "approve", "too late")
    assert mission(app, c["mid"])["status"] == "cancelled"

    f, inspector = pending(app)
    app.orch.fail_mission(f["mid"], "the director's model declined")
    m = mission(app, f["mid"])
    assert (m["status"], m["acceptance"], m["report"]) == ("failed", None, "the director's model declined")
    app.orch.abandon_task(agent(app, inspector["id"]), "and then the inspector failed too")   # nothing left to complete
    assert mission(app, f["mid"])["status"] == "failed" and len(items(app, f["lead"], "mission_report")) == 1

    # A mission that fails after a check sent it back keeps the record of that check.
    s, _ = pending(app)
    inspect(app, s, 1, "revise", F1)
    app.orch.fail_mission(s["mid"], "gave up")
    assert mission(app, s["mid"])["acceptance"] == {"state": "sent_back", "round": 1, "findings": F1}


def test_a_verdict_for_a_check_the_mission_has_moved_past_changes_nothing(tmp_path):
    app = make_app(tmp_path)
    c, inspector = pending(app)
    # However it came about, the mission is no longer waiting on this check: its record says the work was sent back.
    app.store.patch_mission_data(c["mid"], acceptance={"state": "sent_back", "round": 1, "findings": F1, "unresolved": True})
    app.orch.submit_review(agent(app, inspector["id"]), "approve", "a late approval")
    m = mission(app, c["mid"])
    assert (m["status"], m["report"], m["acceptance"]["state"]) == ("running", None, "sent_back")
    assert not items(app, c["lead"], "mission_report") and task(app, c["mid"], "accept.1")["status"] == "done"
    # Nor does a verdict from an earlier round count for a later one.
    hand_in(app, c)
    app.db.update("tasks", task(app, c["mid"], "accept.1")["id"], status="running")
    app.orch.submit_review(agent(app, inspector["id"]), "approve", "the first inspector, again")
    assert mission(app, c["mid"])["status"] == "running" and mission(app, c["mid"])["acceptance"] == {"state": "pending", "round": 2, "findings": F1}
    inspect(app, c, 2, "approve", "the second inspector")
    assert mission(app, c["mid"])["status"] == "done" and "> the second inspector" in mission(app, c["mid"])["report"]
