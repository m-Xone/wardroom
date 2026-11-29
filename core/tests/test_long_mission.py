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
        assert not app.db.val("SELECT COUNT(*) FROM inbox WHERE delivered_at IS NULL AND available_at > ? AND data LIKE '%retry%'", now())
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


# ------------------------------------------------------------------ long jobs
def sandbox_row(app, tid, sid="sb1", hours=3):
    app.db.insert("sandboxes", {"id": sid, "thread_id": tid, "name": sid, "image": "x", "runtime": "x", "network": "none", "status": "running",
                                "container": "c", "created_at": now(), "last_used_at": now(-hours * 3600), "mode": "container"})
    return app.db.one("SELECT * FROM sandboxes WHERE id=?", sid)


def test_a_long_job_keeps_its_sandbox_and_wakes_its_owner(tmp_path):
    async def scenario():
        app = make_app(tmp_path)
        c = crew(app)
        busy, idle = sandbox_row(app, c["tid"]), sandbox_row(app, c["tid"], "sb2")
        stopped, state = [], ["running", None, ""]

        async def stop(sid):
            stopped.append(sid)

        async def nothing():
            pass

        async def job_state(row, job):
            return tuple(state)
        app.sandboxes.stop, app.sandboxes.reconcile, app.sandboxes.job_state = stop, nothing, job_state
        app.jobs.add(agent(app, c["worker"]), busy, "train", {"job": "j1", "pid": "7", "log_path": "l"}, 300, None)
        await app.sandboxes.reap_idle()
        assert stopped == ["sb2"]
        app.db.run("UPDATE agents SET last_active_at=?, status='waiting'", LONG_AGO)
        for _ in range(5):
            app.orch.watchdog()                              # waiting for a job is not being stuck
        assert not got(app, c["worker"], "nudge") and not got(app, c["director"], "nudge")
        await app.jobs.poll()
        assert not got(app, c["worker"], "job_finished")
        state[:] = ["done", 3, "loss=0.1"]
        app.jobs._last = 0
        await app.jobs.poll()
        told = got(app, c["worker"], "job_finished")
        assert len(told) == 1 and "exit code 3" in told[0]["body"] and "loss=0.1" in told[0]["body"]
        assert agent(app, c["worker"])["status"] == "queued" and not app.jobs.keeps_alive(busy["id"])
    asyncio.run(scenario())


def test_a_job_lost_with_its_sandbox_is_reported_to_whoever_holds_the_seat_now(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    sb = sandbox_row(app, c["tid"])
    app.jobs.add(agent(app, c["worker"]), sb, "train", {"job": "j1", "pid": "7", "log_path": "l"}, 60, None)
    heir = app.lineage.succeed(agent(app, c["worker"]), "x" * 200)
    app.jobs.lost(sb["id"], "its sandbox was stopped")
    assert "LOST" in got(app, heir["id"], "job_finished")[0]["body"]


def test_the_job_wrapper_records_exit_codes_and_the_probe_reads_them(tmp_path):
    import subprocess
    from wardroom.sandbox_backends import background_script, job_probe, parse_job
    base = str(tmp_path)
    script = background_script(base, "echo \"it's $HOME\"; exit 5", ".wardroom/jobs/a.log", detach=True, base=base)
    pid = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=10).stdout.strip()
    for _ in range(50):
        out = subprocess.run(["sh", "-c", job_probe(f"{base}/.wardroom/jobs/a.log", pid)], capture_output=True, text=True).stdout
        if not out.startswith("running"):
            break
        time.sleep(0.1)
    assert parse_job(out)[:2] == ("done", 5) and "it's" in parse_job(out)[2]
    assert parse_job(subprocess.run(["sh", "-c", job_probe(f"{base}/none.log", "999999")], capture_output=True, text=True).stdout)[0] == "lost"


