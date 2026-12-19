"""End-to-end tests of the control plane using the scripted MockProvider (no network, no Docker).

Run from the repo root:  python -m pytest core/tests -q
"""
from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.store import transcript_item  # noqa: E402
from wardroom.db import LOCAL  # noqa: E402


def make_app(tmp_path: Path) -> App:
    cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="docker-not-installed-for-tests",
                  stoa_url="http://127.0.0.1:1")
    return App(cfg)


async def until(predicate, timeout: float = 20.0, what: str = "condition"):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def run(tmp_path: Path, scenario):
    async def main():
        app = make_app(tmp_path)
        await app.start()
        try:
            await scenario(app)
        finally:
            await app.stop()
    asyncio.run(main())


def agent_messages(app: App, thread_id: str) -> list[str]:
    return [m["content"] for m in app.db.all("SELECT content FROM messages WHERE thread_id=? AND role='agent' ORDER BY seq", thread_id)]


def assert_valid_transcript(app: App, agent_id: str) -> None:
    """Every tool_use must be answered by a tool_result in the next user message; roles must be well-formed."""
    rows = app.db.all("SELECT role, content FROM transcript WHERE agent_id=? ORDER BY seq", agent_id)
    assert rows and rows[0]["role"] == "user"
    pending: set[str] = set()
    for row in rows:
        content = json.loads(row["content"])
        if row["role"] == "assistant":
            assert not pending, "assistant spoke again before tool results were returned"
            pending = {b["id"] for b in content if b.get("type") == "tool_use"}
        elif row["role"] == "user":
            answered = {b["tool_use_id"] for b in content if b.get("type") == "tool_result"}
            assert answered == pending, f"tool results {answered} do not match pending calls {pending}"
            pending = set()
    assert not pending


