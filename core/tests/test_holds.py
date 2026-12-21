"""The watchdog and the spending ceilings: what happens to a mission that has gone quiet or run out of budget.

Most of these drive the orchestrator directly (no runtime, no model), with the clock moved by back-dating
`last_active_at`. The last two run the scripted crew end to end against a small budget.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import orchestrator  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.db import now  # noqa: E402

from test_pipeline import make_app, run, until  # noqa: E402

LONG_AGO = "2020-01-01T00:00:00.000Z"


def quiet_mission(app: App, tasks: int = 1) -> dict:
    """A running mission with a director and `tasks` specialists, all asleep for a long time."""
    thread = app.store.create_thread("Quiet")
    tid = thread["id"]
    mission = app.orch.submit(tid, "M", "brief", thread["lead_agent_id"])
    director = app.store.create_agent(tid, "director", mission_id=mission["id"])
    app.db.update("missions", mission["id"], status="running", director_agent_id=director["id"], started_at=now())
    workers = []
    for i in range(tasks):
        task = app.store.create_task(tid, f"Work {i}", mission_id=mission["id"], role="engineer", status="running")
        worker = app.store.create_agent(tid, "engineer", mission_id=mission["id"], task_id=task["id"])
        app.db.update("tasks", task["id"], assignee_agent_id=worker["id"])
        workers.append(worker["id"])
    out = {"tid": tid, "id": mission["id"], "lead": thread["lead_agent_id"], "director": director["id"], "workers": workers}
    settle(app, out)
    return out


def settle(app: App, m: dict) -> None:
    """Every agent has read its queue and gone back to sleep, long ago."""
    ids = [m["director"], *m["workers"]]
    marks = ",".join("?" * len(ids))
    app.db.run(f"UPDATE inbox SET delivered_at=? WHERE delivered_at IS NULL AND agent_id IN ({marks})", now(), *ids)
    app.db.run(f"UPDATE agents SET status='waiting', last_active_at=? WHERE status != 'error' AND id IN ({marks})", LONG_AGO, *ids)


def inbox(app: App, agent_id: str, kind: str | None = None) -> list[dict]:
    rows = app.db.all("SELECT * FROM inbox WHERE agent_id=? ORDER BY id", agent_id)
    return [r for r in rows if kind is None or r["kind"] == kind]


def hold(app: App, m: dict) -> dict | None:
    return app.store.mission_obj(m["id"])["hold"]


def patrol(app: App, m: dict, rounds: int) -> None:
    for _ in range(rounds):
        app.orch.watchdog()
        settle(app, m)


def test_a_quiet_mission_is_parked_not_failed(tmp_path):
    app = make_app(tmp_path)
    m = quiet_mission(app)
    patrol(app, m, orchestrator.MAX_NUDGES)                       # the stuck assignee is prompted first
    assert len(inbox(app, m["workers"][0], "nudge")) == orchestrator.MAX_NUDGES
    assert not inbox(app, m["director"], "nudge")
    patrol(app, m, orchestrator.MAX_NUDGES)                       # then the director
    assert len(inbox(app, m["director"], "nudge")) == orchestrator.MAX_NUDGES
    assert hold(app, m) is None
    patrol(app, m, 3)                                             # then it is parked, and the lead told once
    assert hold(app, m)["reason"] == "stalled"
    assert app.store.mission_row(m["id"])["status"] == "running"
    assert app.db.val("SELECT COUNT(*) FROM tasks WHERE mission_id=? AND status='running'", m["id"]) == 1
    told = inbox(app, m["lead"], "mission_hold")
    assert len(told) == 1 and "gone quiet" in told[0]["body"] and "Nothing was cancelled" in told[0]["body"]
    assert len(inbox(app, m["director"], "nudge")) == orchestrator.MAX_NUDGES     # and nobody is prompted again

    # Real progress resets the prompt counter; a prompt that changes nothing does not.
    time.sleep(0.05)      # progress is told apart by timestamp, and the Windows clock ticks only every ~16 ms
    app.store.set_task(app.db.val("SELECT id FROM tasks WHERE mission_id=?", m["id"]), title="Work, re-scoped")
    app.db.update("agents", m["director"], status="running")
    app.orch.watchdog()
    assert hold(app, m) is None                                   # lifts as soon as anyone is working
    settle(app, m)
    patrol(app, m, 1)
    assert len(inbox(app, m["director"], "nudge")) == orchestrator.MAX_NUDGES + 1


def test_a_mission_waiting_on_the_user_is_left_alone(tmp_path):
    app = make_app(tmp_path)
    m = quiet_mission(app)
    director = app.store.agent_row(m["director"])
    app.orch.send(director, "lead", "Should the report cover Europe as well, or only the US?")
    settle(app, m)
    patrol(app, m, 12)
    assert hold(app, m)["reason"] == "waiting" and "Europe" in hold(app, m)["detail"]
    assert not inbox(app, m["director"], "nudge") and not inbox(app, m["workers"][0], "nudge")
    assert not inbox(app, m["lead"], "mission_hold")
    assert app.store.mission_row(m["id"])["status"] == "running"

    # Half an hour on, the lead gets exactly one reminder that the question is still open.
    app.db.run("UPDATE bus SET created_at=? WHERE thread_id=?", LONG_AGO, m["tid"])
    patrol(app, m, 3)
    reminders = inbox(app, m["lead"], "mission_hold")
    assert len(reminders) == 1 and "still waiting" in reminders[0]["body"] and "Europe" in reminders[0]["body"]

    # Once the lead answers, it is no longer a mission waiting on anyone.
    app.orch.send(app.store.agent_row(m["lead"]), "director", "Only the US.")
    assert app.store.agent_row(m["director"])["status"] == "queued"
    app.orch.watchdog()
    assert hold(app, m) is None
    settle(app, m)
    patrol(app, m, 1)
    assert hold(app, m) is None and len(inbox(app, m["workers"][0], "nudge")) == 1


def test_a_stop_from_the_user_is_not_undone(tmp_path):
    app = make_app(tmp_path)
    m = quiet_mission(app)
    worker = m["workers"][0]
    app.runtime.turns[worker] = None          # stand-in for a turn in flight
    app.runtime.user_stop(worker)
    del app.runtime.turns[worker]
    patrol(app, m, 8)
    assert hold(app, m)["reason"] == "paused" and "Engineer" in hold(app, m)["detail"]
    assert not inbox(app, worker, "nudge") and not inbox(app, m["director"], "nudge")
    assert not inbox(app, m["lead"], "mission_hold")


def test_a_broadcast_does_not_hide_a_stall(tmp_path):
    app = make_app(tmp_path)
    m = quiet_mission(app, tasks=2)
    sender = app.store.agent_row(m["workers"][0])
    out = app.orch.send(sender, "all", "FYI: the API is paginated.")
    assert out["wakes_recipients"] is False
    ids = [m["director"], *m["workers"]]
    app.db.run(f"UPDATE agents SET status='waiting', last_active_at=? WHERE id IN ({','.join('?' * len(ids))})", LONG_AGO, *ids)
    assert app.db.val("SELECT COUNT(*) FROM inbox WHERE delivered_at IS NULL AND wake=0") == 2     # still unread
    app.orch.watchdog()
    assert len(inbox(app, m["workers"][1], "nudge")) == 1          # the watchdog still sees the mission as quiet


def test_an_errored_agent_does_not_hang_the_mission(tmp_path):
    from wardroom.llm import LLMError
    app = make_app(tmp_path)
    m = quiet_mission(app)
    worker = app.store.agent_row(m["workers"][0])

    # A specialist the API will not run hands its task back to the director as failed.
    app.runtime._model_failed(worker, LLMError("bad_request", "The API rejected the request: boom"))
    task = app.db.one("SELECT * FROM tasks WHERE mission_id=?", m["id"])
    assert task["status"] == "failed" and "boom" in task["result"]
    updates = inbox(app, m["director"], "task_update")
    assert updates and "FAILED" in updates[-1]["body"]

    # A director that cannot run stops the mission; the lead is told once and nothing is cancelled.
    settle(app, m)
    app.runtime._model_failed(app.store.agent_row(m["director"]), LLMError("other", "Claude API error 400: nope"))
    patrol(app, m, 3)
    assert hold(app, m)["reason"] == "error"
    told = inbox(app, m["lead"], "mission_hold")
    assert len(told) == 1 and "nope" in told[0]["body"]
    assert app.store.mission_row(m["id"])["status"] == "running"

    # A missing credential pauses every agent the same way and is announced in the thread, not through the lead.
    m2 = quiet_mission(app)
    app.runtime._model_failed(app.store.agent_row(m2["director"]), LLMError("auth", "No usable Claude credentials."))
    patrol(app, m2, 2)
    assert hold(app, m2)["reason"] == "error" and not inbox(app, m2["lead"], "mission_hold")
    assert app.db.val("SELECT status FROM tasks WHERE mission_id=?", m2["id"]) == "running"


def spend(app: App, agent_id: str, usd: float) -> None:
    """Record model usage worth `usd` at Opus list prices, the way the runtime does after each call."""
    agent = app.store.agent_row(agent_id)
    from wardroom import models
    per_token = models.cost_usd(agent["model"], {"output_tokens": 1_000_000}) / 1_000_000
    app.store.add_usage(agent_id, agent["model"], {"output_tokens": int(usd / per_token)})
    app.orch.account(app.store.agent_row(agent_id))


def test_mission_budget_warns_then_pauses_then_resumes(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"mission_budget_usd": 20}})
    m = quiet_mission(app)
    assert app.store.mission_obj(m["id"])["budget_usd"] == 20.0
    worker = app.store.agent_row(m["workers"][0])

    spend(app, worker["id"], 10)
    assert hold(app, m) is None and not inbox(app, m["director"], "notice")
    spend(app, worker["id"], 7)                                   # 85%: the director is told, once, without being woken
    warnings = inbox(app, m["director"], "notice")
    assert len(warnings) == 1 and warnings[0]["wake"] == 0 and "$17" in warnings[0]["body"]
    spend(app, worker["id"], 0.5)
    assert len(inbox(app, m["director"], "notice")) == 1
    assert app.orch.spending_hold(worker) is None

    spend(app, worker["id"], 3)                                   # over: paused, nothing cancelled
    obj = app.store.mission_obj(m["id"])
    assert obj["hold"]["reason"] == "budget" and obj["status"] == "running" and obj["spent_usd"] >= 20
    assert app.orch.spending_hold(worker) == "budget" and app.orch.spending_hold(app.store.agent_row(m["director"])) == "budget"
    assert app.orch.spending_hold(app.store.agent_row(m["lead"])) is None          # the lead can still talk to the user
    told = inbox(app, m["lead"], "mission_hold")
    assert len(told) == 1 and "Only the user can raise the budget" in told[0]["body"]
    notice = app.db.one("SELECT meta FROM messages WHERE thread_id=? AND role='notice' ORDER BY seq DESC", m["tid"])
    assert json.loads(notice["meta"])["kind"] == "mission_hold"
    app.db.update("tasks", app.db.val("SELECT id FROM tasks WHERE mission_id=?", m["id"]), status="done")
    extra = app.store.create_task(m["tid"], "Next", mission_id=m["id"], role="writer", status="ready")
    app.orch.schedule(m["id"])
    assert app.store.task_row(extra["id"])["assignee_agent_id"] is None            # nothing new is staffed while paused
    settle(app, m)
    patrol(app, m, 5)
    assert hold(app, m)["reason"] == "budget" and not inbox(app, m["director"], "nudge")    # and the watchdog leaves it be

    # Raising it to less than has been spent changes nothing; raising it past that resumes the mission.
    assert app.orch.set_budget(m["id"], 15)["hold"]["reason"] == "budget"
    obj = app.orch.set_budget(m["id"], 30)
    assert obj["hold"] is None and obj["budget_usd"] == 30
    assert app.orch.spending_hold(worker) is None
    assert app.store.task_row(extra["id"])["assignee_agent_id"]                    # staffing picks up again
    assert "raised this mission's budget" in inbox(app, m["director"], "notice")[-1]["body"]
    spend(app, worker["id"], 5)                                   # the warning is re-armed for the new budget
    assert sum("has used" in n["body"] for n in inbox(app, m["director"], "notice")) == 2

    # No agent holds a tool that reaches the budget.
    from wardroom import tools
    assert not [n for n, t in tools.REGISTRY.items() if "budget" in n or "budget_usd" in t.properties]


def test_daily_ceiling_pauses_everyone_and_says_so_once(tmp_path):
    async def scenario(app: App):
        app.apply_global_settings({"limits": {"daily_budget_usd": 5}})
        thread = app.store.create_thread("Daily")
        tid, lead = thread["id"], thread["lead_agent_id"]
        app.post_user_message(tid, "hello")
        await until(lambda: app.db.val("SELECT COUNT(*) FROM messages WHERE thread_id=? AND role='agent'", tid) == 1, what="first reply")
        spend(app, lead, 6)
        app.post_user_message(tid, "are you there?")
        notices = lambda: app.db.all("SELECT content FROM messages WHERE thread_id=? AND role='notice'", tid)
        await until(notices, what="the daily limit notice")
        await asyncio.sleep(1.0)
        assert len(notices()) == 1 and "Daily spending limit reached" in notices()[0]["content"]
        assert app.db.val("SELECT COUNT(*) FROM messages WHERE thread_id=? AND role='agent'", tid) == 1      # no model call was made
        assert app.db.val("SELECT COUNT(*) FROM inbox WHERE agent_id=? AND delivered_at IS NULL", lead) == 1    # the message is kept
        app.apply_global_settings({"limits": {"daily_budget_usd": 0}})
        await until(lambda: app.db.val("SELECT COUNT(*) FROM messages WHERE thread_id=? AND role='agent'", tid) == 2, what="reply after the limit is lifted")
    run(tmp_path, scenario)


def test_a_crew_stops_at_its_budget_and_finishes_when_it_is_raised(tmp_path):
    async def scenario(app: App):
        app.apply_global_settings({"limits": {"mission_budget_usd": 0.01}})       # about half of what the scripted crew costs
        thread = app.store.create_thread("Budget")
        tid = thread["id"]
        app.post_user_message(tid, "Please research and build a prototype of a tide calculator")
        held = lambda: app.db.one("SELECT * FROM missions WHERE thread_id=? AND data LIKE '%\"reason\":\"budget\"%'", tid)
        mission = await until(held, timeout=40, what="mission to pause at its budget")
        await until(lambda: not [a for a in app.runtime.turns if app.store.agent_row(a)["mission_id"]], what="crew to stop")
        requests = app.db.val("SELECT COUNT(*) FROM usage_log u JOIN agents a ON a.id=u.agent_id WHERE a.mission_id=?", mission["id"])
        await asyncio.sleep(1.5)
        assert requests == app.db.val("SELECT COUNT(*) FROM usage_log u JOIN agents a ON a.id=u.agent_id WHERE a.mission_id=?", mission["id"])
        assert app.store.mission_row(mission["id"])["status"] == "running"
        assert 0.01 <= app.store.mission_obj(mission["id"])["spent_usd"] < 0.015      # overshoot is bounded by calls in flight

        app.orch.set_budget(mission["id"], 0)                                          # the user lifts it
        await until(lambda: app.store.mission_row(mission["id"])["status"] == "done", timeout=40, what="mission to finish")
        await until(lambda: not app.runtime.turns, timeout=40, what="the last turns to end")      # a tool call may still be open
        from test_pipeline import assert_valid_transcript
        for a in app.db.all("SELECT id FROM agents WHERE thread_id=?", tid):
            assert_valid_transcript(app, a["id"])
        kinds = [json.loads(r["meta"])["kind"] for r in app.db.all("SELECT meta FROM messages WHERE thread_id=? AND role='notice' ORDER BY seq", tid)]
        assert kinds == ["mission_started", "mission_hold", "mission_resumed", "mission_finished"]
    run(tmp_path, scenario)
