"""What a mission that runs for days has to survive: outages, disputes, changed plans, stuck agents, long jobs,
fading memory, parallel writers. Each test reproduces a way long work used to be lost."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config, runtime as rt  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.db import now  # noqa: E402
from wardroom.llm import LLMError, LLMResult  # noqa: E402
from wardroom.orchestrator import OrchestrationError  # noqa: E402

from helpers_lineage import call, crew  # noqa: E402

LONG_AGO = "2020-01-01T00:00:00.000Z"
USAGE = {"input_tokens": 10, "output_tokens": 1}


def make_app(tmp_path) -> App:
    return App(replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="docker-not-installed-for-tests",
                       stoa_url="http://127.0.0.1:1"))


def agent(app, aid):
    return app.store.agent_row(aid)


def task(app, key):
    return app.db.one("SELECT * FROM tasks WHERE key=? ORDER BY created_at DESC", key)


def got(app, aid, kind=None):
    return [r for r in app.db.all("SELECT * FROM inbox WHERE agent_id=? ORDER BY id", aid) if kind in (None, r["kind"])]


def plan(app, c, *specs):
    return app.orch.plan_tasks(agent(app, c["director"]), [{"description": "d", "role": "engineer", "title": s["key"], **s} for s in specs])


class Provider:
    """Answers with whatever `reply(n)` returns, or raises it."""
    mode = "mock"

    def __init__(self, reply):
        self.reply, self.n = reply, 0

    def credentials(self):
        return {"present": True, "source": "mock", "kind": "none", "detail": ""}

    async def complete(self, req, on_delta):
        self.n += 1
        out = self.reply(self.n)
        if isinstance(out, Exception):
            raise out
        return out


def says(text="done", tokens=10):
    return LLMResult([{"type": "text", "text": text}], "end_turn", {**USAGE, "input_tokens": tokens}, "claude-opus-5-5")


def uses(n, name="list_tasks", tokens=10, **args):
    return LLMResult([{"type": "tool_use", "id": f"t{n}", "name": name, "input": args}], "tool_use",
                     {**USAGE, "input_tokens": tokens}, "claude-opus-5-5")


# ------------------------------------------------------------------ outages
def test_an_outage_of_any_length_fails_nothing_and_everyone_resumes(tmp_path):
    async def scenario():
        app = make_app(tmp_path)
        c = crew(app, workers=2)
        up = False
        app.provider = Provider(lambda n: says() if up else LLMError("overloaded", "529", retryable=True))
        for w in c["workers"]:
            app.store.push(w, "task_assignment", "go")
        for _ in range(40):                     # far past the old limit of six tries
            app.db.run("UPDATE inbox SET available_at=?", LONG_AGO)
            await app.runtime._guarded_turn(c["worker"])
            app.orch.watchdog()
        assert agent(app, c["worker"])["status"] == "waiting" and task(app, "w0")["status"] == "running"
        assert app.runtime.outage and app.store.mission_row(c["mid"])["status"] == "running"
        assert not app.store.mission_data(c["mid"]).get("hold")

        app.runtime.step()                      # down: nobody is started before the next probe is due
        assert not app.runtime.turns
        app.runtime.outage["next_probe"] = 0
        app.runtime.step()                      # one agent looks, not the whole crew
        assert len(app.runtime.turns) == 1
        await asyncio.gather(*app.runtime.turns.values())

        up = True
        app.runtime.outage["next_probe"] = 0
        app.runtime.step()
        await asyncio.gather(*app.runtime.turns.values())
        assert app.runtime.outage is None
        assert not app.db.val("SELECT COUNT(*) FROM inbox WHERE delivered_at IS NULL AND available_at > ?", now())
    asyncio.run(scenario())


def test_one_agent_whose_own_request_is_the_trouble_still_gives_up(tmp_path):
    async def scenario():
        app = make_app(tmp_path)
        c = crew(app, workers=2)
        app.provider = Provider(lambda n: LLMError("overloaded", "500", retryable=True))
        app.store.push(c["worker"], "task_assignment", "go")
        for _ in range(rt.MAX_RETRIES + 2):
            app.db.run("UPDATE inbox SET available_at=?", LONG_AGO)
            await app.runtime._guarded_turn(c["worker"])
            app.runtime._api_ok()               # others are getting through
            app.runtime.last_ok = time.time() + 1
        assert agent(app, c["worker"])["status"] == "error" and task(app, "w0")["status"] == "failed"
    asyncio.run(scenario())


def test_a_full_crew_does_not_lock_the_user_or_its_director_out(tmp_path):
    async def scenario():
        app = make_app(tmp_path)
        c = crew(app, workers=app.store.limits()["max_concurrent_agents"] + 3)

        async def hang(aid):
            await asyncio.sleep(60)
        app.runtime._guarded_turn = hang
        for w in c["workers"]:
            app.store.push(w, "task_assignment", "x")
        app.runtime.step()
        assert len(app.runtime.turns) == app.store.limits()["max_concurrent_agents"]
        t = app.store.create_thread("other")
        app.post_user_message(t["id"], "hello?")
        app.store.push(c["director"], "task_update", "x")
        app.runtime.step()
        assert t["lead_agent_id"] in app.runtime.turns and c["director"] in app.runtime.turns
        for x in app.runtime.turns.values():
            x.cancel()
    asyncio.run(scenario())


# ------------------------------------------------------------------ the plan
def disputed(app, c):
    plan(app, c, {"key": "base", "reviewers": ["reviewer"]}, {"key": "top", "depends_on": ["base"]})
    for _ in range(app.store.limits()["max_review_rounds"]):
        app.orch.complete_task(agent(app, task(app, "base")["assignee_agent_id"]), "r")
        rv = app.db.one("SELECT * FROM tasks WHERE review_of=? AND status='running'", task(app, "base")["id"])
        app.orch.submit_review(agent(app, rv["assignee_agent_id"]), "revise", "FUNDAMENTALLY BROKEN")


def test_nothing_is_built_on_work_reviewers_still_object_to(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    disputed(app, c)
    assert (task(app, "base")["status"], task(app, "top")["status"]) == ("disputed", "blocked")
    author = task(app, "base")["assignee_agent_id"]
    assert not app.store.open_task_of(author)              # the author is free for other work meanwhile
    with pytest.raises(OrchestrationError, match="say in `note`"):
        app.orch.update_task(agent(app, c["director"]), "base", status="accept")
    app.orch.update_task(agent(app, c["director"]), "base", status="accept", note="it is only a prototype")
    assert (task(app, "base")["status"], task(app, "top")["status"]) == ("done", "running")
    brief = got(app, task(app, "top")["assignee_agent_id"], "task_assignment")[0]["body"]
    assert "FUNDAMENTALLY BROKEN" in brief and "only a prototype" in brief


def test_a_replacement_takes_over_what_waited_for_the_failed_task(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    plan(app, c, {"key": "A"}, {"key": "B", "depends_on": ["A"]}, {"key": "C", "depends_on": ["B"]})
    app.orch.complete_task(agent(app, task(app, "A")["assignee_agent_id"]), "cannot", "failed")
    plan(app, c, {"key": "A2", "replaces": "A"})
    app.orch.complete_task(agent(app, task(app, "A2")["assignee_agent_id"]), "ok")
    assert task(app, "B")["status"] == "running"
    app.orch.complete_task(agent(app, task(app, "B")["assignee_agent_id"]), "ok")
    assert task(app, "C")["status"] == "running"


def test_a_disputed_task_can_be_replaced_and_is_then_closed(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    disputed(app, c)
    plan(app, c, {"key": "base2", "replaces": "base"})
    assert task(app, "base")["status"] == "cancelled"
    assert json.loads(task(app, "top")["depends_on"]) == [task(app, "base2")["id"]]


def test_dependencies_can_be_changed_but_never_into_a_cycle(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    plan(app, c, {"key": "A"}, {"key": "B", "depends_on": ["A"]}, {"key": "C", "depends_on": ["B"]})
    d = agent(app, c["director"])
    with pytest.raises(OrchestrationError, match="cycle"):
        app.orch.update_task(d, "B", depends_on=["C"])
    assert json.loads(task(app, "B")["depends_on"]) == [task(app, "A")["id"]]        # undone
    app.orch.update_task(d, "C", depends_on=["A"])
    with pytest.raises(OrchestrationError, match="before work starts"):
        app.orch.update_task(d, "A", depends_on=[])
    app.orch.update_task(d, "B", depends_on=[])
    assert task(app, "B")["status"] == "running"
    with pytest.raises(OrchestrationError, match="cycle"):         # a replacement that waits for its own dependants
        plan(app, c, {"key": "A2", "replaces": "A", "depends_on": ["C"]})
    assert task(app, "A2") is None and task(app, "A")["status"] == "running"


def test_changed_instructions_reach_the_assignee_and_must_be_confirmed(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    plan(app, c, {"key": "A"})
    w = task(app, "A")["assignee_agent_id"]
    app.orch.update_task(agent(app, c["director"]), "A", description="USE POSTGRES")
    assert "USE POSTGRES" in got(app, w, "task_changed")[0]["body"]
    with pytest.raises(OrchestrationError, match="USE POSTGRES"):
        app.orch.complete_task(agent(app, w), "done")
    assert task(app, "A")["status"] == "running"
    app.orch.complete_task(agent(app, w), "done", revision=2)
    assert task(app, "A")["status"] == "done"


def test_a_stuck_agent_is_noticed_while_others_are_busy(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, workers=2)
    stuck, busy = c["workers"]
    app.db.run("UPDATE agents SET last_active_at=?", LONG_AGO)
    app.db.update("agents", busy, status="running")
    for _ in range(6):
        app.db.update("agents", stuck, status="waiting")
        app.orch.watchdog()
        app.db.run("UPDATE inbox SET delivered_at=? WHERE agent_id=?", now(), stuck)
    assert len(got(app, stuck, "nudge")) == 3 and len(got(app, c["director"], "task_update")) == 1
    for i in range(5):                                      # it works again: the count starts afresh
        app.store.append_transcript(stuck, "user", [{"type": "text", "text": "x"}])
    app.db.update("agents", stuck, status="waiting")
    app.orch.watchdog()
    assert len(got(app, stuck, "nudge")) == 4