def test_plain_conversation_and_discretion(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Chat")
        app.post_user_message(thread["id"], "hello there")
        await until(lambda: agent_messages(app, thread["id"]), what="lead reply")
        assert "hello there" in agent_messages(app, thread["id"])[0]
        # A message from another agent wakes the lead, but it uses its discretion and stays silent.
        lead = app.store.agent_row(thread["lead_agent_id"])
        app.store.push(lead["id"], "message", "FYI: nothing to report", sender="Director (director)")
        await until(lambda: app.store.agent_row(lead["id"])["turns"] == 2 and app.store.agent_row(lead["id"])["status"] == "idle",
                    what="second lead turn")
        assert len(agent_messages(app, thread["id"])) == 1
        assert_valid_transcript(app, lead["id"])
    run(tmp_path, scenario)


def test_mission_end_to_end(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Mission")
        tid = thread["id"]
        app.post_user_message(tid, "Please research and build a prototype of a tide calculator")
        mission = await until(lambda: app.db.one("SELECT * FROM missions WHERE thread_id=? AND status='done'", tid),
                              timeout=40, what="mission to finish")
        await until(lambda: len(agent_messages(app, tid)) >= 2, what="lead to relay the report")
        # Agents whose work has settled are asked what to pass on (lineage); let those short turns finish too.
        await until(lambda: not app.runtime.turns and not app.store.wakeable_agents(), what="legacy reflections to finish")
        assert all(app.store.agent_state(a["id"]).get("bequeathed_at") for a in app.db.all("SELECT id FROM agents WHERE mission_id=?", mission["id"]))

        tasks = {t["key"]: t for t in app.db.all("SELECT * FROM tasks WHERE mission_id=?", mission["id"])}
        assert {"research", "build", "report"} <= set(tasks)
        assert all(tasks[k]["status"] == "done" for k in ("research", "build", "report"))
        # Dependencies were honoured: build started only after research finished.
        assert tasks["build"]["created_at"] >= tasks["research"]["created_at"]
        # The reviewer asked for one revision, so the report task went round twice.
        assert tasks["report"]["attempt"] == 2
        reviews = [t for t in tasks.values() if t["kind"] == "review"]
        assert {t["role"] for t in reviews} == {"fact_checker", "reviewer"}
        assert sum(1 for t in reviews if t["review_of"] == tasks["report"]["id"]) == 2

        roles = [a["role"] for a in app.db.all("SELECT role FROM agents WHERE thread_id=?", tid)]
        assert roles.count("director") == 1 and {"researcher", "engineer", "writer", "reviewer", "fact_checker"} <= set(roles)
        assert app.db.val("SELECT COUNT(*) FROM bus WHERE thread_id=?", tid) >= 1
        assert (app.cfg.workspace(tid) / "missions" / mission["id"] / "report.md").is_file()

        replies = agent_messages(app, tid)
        assert "work queue" in replies[0] and "mission finished" in replies[-1].lower()
        notices = [json.loads(m["meta"])["kind"] for m in app.db.all("SELECT meta FROM messages WHERE thread_id=? AND role='notice'", tid)]
        assert notices == ["mission_started", "mission_finished"]

        for a in app.db.all("SELECT id, status FROM agents WHERE thread_id=?", tid):
            assert a["status"] == "idle", a
            assert_valid_transcript(app, a["id"])
            for row in app.db.all("SELECT * FROM transcript WHERE agent_id=?", a["id"]):
                assert transcript_item(row)["blocks"]
        assert app.store.usage_sum(tid)["requests"] > 10
        assert app.store.thread_obj(tid)["state"] == "idle"

        # The crew timeline is rebuilt from transcript timestamps: a lane per crew agent, spans in order, none open.
        from wardroom.timeline import mission_timeline
        tl = mission_timeline(app, mission["id"])
        assert tl["start"] and tl["end"] and len(tl["lanes"]) == len(roles) - 1          # everyone but the lead
        for lane in tl["lanes"]:
            assert lane["spans"], lane["name"]
            assert all(s["end"] and s["start"] <= s["end"] and s["kind"] in ("model", "tool") for s in lane["spans"])
            assert [s["start"] for s in lane["spans"]] == sorted(s["start"] for s in lane["spans"])
        engineer = next(lane for lane in tl["lanes"] if lane["role"] == "engineer")
        assert any(s["kind"] == "tool" and "sandbox_exec" in s["label"] for s in engineer["spans"])
    run(tmp_path, scenario)


def test_memory_settings_and_schedule(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Prefs")
        tid, lead = thread["id"], thread["lead_agent_id"]
        app.post_user_message(tid, "remember I prefer metric units")
        await until(lambda: app.store.memory_list(LOCAL, scope="global"), what="memory saved")
        assert app.store.memory_list(LOCAL, scope="global")[0]["source"] == "agent"
        # The scripted lead answers one thing per model call, so a message that lands in the middle of its tool
        # round is read but not acted on. Let each turn end before sending the next request.
        idle = lambda: app.store.agent_row(lead)["status"] == "idle"
        await until(idle, what="lead idle")

        app.post_user_message(tid, "switch to sonnet please")
        await until(lambda: app.store.agent_row(lead)["model"] == "claude-sonnet-5-5", what="model switch")
        assert app.store.thread_obj(tid)["settings"]["model"] == "claude-sonnet-5-5"
        await until(idle, what="lead idle")

        app.post_user_message(tid, "be terse from now on")
        await until(lambda: app.store.thread_obj(tid)["settings"]["verbosity"] == "terse", what="verbosity change")

        # A change made in the UI reaches the agent as an appended system message, never as a prompt rewrite.
        await until(lambda: app.store.agent_row(lead)["status"] == "idle", what="lead idle")
        app.apply_thread_settings(tid, {"tone": "dry"}, actor="user")
        other = app.store.memory_create(kind="memory", scope="global", title="Timezone", content="US Eastern")
        app.post_user_message(tid, "hello again")
        await until(lambda: app.db.one("SELECT content FROM transcript WHERE agent_id=? AND role='system'", lead), what="system note")
        note = app.db.one("SELECT content FROM transcript WHERE agent_id=? AND role='system'", lead)["content"]
        assert "dry" in note and other["title"] in note

        before = len(agent_messages(app, tid))
        app.post_user_message(tid, "remind me to stretch")
        await until(lambda: any("stretch" in m and "Scheduled follow-up" in m for m in agent_messages(app, tid)[before:]),
                    timeout=20, what="scheduled wake-up to fire")
        assert app.db.val("SELECT COUNT(*) FROM schedules") == 0
        assert_valid_transcript(app, lead)
    run(tmp_path, scenario)


def test_restart_recovery_and_cancel(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Cancel")
        tid = thread["id"]
        app.post_user_message(tid, "investigate and write up something long")
        mission = await until(lambda: app.db.one("SELECT * FROM missions WHERE thread_id=? AND status='running'", tid), what="mission running")
        app.orch.cancel_mission(mission["id"], by="user")
        assert app.store.mission_row(mission["id"])["status"] == "cancelled"
        await until(lambda: not app.runtime.turns, what="agents to stop")
        assert not app.db.val("SELECT COUNT(*) FROM tasks WHERE mission_id=? AND status NOT IN ('done','failed','cancelled')", mission["id"])

        # Simulate a crash mid-tool-call: an assistant message with an unanswered tool_use, agent marked running.
        lead = thread["lead_agent_id"]
        app.store.append_transcript(lead, "assistant", [{"type": "tool_use", "id": "toolu_x", "name": "todo_list", "input": {}}])
        app.db.update("agents", lead, status="running")
        app.runtime.recover()
        await until(lambda: app.store.agent_row(lead)["status"] == "idle", what="recovered lead to settle")
        assert_valid_transcript(app, lead)
    run(tmp_path, scenario)


@pytest.mark.parametrize("path", ["../outside", "/etc/passwd", "a/../../b", "..\\..\\x"])
def test_workspace_confinement(tmp_path, path):
    from wardroom.sandbox import SandboxError, confine
    root = tmp_path / "ws"
    root.mkdir()
    if path == "/etc/passwd":
        assert confine(root, path) == (root / "etc" / "passwd").resolve()   # absolute paths are re-rooted, never honoured
    else:
        with pytest.raises(SandboxError):
            confine(root, path)


def test_route_handlers_run_on_the_event_loop(tmp_path):
    """The store is single-threaded by design; a plain `def` handler would be run on a worker thread by FastAPI."""
    import inspect
    from wardroom.api import create_app
    api = create_app(replace(config.load(), home=tmp_path / "home", llm_mode="mock"))
    routes = list(api.routes)
    for r in api.routes:                      # newer FastAPI keeps included routers as lazy wrappers
        routes += list(getattr(getattr(r, "original_router", None), "routes", []))
    handlers = [r.endpoint for r in routes if (getattr(r, "path", None) or "").startswith("/api")]
    assert len(handlers) > 30 and all(inspect.iscoroutinefunction(h) for h in handlers)


def test_failed_reviewer_does_not_hang_the_queue(tmp_path):
    app = make_app(tmp_path)          # no runtime started: this exercises the orchestrator's bookkeeping directly
    thread = app.store.create_thread("Review gap")
    tid = thread["id"]
    mission = app.orch.submit(tid, "M", "brief", thread["lead_agent_id"])
    director = app.store.create_agent(tid, "director", mission_id=mission["id"])
    app.db.update("missions", mission["id"], status="running", director_agent_id=director["id"])
    task = app.store.create_task(tid, "Write", mission_id=mission["id"], role="writer", status="review", reviewers=["reviewer"])
    writer = app.store.create_agent(tid, "writer", mission_id=mission["id"], task_id=task["id"])
    app.db.update("tasks", task["id"], assignee_agent_id=writer["id"], result="draft")
    review = app.store.create_task(tid, "Review", mission_id=mission["id"], kind="review", role="reviewer", status="running",
                                   review_of=task["id"], data={"attempt": 1})
    reviewer = app.store.create_agent(tid, "reviewer", mission_id=mission["id"], task_id=review["id"])
    app.db.update("tasks", review["id"], assignee_agent_id=reviewer["id"])
    app.orch.abandon_task(app.store.agent_row(reviewer["id"]), "model refused")
    assert app.store.task_row(review["id"])["status"] == "failed"
    assert app.store.task_row(task["id"])["status"] == "done"
    note = app.db.one("SELECT body FROM inbox WHERE agent_id=? ORDER BY id DESC", director["id"])["body"]
    assert "NO review could be completed" in note


def test_delete_thread_mid_mission_leaves_nothing_behind(tmp_path):
    async def scenario(app: App):
        keep = app.store.create_thread("Keep")
        app.store.memory_create(kind="memory", scope="global", title="Stays", content="global memory survives")
        thread = app.store.create_thread("Doomed")
        tid = thread["id"]
        app.store.memory_create(kind="note", scope="thread", thread_id=tid, title="Goes", content="thread note")
        app.post_user_message(tid, "research and build something elaborate")
        await until(lambda: app.db.val("SELECT COUNT(*) FROM agents WHERE thread_id=? AND status='running'", tid) and
                    app.db.val("SELECT COUNT(*) FROM tasks WHERE thread_id=?", tid), what="crew to be mid-flight")
        await app.delete_thread(tid)
        await asyncio.sleep(0.5)        # anything still running would write rows now
        for table in ("threads", "agents", "messages", "missions", "tasks", "bus", "inbox", "schedules", "sandboxes"):
            column = "id" if table == "threads" else "thread_id"
            assert app.db.val(f"SELECT COUNT(*) FROM {table} WHERE {column}=?", tid) == 0, table
        assert app.db.val("SELECT COUNT(*) FROM transcript WHERE agent_id NOT IN (SELECT id FROM agents)") == 0
        assert not (app.cfg.threads_dir / tid).exists()
        assert [m["title"] for m in app.store.memory_list(LOCAL)] == ["Stays"]
        assert app.store.thread_obj(keep["id"])["state"] == "idle"
        assert not app.runtime.turns
    run(tmp_path, scenario)
