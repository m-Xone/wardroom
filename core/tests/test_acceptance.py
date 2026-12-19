"""Independent acceptance of a mission: the report is checked by an inspector before it is delivered, the check
cannot loop for ever, and a check that failed or never happened cannot be hidden. Driven without the runtime."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402
from wardroom.orch_common import MAX_INSPECTIONS, OrchestrationError  # noqa: E402
from wardroom.db import LOCAL  # noqa: E402

from helpers_roles import (BRIEF, REPORT, acceptance_states, agent, assignee, briefed_crew, call, finish, hand_in,  # noqa: E402
                           inspect, items, last, mission, plan, spec, task)
from test_pipeline import make_app  # noqa: E402

F1 = "FINDING-ONE: the table is printed in feet, and the brief asks for metres."
F2 = "FINDING-TWO: still in feet for dates after 2030."


def ready(app: App, **kw) -> dict:
    """A crew whose one task is done, so that its director can hand the report in."""
    c = briefed_crew(app, **kw)
    finish(app, c)
    return c


def inspectors(app: App, c: dict) -> list[dict]:
    return app.db.all("SELECT * FROM agents WHERE mission_id=? AND role='inspector' ORDER BY created_at, rowid", c["mid"])


def test_the_report_is_held_until_an_inspector_accepts_it(tmp_path):
    app = make_app(tmp_path)
    assert app.store.limits(LOCAL)["acceptance"] == 1 and MAX_INSPECTIONS == 2
    c = ready(app)
    app.store.patch_mission_data(c["mid"], done_when="DONE-WHEN-9Z: the table is in metres.")
    out = hand_in(app, c)
    assert (out["status"], out["report"], out["acceptance"]) == ("running", None, {"state": "pending", "round": 1, "findings": None})
    assert not items(app, c["lead"], "mission_report") and not items(app, c["director"], "legacy")
    check = task(app, c["mid"], "accept.1")
    assert (check["kind"], check["role"], check["status"], check["created_by"]) == ("acceptance", "inspector", "running", "system")
    inspector = assignee(app, c["mid"], "accept.1")
    assert (inspector["name"], inspector["role"], inspector["turns"], inspector["task_id"]) == ("Inspector 1", "inspector", 0, check["id"])
    body = last(app, inspector["id"], "task_assignment")["body"]
    for expected in (f"## The mission brief (verbatim)\n{BRIEF}", "## Done when (the acceptance criteria)\nDONE-WHEN-9Z: the table is in metres.",
                     f"## The report the director proposes to deliver\n{REPORT}", '- w0 (engineer) "Work 0": done',
                     "Verify rather than trust", "run what can be run", "against the brief's definition of done",
                     "check 1 of at most 2", "/workspace is read-only", "`submit_review`"):
        assert expected in body, expected

    # While the check is pending the director cannot hand in again, and the task board is frozen.
    with pytest.raises(OrchestrationError, match="already with an independent inspector"):
        hand_in(app, c)
    for attempt in (lambda: plan(app, c, spec("late")), lambda: app.orch.update_task(agent(app, c["director"]), "w0", status="reopen"),
                    lambda: app.orch.update_task(agent(app, c["director"]), "accept.1", status="cancelled")):
        with pytest.raises(OrchestrationError, match="task board is frozen"):
            attempt()
    assert app.db.val("SELECT COUNT(*) FROM tasks WHERE mission_id=?", c["mid"]) == 2 and task(app, c["mid"], "accept.1")["status"] == "running"

    inspect(app, c, 1, "approve", "CHECKED-OK: ran it for three dates.")
    m = mission(app, c["mid"])
    assert (m["status"], m["acceptance"]) == ("done", {"state": "accepted", "round": 1, "findings": "CHECKED-OK: ran it for three dates."})
    assert m["report"].startswith(REPORT) and "## Independent check" in m["report"] and "Not independently accepted" not in m["report"]
    assert m["report"].endswith("> CHECKED-OK: ran it for three dates.")              # the findings, quoted, close the report
    told = items(app, c["lead"], "mission_report")
    assert len(told) == 1 and told[0]["body"] == f"Mission \"Crew mission\" finished.\n\n{m['report']}"
    assert len(items(app, c["director"], "legacy")) == 1 and "is complete" in last(app, c["director"], "legacy")["body"]
    assert len(items(app, inspector["id"], "legacy")) == 1 and task(app, c["mid"], "accept.1")["status"] == "done"
    assert acceptance_states(app, c["mid"]) == [None, "pending", "accepted"]          # mission.updated fired on each change
    with pytest.raises(OrchestrationError, match="already done"):
        hand_in(app, c)
    with pytest.raises(OrchestrationError):                                           # and the inspector has nothing left to judge
        app.orch.submit_review(agent(app, inspector["id"]), "revise", "second thoughts")
    assert mission(app, c["mid"])["status"] == "done" and len(items(app, c["lead"], "mission_report")) == 1


def test_sent_back_then_accepted(tmp_path):
    app = make_app(tmp_path)
    c = ready(app)
    hand_in(app, c)
    first = inspect(app, c, 1, "reject", F1)                       # an inspector cannot reject a mission: it sends it back
    m = mission(app, c["mid"])
    assert (m["status"], m["report"], m["acceptance"]) == ("running", None, {"state": "sent_back", "round": 1, "findings": F1})
    assert task(app, c["mid"], "accept.1")["result"].startswith("**Verdict: revise**") and not items(app, c["lead"], "mission_report")
    feedback = items(app, c["director"], "acceptance_feedback")
    assert len(feedback) == 1 and feedback[0]["wake"] == 1 and agent(app, c["director"])["status"] == "queued"
    assert F1 in feedback[0]["body"] and "check 1 of at most 2" in feedback[0]["body"] and feedback[0]["sender"] == "Inspector 1"
    assert "A fresh inspector will then check it once more" in feedback[0]["body"] and "nothing has been delivered" in feedback[0]["body"]
    assert not items(app, c["director"], "legacy")

    # The mission continues: the director plans the fix, for the agent who built the thing, and hands in again.
    plan(app, c, spec("fix", assign_to="Engineer 1"))
    assert task(app, c["mid"], "fix")["assignee_agent_id"] == c["worker"]
    app.orch.complete_task(agent(app, c["worker"]), "now in metres")
    assert hand_in(app, c, REPORT + " Fixed.")["acceptance"] == {"state": "pending", "round": 2, "findings": F1}
    second = assignee(app, c["mid"], "accept.2")
    assert second["id"] != first and second["name"] == "Inspector 2"                  # a fresh agent for each check
    body = last(app, second["id"], "task_assignment")["body"]
    assert "## What the check before yours found" in body and f"> {F1}" in body and "check 2 of at most 2" in body
    assert '- fix (engineer) "Task fix": done' in body and f"proposes to deliver\n{REPORT} Fixed." in body
    inspect(app, c, 2, "approve", "CHECKED-AGAIN: metres now.")
    m = mission(app, c["mid"])
    assert (m["status"], m["acceptance"]["state"], m["acceptance"]["round"]) == ("done", "accepted", 2)
    assert m["report"].startswith(REPORT + " Fixed.") and "> CHECKED-AGAIN: metres now." in m["report"]
    assert F1 not in m["report"] and "Not independently accepted" not in m["report"]  # resolved findings are not held against it
    stored = app.store.mission_data(c["mid"])["acceptance"]
    assert (stored["unresolved"], stored["findings"]) == (False, "CHECKED-AGAIN: metres now.") and "report" not in stored
    assert acceptance_states(app, c["mid"]) == [None, "pending", "sent_back", "pending", "accepted"]
    assert len(items(app, c["lead"], "mission_report")) == 1 and len(items(app, c["director"], "legacy")) == 1


def test_two_send_backs_then_the_report_goes_out_marked_as_not_accepted(tmp_path):
    app = make_app(tmp_path)
    c = ready(app)
    hand_in(app, c)
    inspect(app, c, 1, "revise", F1)
    hand_in(app, c)
    inspect(app, c, 2, "revise", F2)
    feedback = last(app, c["director"], "acceptance_feedback")["body"]
    assert F2 in feedback and "That was the last independent check" in feedback and "Not independently accepted" in feedback
    assert mission(app, c["mid"])["acceptance"] == {"state": "sent_back", "round": 2, "findings": F2}

    out = hand_in(app, c, REPORT + " Third time.")                 # no third inspection: it completes here and now
    assert (out["status"], out["acceptance"]) == ("done", {"state": "skipped", "round": 2, "findings": F2})
    report = out["report"]
    assert report.startswith(REPORT + " Third time.") and report.count("## Not independently accepted") == 1
    assert report.index("## Not independently accepted") > report.index("Third time.") and report.endswith(f"> {F2}")
    assert "inspected 2 times" in report and "## Independent check" not in report and F1 not in report      # the LAST findings
    assert last(app, c["lead"], "mission_report")["body"].endswith(f"> {F2}") and len(items(app, c["lead"], "mission_report")) == 1
    # Exactly two inspections ever existed, and nothing is left that could start another.
    assert [i["name"] for i in inspectors(app, c)] == ["Inspector 1", "Inspector 2"]
    assert app.db.val("SELECT COUNT(*) FROM tasks WHERE mission_id=? AND kind='acceptance'", c["mid"]) == 2
    assert app.orch.open_task_count(c["mid"]) == 0 and app.db.val("SELECT COUNT(*) FROM agents WHERE mission_id=?", c["mid"]) == 4
    assert acceptance_states(app, c["mid"]) == [None, "pending", "sent_back", "pending", "sent_back", "skipped"]
    assert len(items(app, c["director"], "legacy")) == 1
    with pytest.raises(OrchestrationError, match="already done"):
        hand_in(app, c)


def test_open_tasks_are_refused_unless_abandoned_and_then_recorded(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app, workers=2)
    app.orch.complete_task(agent(app, c["workers"][0]), "done")
    plan(app, c, spec("later", depends_on=["w1"]), spec("review-me", "writer", reviewers=["reviewer"]))
    app.orch.complete_task(assignee(app, c["mid"], "review-me"), "draft")
    before = {t["key"]: t["status"] for t in app.db.all("SELECT key, status FROM tasks WHERE mission_id=?", c["mid"])}
    assert before == {"w0": "done", "w1": "running", "later": "blocked", "review-me": "review", "review-me.r1.reviewer": "running"}

    with pytest.raises(OrchestrationError) as refused:
        hand_in(app, c)
    message = str(refused.value)
    assert "still has 4 open tasks" in message and "`update_task`" in message and "`abandon_open_tasks: true`" in message
    for line in ('- w1 "Work 1": running', '- later "Task later": blocked', '- review-me "Task review-me": review',
                 '- review-me.r1.reviewer "Reviewer review of review-me: Task review-me": running'):
        assert line in message, line
    assert "w0" not in message and "explain in the report why" in message
    after = {t["key"]: t["status"] for t in app.db.all("SELECT key, status FROM tasks WHERE mission_id=?", c["mid"])}
    assert after == before and mission(app, c["mid"])["acceptance"] is None           # nothing was cancelled, nothing started
    assert "abandoned_tasks" not in app.store.mission_data(c["mid"])

    out, err = call(app, c["director"], "complete_mission", report=REPORT, abandon_open_tasks=True)     # through the tool
    assert not err and out["status"] == "running" and out["acceptance"]["state"] == "pending" and "has not been delivered" in out["note"]
    statuses = {t["key"]: t["status"] for t in app.db.all("SELECT key, status FROM tasks WHERE mission_id=? AND kind != 'acceptance'", c["mid"])}
    assert statuses == {"w0": "done", "w1": "cancelled", "later": "cancelled", "review-me": "cancelled", "review-me.r1.reviewer": "cancelled"}
    assert app.store.mission_data(c["mid"])["abandoned_tasks"] == ["w1", "later", "review-me", "review-me.r1.reviewer"]
    body = last(app, assignee(app, c["mid"], "accept.1")["id"], "task_assignment")["body"]
    assert '- w1 (engineer) "Work 1": cancelled; ABANDONED by the director when it handed the report in' in body
    assert '- w0 (engineer) "Work 0": done\n' in body and "review-me.r1" not in body          # the board is the work tasks
    assert not items(app, c["workers"][1], "legacy")                                           # abandoned work is cancelled work

    text, err = call(app, c["workers"][0], "complete_mission", report="mine")                  # only the director hands in
    assert err and "only the mission's director" in text
    text, err = call(app, c["director"], "complete_mission", report="   ")
    assert err and "report is empty" in text


def test_unresolved_reviews_and_rejections_are_on_the_inspectors_board(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"max_review_rounds": 1}})
    c = ready(app)
    plan(app, c, spec("doc", "writer", reviewers=["reviewer"]), spec("plan-b", "architect", reviewers=["challenger"]))
    app.orch.complete_task(assignee(app, c["mid"], "doc"), "draft")
    app.orch.submit_review(assignee(app, c["mid"], "doc.r1.reviewer"), "revise", "not good enough")
    app.orch.complete_task(assignee(app, c["mid"], "plan-b"), "design")
    app.orch.submit_review(assignee(app, c["mid"], "plan-b.r1.challenger"), "reject", "wrong approach")
    app.orch.update_task(app.store.agent_row(c["director"]), "doc", status="accept", note="good enough for a draft")
    hand_in(app, c)
    body = last(app, assignee(app, c["mid"], "accept.1")["id"], "task_assignment")["body"]
    assert '- doc (writer) "Task doc": done; finished with review findings UNRESOLVED' in body
    assert '- plan-b (architect) "Task plan-b": failed; REJECTED in review' in body
    assert "The work order states no separate criteria" in body                       # no done_when was given
