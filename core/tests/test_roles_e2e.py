"""The division of work end to end on the scripted provider, with the runtime: a crew mission that is sent back
once by its inspector, gives a follow-up to the engineer who built the thing, and converges its reviews on one
reviewer; and a solo order that one specialist carries from the lead's request to the lead's reply."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402
from wardroom.timeline import mission_timeline  # noqa: E402

from helpers_lineage import items, settled  # noqa: E402
from test_pipeline import agent_messages, assert_valid_transcript, run, until  # noqa: E402
from test_succession_e2e import notices, tool_calls  # noqa: E402


async def finished(app: App, tid: str) -> dict:
    mission = await until(lambda: app.db.one("SELECT * FROM missions WHERE thread_id=? AND status IN ('done','failed')", tid),
                          timeout=90, what="the mission to finish")
    await settled(app, timeout=60)
    return app.store.mission_obj(mission["id"])


def test_a_crew_mission_with_a_send_back_a_follow_up_and_converging_reviews(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Crew")
        tid = thread["id"]
        # "strict": the first inspector sends the mission back once. "iterate": the director plans one follow-up for
        # the engineer who built the prototype.
        app.post_user_message(tid, "Please research and build a strict prototype of a tide calculator, then iterate on it")
        m = await finished(app, tid)
        assert (m["status"], m["mode"]) == ("done", "crew") and m["director_agent_id"]
        tasks = {t["key"]: t for t in app.db.all("SELECT * FROM tasks WHERE mission_id=?", m["id"])}
        by_role = lambda role: app.db.all("SELECT * FROM agents WHERE mission_id=? AND role=? ORDER BY created_at, rowid", m["id"], role)

        # Acceptance: two inspections by two different agents; the first sent it back, the second accepted.
        assert [a["name"] for a in by_role("inspector")] == ["Inspector 1", "Inspector 2"]
        assert tasks["accept.1"]["result"].startswith("**Verdict: revise**") and tasks["accept.2"]["result"].startswith("**Verdict: approve**")
        assert (m["acceptance"]["state"], m["acceptance"]["round"]) == ("accepted", 2)
        assert "## Independent check" in m["report"] and "Not independently accepted" not in m["report"]
        assert m["report"].endswith("> " + m["acceptance"]["findings"].splitlines()[-1])
        director = m["director_agent_id"]
        assert tool_calls(app, director) == ["plan_tasks", "plan_tasks", "complete_mission", "complete_mission", "bequeath"]
        assert len(items(app, director, "acceptance_feedback")) == 1 and len(items(app, director, "legacy")) == 1
        assert len(items(app, thread["lead_agent_id"], "mission_report")) == 1             # delivered once, after acceptance

        # Continuity: the follow-up went to the engineer who built the prototype, with its context, not to a stranger.
        assert [a["name"] for a in by_role("engineer")] == ["Engineer 1"]
        engineer = by_role("engineer")[0]
        assert tasks["polish"]["assignee_agent_id"] == tasks["build"]["assignee_agent_id"] == engineer["id"]
        assert (tasks["build"]["status"], tasks["polish"]["status"], engineer["task_id"]) == ("done", "done", tasks["polish"]["id"])
        assert tool_calls(app, engineer["id"]).count("complete_task") == 2 and tool_calls(app, engineer["id"]).count("sandbox_exec") == 2
        assigned = items(app, engineer["id"], "task_assignment")
        assert len(assigned) == 2 and "# Mission:" in assigned[0]["body"] and "# Mission:" not in assigned[1]["body"]
        assert "# A further task for you (polish)" in assigned[1]["body"]
        assert len(items(app, engineer["id"], "legacy")) == 2                              # asked when each of its tasks settled

        # Reviews converge: the reviewer who asked for a revision is the one who looked at it.
        assert tasks["report"]["attempt"] == 2 and tasks["report"]["status"] == "done"
        assert [a["name"] for a in by_role("reviewer")] == ["Reviewer 1"] and [a["name"] for a in by_role("fact_checker")] == ["Fact-checker 1"]
        assert tasks["report.r1.reviewer"]["assignee_agent_id"] == tasks["report.r2.reviewer"]["assignee_agent_id"] == by_role("reviewer")[0]["id"]
        assert tool_calls(app, by_role("reviewer")[0]["id"]).count("submit_review") == 2
        assert len(items(app, by_role("reviewer")[0]["id"], "review_request")) == 1
        # Those who judged are asked for their legacy once: the reviewer after both its rounds, when the task was
        # settled; each inspector when the mission was delivered, the one that had sent it back included.
        for judge in (*by_role("reviewer"), *by_role("fact_checker"), *by_role("inspector")):
            assert len(items(app, judge["id"], "legacy")) == 1 and tool_calls(app, judge["id"]).count("bequeath") == 1, judge["name"]
        delivered = app.db.val("SELECT finished_at FROM missions WHERE id=?", m["id"])
        assert all(i["created_at"] >= delivered for a in by_role("inspector") for i in items(app, a["id"], "legacy"))

        # Nothing is left running, open or half-said.
        assert app.orch.open_task_count(m["id"]) == 0
        assert not [t["key"] for t in tasks.values() if t["status"] not in ("done",)]
        assert [n["kind"] for n in notices(app, tid)] == ["mission_started", "mission_finished"]
        assert "Independent check" in agent_messages(app, tid)[-1] and "mission finished" in agent_messages(app, tid)[-1].lower()
        assert "A director will staff a crew" in agent_messages(app, tid)[0]              # for a crew order, that is true
        for a in app.db.all("SELECT id, name, status FROM agents WHERE thread_id=?", tid):
            assert a["status"] == "idle", a
            assert_valid_transcript(app, a["id"])
        assert all(app.store.agent_state(a["id"]).get("bequeathed_at") for a in app.db.all("SELECT id FROM agents WHERE mission_id=?", m["id"]))
        lanes = {lane["name"]: lane for lane in mission_timeline(app, m["id"])["lanes"]}
        assert [t["key"] for t in lanes["Engineer 1"]["tasks"]] == ["build", "polish"] and "Inspector 2" in lanes
    run(tmp_path, scenario)


def test_a_solo_order_from_the_users_request_to_the_leads_reply(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Solo")
        tid, lead = thread["id"], thread["lead_agent_id"]
        app.post_user_message(tid, "quick: build a tiny script that prints the tide table")
        m = await finished(app, tid)
        assert (m["status"], m["mode"], m["role"], m["director_agent_id"], m["acceptance"]) == ("done", "solo", "engineer", None, None)
        assert m["title"] == "build a tiny script that prints the tide table" and m["brief"] == m["title"]
        crew = app.db.all("SELECT * FROM agents WHERE thread_id=? AND id != ?", tid, lead)
        assert [(a["name"], a["role"]) for a in crew] == [("Engineer 1", "engineer")]       # one specialist: no director, no inspector
        engineer = crew[0]
        rows = app.db.all("SELECT * FROM tasks WHERE mission_id=?", m["id"])
        assert [(t["key"], t["status"], t["assignee_agent_id"]) for t in rows] == [("solo", "done", engineer["id"])]
        assert m["report"] == rows[0]["result"].strip() and m["report"].startswith("build a tiny script that prints the tide table finished.")
        assert tool_calls(app, engineer["id"]) == ["sandbox_exec", "complete_task", "bequeath"]
        assert tool_calls(app, lead) == ["submit_work_order"]
        report = items(app, lead, "mission_report")
        assert len(report) == 1 and report[0]["sender"] == "Engineer 1" and "Solo order" in report[0]["body"]
        replies = agent_messages(app, tid)
        assert len(replies) == 2 and "work queue" in replies[0] and "Solo order" in replies[1] and m["report"][:60] in replies[1]
        # What the lead told the user is what it did: one specialist, no director, no crew.
        assert "solo order" in replies[0] and "one specialist" in replies[0] and "reports straight back" in replies[0]
        assert "director will staff" not in replies[0] and "crew" not in replies[0]
        assert [n["kind"] for n in notices(app, tid)] == ["mission_started", "mission_finished"]
        assert json.loads(app.db.one("SELECT meta FROM messages WHERE thread_id=? AND role='notice' ORDER BY seq", tid)["meta"])["mode"] == "solo"
        for a in app.db.all("SELECT id, status FROM agents WHERE thread_id=?", tid):
            assert a["status"] == "idle", a
            assert_valid_transcript(app, a["id"])
        assert app.store.agent_state(engineer["id"]).get("bequeathed_at") and app.store.thread_obj(tid)["state"] == "idle"
        timeline = mission_timeline(app, m["id"])
        assert [lane["name"] for lane in timeline["lanes"]] == ["Engineer 1"] and timeline["end"]
    run(tmp_path, scenario)