def test_crew_agents_can_set_a_wake_up_within_limits(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    assert not call(app, c["worker"], "schedule_wakeup", note="look again", delay_seconds=60)[1]
    assert call(app, c["worker"], "schedule_wakeup", note="x", delay_seconds=60, every_seconds=60)[1]
    assert call(app, c["worker"], "schedule_wakeup", note="x", delay_seconds=90_000)[1]
    app.orch.complete_task(agent(app, c["worker"]), "done")
    app.db.run("UPDATE schedules SET next_run_at=?", LONG_AGO)
    app.runtime._fire_schedules()                            # its work is over: the wake-up goes, and it is not woken
    assert not app.db.all("SELECT * FROM schedules") and not got(app, c["worker"], "wakeup")


# ------------------------------------------------------------------ memory
def context(app, aid):
    return app.runtime._context(agent(app, aid))


def test_the_first_decision_binds_the_last_agent_in_every_mission(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    for i in range(30):
        assert not call(app, c["worker"], "decision_record", title=f"Choice {i}", content=f"Use option {i}.")[1]
    for i in range(30):
        call(app, c["worker"], "memory_save", kind="memory", scope="mission", title=f"Note {i}", content="x")
    call(app, c["worker"], "bequeath", lessons=[{"action": "add", "scope": "mission", "title": "tip", "content": "small tip"}])
    assert len(app.store.memory_list(scope="mission", mission_id=c["mid"])) == 31          # nothing was pushed out
    later = crew(app, tid=c["tid"])
    text = context(app, later["worker"])
    assert all(f"**Choice {i}**" in text for i in range(30))
    assert all(f"**Note {i}**" in context(app, app.store.create_agent(c["tid"], "engineer", mission_id=c["mid"])["id"]) for i in (0, 29))
    other = crew(app)                                                                       # another thread's are its own
    assert "Choice 0" not in context(app, other["worker"])


def test_a_changed_decision_replaces_the_old_one_and_reaches_those_at_work(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, workers=3)
    a, b, other = c["workers"]
    old = call(app, a, "decision_record", title="Orders API", content="page numbers")[0]
    assert call(app, a, "decision_record", title="orders api", content="cursors")[1]        # not two in force at once
    app.db.run("UPDATE inbox SET delivered_at=?", now())
    app.db.run("UPDATE agents SET status='waiting'")
    new = call(app, a, "decision_record", title="Orders API", content="cursors", supersedes=old["id"], affects=["w1"])[0]
    assert agent(app, b)["status"] == "queued" and agent(app, other)["status"] == "waiting"
    assert all("cursors" in got(app, x, "decision")[-1]["body"] and "page numbers" in got(app, x, "decision")[-1]["body"]
               for x in (b, other, c["director"]))
    text = context(app, b)
    assert "cursors" in text and "page numbers" not in text
    assert call(app, a, "decision_record", title="x", content="y", supersedes=old["id"])[1] and new["supersedes"] == old["id"]
    found = call(app, b, "decision_search", query="api order", include_superseded=True)[0]
    assert [d["status"] for d in found] == ["superseded", "active"]
    judge = app.store.create_agent(c["tid"], "reviewer", mission_id=c["mid"])["id"]
    assert call(app, judge, "decision_record", title="x", content="y")[1]


def test_crew_notes_can_be_corrected_and_are_announced(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, workers=2)
    a, b = c["workers"]
    note = call(app, a, "memory_save", kind="memory", scope="mission", title="Port", content="8080")[0]
    assert "8080" in got(app, b, "mission_note")[0]["body"] and not got(app, a, "mission_note")
    assert not call(app, b, "memory_update", id=note["id"], content="9090")[1]
    assert "9090" in got(app, a, "mission_note")[0]["body"]
    assert call(app, b, "memory_delete", id=note["id"])[1]                                  # not its author
    assert not call(app, c["director"], "memory_delete", id=note["id"])[1]
    other = crew(app)
    theirs = call(app, other["worker"], "memory_save", kind="memory", scope="mission", title="x", content="y")[0]
    assert call(app, a, "memory_update", id=theirs["id"], content="z")[1]
    assert call(app, c["lead"], "memory_update", id=theirs["id"], content="z")[1]


def test_later_missions_find_what_earlier_ones_noted(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    call(app, c["worker"], "memory_save", kind="memory", scope="mission", title="Login tokens", content="Auth tokens expire hourly")
    call(app, c["worker"], "memory_save", kind="memory", scope="mission", title="Colours", content="Blue")
    later = crew(app, tid=c["tid"])
    for q in ("auth tokens", "token auth", "authentication expiry", "expired tokens"):
        assert [m["title"] for m in call(app, later["worker"], "memory_search", query=q, scope="mission")[0]] == ["Login tokens"], q
    assert call(app, crew(app)["worker"], "memory_search", query="auth tokens")[0] == "Nothing found."


def test_evidence_can_be_found_again(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, workers=2)
    w, peer = c["workers"]
    app.store.append_transcript(w, "assistant", [{"type": "tool_use", "id": "t", "name": "sandbox_exec", "input": {"command": "bench --seed 77"}}])
    app.store.append_transcript(w, "user", [{"type": "tool_result", "tool_use_id": "t", "content": "latency p99=412ms"}])
    assert "412ms" in call(app, w, "recall", query="p99 latency")[0][0]["text"]
    assert call(app, peer, "recall", query="p99 latency")[0] == "Nothing found."
    assert call(app, peer, "recall", query="p99=412ms", scope="mission")[0][0]["agent"] == agent(app, w)["name"]
    assert call(app, crew(app)["worker"], "recall", query="p99=412ms", scope="mission")[0] == "Nothing found."
    heir = app.lineage.succeed(agent(app, w), "x" * 200)
    assert "seed 77" in call(app, heir["id"], "consult_ancestors", query="seed 77")[0]["ancestors"][0]["snippets"][0]["text"]


def test_long_memories_are_never_cut_silently(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    call(app, c["lead"], "memory_save", kind="memory", scope="thread", title="long", content="x" * 4000 + "TAIL")
    assert "memory_search has it in full" in context(app, c["worker"])


# ------------------------------------------------------------------ outgrowing a context
def no_ceilings(app):
    app.apply_global_settings({"limits": {"daily_budget_usd": 0, "mission_budget_usd": 0}})


def test_a_long_turn_is_asked_to_hand_over_before_it_outgrows_its_context(tmp_path):
    async def scenario():
        app = make_app(tmp_path)
        no_ceilings(app)
        c = crew(app)
        asked_at = []

        def reply(n):
            if app.store.agent_state(c["worker"]).get("elder"):
                asked_at.append(n)
                if len(asked_at) > 2:
                    return uses(n, "bequeath", lessons=[], testament="t" * 300)
            return uses(n, tokens=20_000 + 3000 * n) if n < 300 else says()
        app.provider = Provider(reply)
        app.store.push(c["worker"], "task_assignment", "go")
        await app.runtime._guarded_turn(c["worker"])
        assert agent(app, c["worker"])["status"] == "retired" and app.provider.n < 50
        heir = app.store.living_heir(c["worker"])
        assert task(app, "w0")["assignee_agent_id"] == heir["id"] and "t" * 300 in got(app, heir["id"], "inheritance")[0]["body"]
    asyncio.run(scenario())


def test_a_compacted_agent_is_asked_however_small_it_now_is_and_replaced_if_it_never_answers(tmp_path):
    async def scenario():
        app = make_app(tmp_path)
        no_ceilings(app)
        c = crew(app)

        def reply(n):
            out = uses(n, tokens=20_000)
            if n == 5:
                out.content.insert(0, {"type": "compaction", "content": "summary"})
            return out
        app.provider = Provider(reply)
        app.store.push(c["worker"], "task_assignment", "go")
        await app.runtime._guarded_turn(c["worker"])
        assert agent(app, c["worker"])["status"] == "retired"
        assert any("have not yet" in r["body"] for r in got(app, c["worker"], "notice"))
        assert app.store.living_heir(c["worker"])["status"] == "queued"
    asyncio.run(scenario())


def test_a_judge_is_told_to_write_its_findings_down_instead(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, role="reviewer")
    app.store.patch_agent_state(c["worker"], compacted=True)
    for _ in range(5):
        app.lineage.mid_turn(c["worker"])
    assert len(got(app, c["worker"], "notice")) == 1 and agent(app, c["worker"])["status"] != "retired"


def test_a_turn_that_uses_up_its_calls_goes_on_and_is_reported(tmp_path, monkeypatch):
    async def scenario():
        monkeypatch.setattr(rt, "MAX_MODEL_CALLS_PER_TURN", 5)
        app = make_app(tmp_path)
        no_ceilings(app)
        c = crew(app)
        app.provider = Provider(lambda n: uses(n))
        app.store.push(c["worker"], "task_assignment", "go")
        for _ in range(2):
            await app.runtime._guarded_turn(c["worker"])
            assert agent(app, c["worker"])["status"] == "queued" and not agent(app, c["worker"])["error"]
        assert "10 model calls" in got(app, c["director"], "task_update")[0]["body"]
    asyncio.run(scenario())
