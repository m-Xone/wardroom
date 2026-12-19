"""Lineage end to end on the scripted provider: a lead that grows old, a director and a specialist that hand over
in the middle of a mission, and a second mission whose crew inherits what the first one learned."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402
from wardroom.db import LOCAL, now  # noqa: E402
from wardroom.llm import LLMResult  # noqa: E402

from helpers_lineage import families, first_message, items, memory, settled, state  # noqa: E402
from test_pipeline import agent_messages, assert_valid_transcript, run, until  # noqa: E402

WORK = "Please research and build a prototype of a tide calculator"


def tool_calls(app: App, agent_id: str) -> list[str]:
    out = []
    for row in app.db.all("SELECT content FROM transcript WHERE agent_id=? AND role='assistant' ORDER BY seq", agent_id):
        out += [b["name"] for b in json.loads(row["content"]) if b.get("type") == "tool_use"]
    return out


def received(app: App, agent_id: str) -> str:
    """Everything an agent was sent in its first message: its session context and the items delivered with it."""
    row = app.db.one("SELECT content FROM transcript WHERE agent_id=? ORDER BY seq LIMIT 1", agent_id)
    return "\n".join(b.get("text", "") for b in json.loads(row["content"]))


def notices(app: App, tid: str) -> list[dict]:
    return [json.loads(r["meta"]) for r in app.db.all("SELECT meta FROM messages WHERE thread_id=? AND role='notice' ORDER BY seq", tid)]


async def finished_mission(app: App, tid: str, n: int = 1) -> dict:
    done = lambda: app.db.all("SELECT * FROM missions WHERE thread_id=? AND status='done' ORDER BY created_at", tid)
    missions = await until(lambda: len(done()) >= n and done(), timeout=90, what=f"mission {n} to finish")
    await settled(app, timeout=60)
    return missions[n - 1]


def test_a_lead_grows_old_and_its_heir_takes_the_thread_over(tmp_path):
    async def scenario(app: App):
        app.apply_global_settings({"limits": {"lifespan_tokens": 1}})
        thread = app.store.create_thread("Long thread")
        tid, old = thread["id"], thread["lead_agent_id"]
        app.post_user_message(tid, "hello there")
        await until(lambda: len(agent_messages(app, tid)) == 1, what="first reply")
        await settled(app)
        assert not app.store.agent_obj(old)["elder"]                    # no older than it was born: nothing to shed yet

        app.store.create_task(tid, "Send the weekly digest", kind="todo", status="ready", created_by=old)
        app.db.insert("schedules", {"id": "sc_e2e", "thread_id": tid, "agent_id": old, "note": "digest", "next_run_at": now(86400),
                                    "every_seconds": None, "created_at": now()})
        app.store.push(old, "wakeup", "Check the nightly build", sender="schedule", delay=3600)      # queued, not yet due
        app.post_user_message(tid, "remember " + "the build listens on port 8443 and nowhere else. " * 200)
        heir = await until(lambda: app.db.one("SELECT * FROM agents WHERE thread_id=? AND role='lead' AND id != ?", tid, old),
                           what="the heir to be born")
        await settled(app)

        was, heir = app.store.agent_row(old), app.store.agent_row(heir["id"])
        assert (was["status"], was["heir_id"], state(app, old)["elder_reason"]) == ("retired", heir["id"], "age")
        assert was["testament"].startswith("Handover from Lead (scripted).") and was["retired_at"]
        assert (heir["name"], heir["generation"], heir["parent_id"], heir["status"]) == ("Lead II", 2, old, "idle")
        assert app.store.thread_obj(tid)["lead_agent_id"] == heir["id"]
        assert app.db.val("SELECT agent_id FROM schedules WHERE id='sc_e2e'") == heir["id"]
        assert [i["body"] for i in items(app, heir["id"], "wakeup") if not i["delivered_at"]] == ["Check the nightly build"]
        assert tool_calls(app, old) == ["memory_save", "bequeath"] and tool_calls(app, heir["id"]) == []
        assert agent_messages(app, tid) == ["(mock model) You said: hello there", "Noted. I'll remember that across threads."]
        assert {"kind": "succession", "from_agent_id": old, "to_agent_id": heir["id"]} in notices(app, tid)

        got = received(app, heir["id"])                                  # its session context, then what it inherited
        assert got.startswith("<session_context>\nYou are Lead II (role: lead)") and '<item kind="inheritance" from="Lead"' in got
        for expected in ("## Testament from Lead\nHandover from Lead (scripted).", "after a long session",
                         "] hello there", "] (mock model) You said: hello there", "] Noted. I'll remember that across threads.",
                         "## Questions you have open to the user\n(none)", "## Open missions\n(none)", "[ready] Send the weekly digest"):
            assert expected in got, expected

        # The retired lead is never woken again: what is sent to it, and what the user says next, reach the heir.
        turns = was["turns"]
        app.store.push(old, "message", "FYI: nothing to report", sender="Director (director)")
        await until(lambda: app.store.agent_row(heir["id"])["turns"] == 2, what="the heir to read it")
        app.post_user_message(tid, "are you still there?")
        await until(lambda: len(agent_messages(app, tid)) == 3, what="a reply from the heir")
        await settled(app)
        last = app.db.one("SELECT agent_id, content FROM messages WHERE thread_id=? AND role='agent' ORDER BY seq DESC", tid)
        assert (last["agent_id"], last["content"]) == (heir["id"], "(mock model) You said: are you still there?")
        assert (app.store.agent_row(old)["turns"], app.store.agent_row(old)["status"]) == (turns, "retired")
        # The heir started light, so it is not asked to hand over in its turn: the line has two leads, not twenty.
        assert app.db.val("SELECT COUNT(*) FROM agents WHERE thread_id=? AND role='lead'", tid) == 2
        assert not app.store.agent_obj(heir["id"])["elder"] and app.store.agent_obj(heir["id"])["age"]["lifespan"] == 1
        for agent_id in (old, heir["id"]):
            assert_valid_transcript(app, agent_id)
    run(tmp_path, scenario)


class Stubborn:
    """A model that answers every wake in two words and never hands anything over."""
    mode = "mock"

    def credentials(self) -> dict:
        return {"present": True, "source": "mock", "kind": "none", "detail": ""}

    async def complete(self, req, on_delta) -> LLMResult:
        return LLMResult([{"type": "text", "text": "Carrying on."}], "end_turn", {"input_tokens": 10, "output_tokens": 5}, req.model)


def test_an_elder_that_ignores_the_request_is_succeeded_after_two_more_turns(tmp_path):
    async def scenario(app: App):
        app.provider = Stubborn()
        thread = app.store.create_thread("Stubborn")
        tid, old = thread["id"], thread["lead_agent_id"]
        app.post_user_message(tid, "hello")
        await until(lambda: len(agent_messages(app, tid)) == 1, what="first reply")
        await settled(app)
        app.lineage.retire_by_user(old)                                  # its second turn: it reads the request and carries on
        await until(lambda: app.store.agent_row(old)["turns"] == 2, what="the turn that ignores the request")
        await settled(app)
        assert app.store.agent_obj(old)["elder"] and app.store.agent_row(old)["status"] == "idle"
        assert app.db.val("SELECT COUNT(*) FROM agents WHERE thread_id=?", tid) == 1
        app.post_user_message(tid, "still there?")                       # its third: the second it ends without a bequest
        heir = await until(lambda: app.db.one("SELECT * FROM agents WHERE thread_id=? AND id != ?", tid, old), what="the forced hand-over")
        await settled(app)
        was = app.store.agent_row(old)
        assert (was["status"], was["testament"], was["turns"], was["heir_id"]) == ("retired", None, 3, heir["id"])
        assert (heir["name"], heir["parent_id"]) == ("Lead II", old) and app.store.thread_obj(tid)["lead_agent_id"] == heir["id"]
        got = received(app, heir["id"])
        assert "## No testament" in got and "] still there?" in got and "] Carrying on." in got
        said = app.db.all("SELECT agent_id FROM messages WHERE thread_id=? AND role='agent' ORDER BY seq", tid)
        assert [m["agent_id"] for m in said] == [old, old, old, heir["id"]]       # the elder's last reply was still posted
        assert not app.store.agent_obj(heir["id"])["elder"] and tool_calls(app, old) == []
        for agent_id in (old, heir["id"]):
            assert_valid_transcript(app, agent_id)
    run(tmp_path, scenario)


class Leaver:
    """A model that hands over when asked and then does `afterwards`: say goodbye, or keep calling tools."""
    mode = "mock"

    def __init__(self, afterwards: str, during_first=None):
        self.afterwards, self.requests, self.during_first = afterwards, {}, during_first

    def credentials(self) -> dict:
        return {"present": True, "source": "mock", "kind": "none", "detail": ""}

    async def complete(self, req, on_delta) -> LLMResult:
        h = req.hints
        me = h["agent"]["id"]
        self.requests[me] = n = self.requests.get(me, 0) + 1
        if self.during_first and sum(self.requests.values()) == 1:       # something that happens while the first request is in flight
            self.during_first()
        usage = {"input_tokens": 10, "output_tokens": 5}
        if any(i["kind"] == "succession" for i in h["inbox"]):
            call = {"type": "tool_use", "id": f"toolu_{me}_{n}", "name": "bequeath", "input": {"lessons": [], "testament": "t" * 240}}
        elif h["agent"]["name"].endswith(" II") or self.afterwards == "goodbye":
            text = "[[silent]]" if h["agent"]["name"].endswith(" II") else "Over to my successor."
            return LLMResult([{"type": "text", "text": text}], "end_turn", usage, req.model)
        else:
            call = {"type": "tool_use", "id": f"toolu_{me}_{n}", "name": "todo_add", "input": {"title": f"Still here {n}"}}
        return LLMResult([call], "tool_use", usage, req.model)


def test_what_is_left_of_the_turn_after_a_hand_over(tmp_path):
    async def scenario(app: App):
        # A lead that says goodbye: its closing words are posted, as any lead's final text is.
        app.provider = Leaver("goodbye")
        polite = app.store.create_thread("Polite")
        old = polite["lead_agent_id"]
        app.lineage.retire_by_user(old)
        await until(lambda: app.store.agent_row(old)["status"] == "retired", what="the hand-over")
        await settled(app)
        said = app.db.all("SELECT agent_id, content FROM messages WHERE thread_id=? AND role='agent'", polite["id"])
        assert [(m["agent_id"], m["content"]) for m in said] == [(old, "Over to my successor.")]
        assert app.provider.requests[old] == 2 and app.store.agent_row(old)["status"] == "retired"

        # A lead that will not stop: every tool is refused once it has retired, and its turn is ended for it.
        app.provider = Leaver("cling")
        clingy = app.store.create_thread("Clingy")
        old = clingy["lead_agent_id"]
        app.lineage.retire_by_user(old)
        await until(lambda: app.store.agent_row(old)["status"] == "retired", what="the hand-over")
        await settled(app)
        was, heir = app.store.agent_row(old), app.store.agent_row(app.store.agent_row(old)["heir_id"])
        assert app.provider.requests[old] == 3                           # the bequest, then two more calls and no further
        assert (was["status"], was["error"], was["turns"], heir["status"], heir["turns"]) == ("retired", None, 1, "idle", 1)
        assert tool_calls(app, old) == ["bequeath", "todo_add", "todo_add"]
        assert app.db.val("SELECT COUNT(*) FROM tasks WHERE thread_id=? AND kind='todo'", clingy["id"]) == 0      # none took effect
        last = json.loads(app.db.one("SELECT content FROM transcript WHERE agent_id=? ORDER BY seq DESC", old)["content"])
        assert last[0]["is_error"] and "You have retired" in last[0]["content"]
        stops = [json.loads(e["data"])["stop"] for e in app.db.all("SELECT data FROM events WHERE type='agent.turn_finished' AND agent_id=?", old)]
        assert stops == ["end_turn"] and not agent_messages(app, clingy["id"])
        for agent_id in (old, heir["id"]):
            assert_valid_transcript(app, agent_id)
    run(tmp_path, scenario)


def test_a_spending_limit_hit_after_a_hand_over_is_not_passed_to_the_heir(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Ceiling")
        tid, old = thread["id"], thread["lead_agent_id"]
        # The daily ceiling is reached by the very request in which the lead hands over.
        app.provider = Leaver("cling", during_first=lambda: app.db.set_user_setting(LOCAL, "limits", {**app.store.limits(LOCAL), "daily_budget_usd": 0.00001}))
        app.lineage.retire_by_user(old)
        await until(lambda: app.store.agent_row(old)["status"] == "retired" and not app.runtime.turns, what="the hand-over")
        heir = app.store.agent_row(old)["heir_id"]
        assert app.provider.requests == {old: 1}                         # the ceiling stopped it before another call
        assert [n["kind"] for n in notices(app, tid)] == ["succession", "daily_limit"]
        # "Continue where you left off" is for an agent that will run again, and the retired one will not; its heir
        # must not be told to resume a turn it never had. It waits for the ceiling with its inheritance, like anyone.
        assert [i["kind"] for i in items(app, heir)] == ["inheritance"] and app.store.agent_row(heir)["turns"] == 0
        assert not [i for i in items(app, old) if not i["delivered_at"]]
        app.db.set_user_setting(LOCAL, "limits", {**app.store.limits(LOCAL), "daily_budget_usd": 0})
        app.runtime.poke()
        await until(lambda: app.store.agent_row(heir)["turns"] == 1, what="the heir to start once the ceiling lifts")
        await settled(app)
        assert app.store.agent_row(heir)["status"] == "idle" and app.store.agent_row(old)["status"] == "retired"
        for agent_id in (old, heir):
            assert_valid_transcript(app, agent_id)
    run(tmp_path, scenario)


def test_a_director_hands_over_mid_mission_and_the_mission_still_completes(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Director retires")
        tid = thread["id"]
        app.post_user_message(tid, WORK)
        await until(lambda: app.db.val("SELECT COUNT(*) FROM tasks WHERE thread_id=? AND kind='work'", tid) == 3, what="the plan")
        old = app.db.one("SELECT * FROM agents WHERE thread_id=? AND role='director'", tid)
        app.lineage.retire_by_user(old["id"])
        mission = await finished_mission(app, tid)

        directors = app.db.all("SELECT * FROM agents WHERE thread_id=? AND role='director' ORDER BY created_at, rowid", tid)
        assert [(d["name"], d["status"], d["generation"]) for d in directors] == [("Director", "retired", 1), ("Director II", "idle", 2)]
        heir = directors[1]
        assert mission["director_agent_id"] == heir["id"] and directors[0]["heir_id"] == heir["id"] and directors[0]["testament"]
        assert tool_calls(app, old["id"]) == ["plan_tasks", "bequeath"]
        assert tool_calls(app, heir["id"]) == ["complete_mission", "bequeath"]          # it closed the mission, then left its own legacy
        tasks = {t["key"]: t["status"] for t in app.db.all("SELECT key, status FROM tasks WHERE mission_id=? AND kind='work'", mission["id"])}
        assert tasks == {"research": "done", "build": "done", "report": "done"}
        got = received(app, heir["id"])
        assert "## Testament from Director" in got and "# Work order: " + WORK in got and "## The task board now" in got
        assert [n["kind"] for n in notices(app, tid)] == ["mission_started", "succession", "mission_finished"]
        assert "mission finished" in agent_messages(app, tid)[-1].lower()
        for a in app.db.all("SELECT id, name, status FROM agents WHERE thread_id=?", tid):
            assert a["status"] in ("idle", "retired"), a
            assert_valid_transcript(app, a["id"])
    run(tmp_path, scenario)


def test_a_specialist_hands_over_and_its_heir_finishes_the_task(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Engineer retires")
        tid = thread["id"]
        app.post_user_message(tid, WORK)
        old = await until(lambda: app.db.one(
            "SELECT a.* FROM agents a JOIN tasks t ON t.id = a.task_id WHERE a.thread_id=? AND a.role='engineer' AND t.status='running'",
            tid), timeout=60, what="the engineer to start")
        app.lineage.retire_by_user(old["id"])
        mission = await finished_mission(app, tid)

        engineers = app.db.all("SELECT * FROM agents WHERE thread_id=? AND role='engineer' ORDER BY created_at, rowid", tid)
        assert [(e["name"], e["status"], e["generation"]) for e in engineers] == [("Engineer 1", "retired", 1), ("Engineer 1 II", "idle", 2)]
        heir = engineers[1]
        build = app.db.one("SELECT * FROM tasks WHERE mission_id=? AND key='build'", mission["id"])
        assert (build["status"], build["assignee_agent_id"]) == ("done", heir["id"]) and heir["task_id"] == build["id"]
        assert "complete_task" not in tool_calls(app, old["id"]) and tool_calls(app, old["id"])[-1] == "bequeath"
        assert tool_calls(app, heir["id"]) == ["sandbox_exec", "complete_task", "bequeath"]
        got = received(app, heir["id"])
        assert "## Testament from Engineer 1" in got and "# Your task (build): Build and run a prototype" in got
        assert "it is yours to finish (attempt 1)" in got and "# Results of the tasks yours depends on" in got
        assert state(app, heir["id"])["legacy_asked"] and "legacy_asked" not in state(app, old["id"])
        assert not [i for i in items(app, old["id"]) if not i["delivered_at"]]
        for a in app.db.all("SELECT id, status FROM agents WHERE thread_id=?", tid):
            assert a["status"] in ("idle", "retired"), a
            assert_valid_transcript(app, a["id"])
    run(tmp_path, scenario)


def test_a_second_mission_inherits_what_the_first_one_learned(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Two missions")
        tid = thread["id"]
        app.post_user_message(tid, WORK)
        first = await finished_mission(app, tid)
        app.post_user_message(tid, "Please research and build a second prototype, for river levels")
        second = await finished_mission(app, tid, n=2)

        def member(mission: dict, role: str) -> dict:
            return app.db.one("SELECT * FROM agents WHERE mission_id=? AND role=? ORDER BY created_at, rowid", mission["id"], role)

        for role in ("director", "researcher", "engineer", "writer"):
            elder, younger = member(first, role), member(second, role)
            assert (elder["generation"], elder["parent_id"]) == (1, None), role
            assert (younger["generation"], younger["parent_id"]) == (2, elder["id"]), role
            assert "What your predecessors learned" not in first_message(app, elder["id"])       # the first of its line
            text = first_message(app, younger["id"])
            assert "## What your predecessors learned" in text and "### For your role everywhere" in text and "### For this thread" in text
            left = app.db.all("SELECT id, title, scope FROM memory WHERE agent_id=? ORDER BY rowid", elder["id"])
            assert [m["scope"] for m in left] == ["family", "thread"], role
            for m in left:
                assert f"- [{m['id']}] **{m['title']}**: " in text and f"(from {elder['name']}, generation 1; new, unproven)" in text
            assert state(app, younger["id"])["estate_ids"] == [m["id"] for m in left]
            # ... and judged it in its turn: it kept the first lesson it was given, and added its own.
            kept = memory(app, left[0]["id"])
            assert kept["stats"] == {"kept": 1, "revised": 0, "dropped": 0} and kept["status"] == "active"
            assert [e["agent_name"] for e in app.store.memory_history(left[0]["id"])] == [elder["name"], younger["name"]]
            assert state(app, younger["id"])["bequest"] == {"kept": 1, "added": 2}
        assert families(app).family("researcher")["agents"][0]["bequest"] == {"added": 2, "kept": 0, "revised": 0, "dropped": 0}
        engineers = next(f for f in families(app).families()["families"] if f["role"] == "engineer")
        assert (engineers["agents"], engineers["living"], engineers["generations"], engineers["lessons"]) == (2, 2, 2, {"family": 2, "thread": 2})
        for a in app.db.all("SELECT id, status FROM agents WHERE thread_id=?", tid):
            assert a["status"] == "idle", a
            assert_valid_transcript(app, a["id"])
    run(tmp_path, scenario)
