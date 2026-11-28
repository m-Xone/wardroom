"""The `bequeath` tool: every rule of a bequest, and the short turn an agent gets to make one."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402
from wardroom.llm import LLMResult  # noqa: E402

from helpers_lineage import call, crew, history, items, lesson, memory, settled, state  # noqa: E402
from test_pipeline import assert_valid_transcript, make_app, run  # noqa: E402

ADD = {"action": "add", "scope": "family", "title": "A new lesson", "content": "What a successor would get wrong."}


def stats(app: App, memory_id: str) -> dict:
    return json.loads(app.store.memory_row(memory_id)["stats"])


def bequeath(app: App, agent_id: str, *lessons: dict, **extra):
    return call(app, agent_id, "bequeath", lessons=list(lessons), **extra)


def second_generation(app: App, c: dict) -> str:
    """An engineer of generation 2 on the same mission (its parent has bequeathed)."""
    assert not bequeath(app, c["worker"])[1]
    task = app.store.create_task(c["tid"], "More work", mission_id=c["mid"], role="engineer", status="running")
    heir = app.store.create_agent(c["tid"], "engineer", mission_id=c["mid"], task_id=task["id"])
    app.db.update("tasks", task["id"], assignee_agent_id=heir["id"])
    assert heir["generation"] == 2
    return heir["id"]


@pytest.mark.parametrize("lessons, problem", [
    ([ADD, {**ADD, "title": "b"}, {**ADD, "title": "c"}, {**ADD, "title": "d"}], "at most 3 lessons"),
    ([{**ADD, "title": "t" * 101}], "the limit is 100"),
    ([{**ADD, "content": "c" * 701}], "the limit is 700"),
    ([{"action": "revise", "id": "KEPT", "content": "c" * 701}], "the limit is 700"),
    ([{"action": "keep"}], "'keep' needs the id"),
    ([{"action": "drop", "id": "  "}], "'drop' needs the id"),
    ([{"action": "revise", "id": "KEPT"}], "'revise' needs the new content"),
    ([{**ADD, "title": ""}], "needs a title and content"),
    ([{**ADD, "content": ""}], "needs a title and content"),
    ([{**ADD, "scope": "global"}], "needs a scope"),
    ([{k: v for k, v in ADD.items() if k != "scope"}], "needs a scope"),
    ([{"action": "praise", "id": "KEPT"}], "action must be one of"),
    (["keep everything"], "action must be one of"),
    ([{"action": "keep", "id": 7}], "'id' must be a string"),
])
def test_a_malformed_or_oversized_bequest_applies_nothing(tmp_path, lessons, problem):
    app = make_app(tmp_path)
    c = crew(app)
    kept = lesson(app, "engineer", "Would be kept")
    swap = lambda e: {**e, "id": kept["id"]} if isinstance(e, dict) and e.get("id") == "KEPT" else e
    # A valid verdict in the same call must not be recorded either.
    text, err = bequeath(app, c["worker"], {"action": "keep", "id": kept["id"]}, *[swap(e) for e in lessons])
    assert err and problem in text
    assert stats(app, kept["id"]) == {} and history(app, kept["id"]) == ["created"]
    assert len(app.store.memory_list(status="all")) == 1 and "bequeathed_at" not in state(app, c["worker"])


def test_the_limits_are_inclusive_and_an_empty_bequest_counts(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    out, err = bequeath(app, c["worker"], {**ADD, "title": "t" * 100, "content": "c" * 700},
                        {**ADD, "title": "second"}, {**ADD, "title": "third"})
    assert not err and len(out["recorded"]) == 3 and out["refused"] == [] and out["displaced"] == []
    out, err = bequeath(app, c["director"])
    assert not err and out == {"recorded": [], "refused": [], "displaced": [], "note": "Recorded: nothing to pass on."}
    assert state(app, c["director"])["bequeathed_at"] and state(app, c["director"])["bequest"] == {}
    assert call(app, c["worker"], "bequeath")[1] is True                           # `lessons` itself is required
    events = app.db.all("SELECT data FROM events WHERE type='lineage.changed' ORDER BY id")
    assert [json.loads(e["data"]) for e in events] == [{"role": "engineer", "thread_id": c["tid"]}, {"role": "director", "thread_id": c["tid"]}]


def test_keep_revise_and_drop_build_the_track_record(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    kept, revised, dropped = (lesson(app, "engineer", t, content=f"{t}, old wording") for t in ("Kept", "Revised", "Dropped"))
    app.db.update("memory", dropped["id"], stats='{"kept":1}')
    heir = second_generation(app, c)
    out, err = bequeath(app, heir, {"action": "keep", "id": kept["id"], "why": "It caught a real bug."},
                        {"action": "revise", "id": revised["id"], "content": "Sharper wording.", "title": "Revised title"},
                        {"action": "drop", "id": dropped["id"]})
    assert not err and out["refused"] == [] and [r["action"] for r in out["recorded"]] == ["keep", "revise", "drop"]
    assert stats(app, kept["id"]) == {"kept": 1, "revised": 0, "dropped": 0, "last_generation": 2}
    event = app.store.memory_history(kept["id"])[-1]
    assert (event["op"], event["agent_id"], event["agent_name"], event["generation"], event["note"]) == \
        ("kept", heir, "Engineer 2", 2, "It caught a real bug.")
    after = memory(app, revised["id"])
    assert (after["title"], after["content"], after["stats"]) == ("Revised title", "Sharper wording.", {"kept": 0, "revised": 1, "dropped": 0})
    assert after["updated_at"] >= revised["updated_at"] and stats(app, revised["id"])["last_generation"] == 2
    event = app.store.memory_history(revised["id"])[-1]
    assert (event["op"], event["before"]) == ("revised", "Revised, old wording")
    # dropped once against one keep: still active. Dropped again: more drops than keeps, so it is retired.
    assert memory(app, dropped["id"])["status"] == "active" and stats(app, dropped["id"])["dropped"] == 1
    assert state(app, heir)["bequest"] == {"kept": 1, "revised": 1, "dropped": 1}
    out, _ = bequeath(app, c["workers"][0], {"action": "drop", "id": dropped["id"], "why": "Misled me."})
    assert out["recorded"] == [{"action": "drop", "id": dropped["id"], "title": "Dropped", "retired": "dropped by successors"}]
    gone = memory(app, dropped["id"])
    assert (gone["status"], gone["retired_reason"], gone["stats"]) == ("retired", "dropped by successors", {"kept": 1, "revised": 0, "dropped": 2})
    assert history(app, dropped["id"]) == ["created", "dropped", "dropped", "retired"]
    assert dropped["id"] not in [m["id"] for m in app.store.memory_list(role="engineer")]


def test_entries_that_cannot_apply_are_refused_one_by_one(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    other = crew(app, title="Other")
    mine = lesson(app, "engineer", "Mine to judge")
    retired = lesson(app, "engineer", "Already retired")
    app.store.memory_update(retired["id"], status="retired")
    targets = {
        "this is not a lesson of your role": [lesson(app, "writer", "For writers")["id"],
                                              lesson(app, "engineer", "Other thread", scope="thread", thread_id=other["tid"])["id"],
                                              app.store.memory_create(kind="memory", scope="global", title="About the user")["id"],
                                              call(app, other["worker"], "memory_save", kind="memory", scope="mission", title="Theirs", content="x")[0]["id"]],
        "already been retired": [retired["id"]],
        "no item with this id": ["me_doesnotexist"],
    }
    entries = [{"action": "keep", "id": i} for ids in targets.values() for i in ids]
    out, err = bequeath(app, c["worker"], *entries, {"action": "keep", "id": mine["id"]})
    assert not err and out["recorded"] == [{"action": "keep", "id": mine["id"], "title": "Mine to judge"}]    # the rest still applies
    reasons = {r["id"]: r["reason"] for r in out["refused"]}
    for reason, ids in targets.items():
        assert all(reason in reasons[i] for i in ids), reason
    assert app.db.val("SELECT COUNT(*) FROM memory_events WHERE op='kept' AND memory_id != ?", mine["id"]) == 0

    # One verdict per agent per lesson, and an author does not endorse its own lesson.
    out, _ = bequeath(app, c["worker"], {"action": "keep", "id": mine["id"]}, {"action": "drop", "id": mine["id"]})
    assert out["recorded"] == [] and all("already recorded your verdict" in r["reason"] for r in out["refused"])
    assert stats(app, mine["id"])["kept"] == 1 and history(app, mine["id"]) == ["created", "kept"]
    own = bequeath(app, c["worker"], ADD)[0]["recorded"][0]["id"]
    out, _ = bequeath(app, c["worker"], {"action": "keep", "id": own})
    assert out["recorded"] == [] and "you wrote this one" in out["refused"][0]["reason"]
    note = call(app, c["director"], "memory_save", kind="memory", scope="mission", title="Crew note", content="x")[0]["id"]
    assert bequeath(app, c["worker"], {"action": "keep", "id": note})[0]["recorded"][0]["id"] == note          # its own mission's item
    assert "not a lesson of your role" in bequeath(app, c["lead"], {"action": "keep", "id": note})[0]["refused"][0]["reason"]


def test_a_locked_lesson_can_be_kept_but_not_changed_or_dropped(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, workers=2)
    locked = lesson(app, "engineer", "Locked by the user", content="exact words", locked=True)
    out, err = bequeath(app, c["workers"][0], {"action": "revise", "id": locked["id"], "content": "my words"},
                        {"action": "drop", "id": locked["id"]}, {"action": "keep", "id": locked["id"]}, ADD)
    assert not err and [r["action"] for r in out["recorded"]] == ["keep", "add"]
    assert [(r["action"], r["id"]) for r in out["refused"]] == [("revise", locked["id"]), ("drop", locked["id"])]
    assert all("locked by the user" in r["reason"] for r in out["refused"])
    after = memory(app, locked["id"])
    assert (after["content"], after["status"], after["stats"]) == ("exact words", "active", {"kept": 1, "revised": 0, "dropped": 0})
    assert history(app, locked["id"]) == ["created", "kept"]
    with pytest.raises(ValueError, match="locked"):                                # the store refuses it as well
        app.store.memory_verdict(locked["id"], "drop", app.store.agent_row(c["workers"][1]))


def test_an_added_lesson_takes_the_callers_role_and_the_scope_it_names(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    heir = second_generation(app, c)
    out, err = bequeath(app, heir, {**ADD, "why": "Lost a day to this."}, {**ADD, "scope": "thread", "title": "Thread lesson"},
                        {**ADD, "scope": "mission", "title": "Mission note"})
    assert not err and [(r["action"], r["scope"]) for r in out["recorded"]] == [("add", "family"), ("add", "thread"), ("add", "mission")]
    again = bequeath(app, c["worker"], {**ADD, "title": " a NEW lesson "})[0]          # the same title, from a colleague
    assert again["recorded"] == [] and "already holds a lesson with this title" in again["refused"][0]["reason"]
    assert out["recorded"][0]["id"] in again["refused"][0]["reason"] and again["refused"][0]["title"] == "a NEW lesson"
    family, thread, mission = (memory(app, r["id"]) for r in out["recorded"])
    assert (family["kind"], family["scope"], family["role"], family["thread_id"], family["mission_id"]) == ("lesson", "family", "engineer", None, None)
    assert (thread["kind"], thread["scope"], thread["role"], thread["thread_id"], thread["mission_id"]) == ("lesson", "thread", "engineer", c["tid"], None)
    assert (mission["kind"], mission["scope"], mission["role"], mission["thread_id"], mission["mission_id"]) == ("memory", "mission", None, c["tid"], c["mid"])
    assert family["author"] == {"agent_id": heir, "name": "Engineer 2", "generation": 2} and family["source"] == "agent"
    assert family["source_ref"].startswith("task ") and stats(app, family["id"]) == {"last_generation": 2}
    created = app.store.memory_history(family["id"])[0]
    assert (created["op"], created["agent_name"], created["note"]) == ("created", "Engineer 2", "Lost a day to this.")
    assert state(app, heir)["bequest"] == {"added": 3}

    out, err = bequeath(app, c["lead"], {**ADD, "title": "For leads"}, {**ADD, "scope": "mission", "title": "No mission"})
    assert not err and memory(app, out["recorded"][0]["id"])["role"] == "lead"         # the lead's role is `lead`
    assert "not on a mission" in out["refused"][0]["reason"] and len(out["recorded"]) == 1


def test_a_full_estate_makes_room_by_retiring_its_weakest_lesson(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"estate_size": 3}})
    c = crew(app)
    strong = lesson(app, "engineer", "Strong", kept=3)
    weak = lesson(app, "engineer", "Weak", kept=1)
    weakest_but_locked = lesson(app, "engineer", "Weakest, locked", locked=True)
    elsewhere = [lesson(app, "writer", "Writers' lesson"), lesson(app, "engineer", "Thread lesson", scope="thread", thread_id=c["tid"])]
    out, err = bequeath(app, c["worker"], ADD)
    new = out["recorded"][0]["id"]
    assert not err and out["displaced"] == [{"id": weak["id"], "title": "Weak", "by": new}]
    gone = memory(app, weak["id"])
    assert (gone["status"], gone["retired_reason"]) == ("retired", "displaced by a newer lesson")
    event = app.store.memory_history(weak["id"])[-1]
    assert (event["op"], event["agent_name"]) == ("displaced", "Engineer 1") and new in event["note"]
    active = {m["id"] for m in app.store.memory_list(scope="family", role="engineer")}
    assert active == {strong["id"], weakest_but_locked["id"], new}                    # still three: the cap holds
    assert all(memory(app, m["id"])["status"] == "active" for m in elsewhere)         # other buckets are not touched

    # Nothing left that may make room: the lesson just added is the only one neither locked nor pinned, and it is
    # protected within its own bequest only.
    app.store.memory_update(strong["id"], pinned=True)
    out, _ = bequeath(app, c["director"], {**ADD, "scope": "family", "title": "Directors have their own bucket"})
    assert out["displaced"] == [] and out["refused"] == []
    out, _ = bequeath(app, c["worker"], {**ADD, "title": "Second"})
    assert out["displaced"] == [{"id": new, "title": "A new lesson", "by": out["recorded"][0]["id"]}]
    app.store.memory_update(out["recorded"][0]["id"], locked=True)
    out, _ = bequeath(app, c["worker"], {**ADD, "title": "Third"})
    assert out["recorded"] == [] and out["displaced"] == [] and "nothing in it can make room" in out["refused"][0]["reason"]
    assert len(app.store.memory_list(scope="family", role="engineer")) == 3


def test_lessons_added_together_do_not_displace_one_another(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"estate_size": 3}})
    c = crew(app)
    first, second, third = (lesson(app, "engineer", f"Proven {n}", scope="thread", thread_id=c["tid"], kept=n) for n in (3, 2, 1))
    out, err = bequeath(app, c["worker"], {**ADD, "scope": "thread", "title": "New one"}, {**ADD, "scope": "thread", "title": "New two"})
    assert not err and [d["id"] for d in out["displaced"]] == [third["id"], second["id"]]
    active = [m["title"] for m in app.store.memory_list(scope="thread", thread_id=c["tid"], role="engineer")]
    assert sorted(active) == ["New one", "New two", "Proven 3"]

    for n in range(3):                                                             # the mission's notes are capped the same way
        call(app, c["director"], "memory_save", kind="memory", scope="mission", title=f"Note {n}", content="x")
    oldest = app.store.memory_list(scope="mission", mission_id=c["mid"])[-1]
    out, _ = bequeath(app, c["worker"], {**ADD, "scope": "mission", "title": "What the crew needs"})
    assert [d["id"] for d in out["displaced"]] == [oldest["id"]] and oldest["title"] == "Note 0"
    assert len(app.store.memory_list(scope="mission", mission_id=c["mid"])) == 3


def test_a_testament_from_an_agent_that_is_not_handing_over_is_ignored(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    out, err = bequeath(app, c["worker"], ADD, testament="I am not retiring, but here is a note anyway. " * 10)
    assert not err and "testament was ignored" in out["note"] and "succession" not in out
    row = app.store.agent_row(c["worker"])
    assert row["status"] != "retired" and row["testament"] is None and row["heir_id"] is None


# ---------------------------------------------------------------------------------------------- the legacy turn

class Looper:
    """A model that calls a harmless tool on every request until `stop_after` requests have been made."""
    mode = "mock"

    def __init__(self, stop_after: int, during: dict | None = None):
        self.requests, self.stop_after, self.during = 0, stop_after, during or {}

    def credentials(self) -> dict:
        return {"present": True, "source": "mock", "kind": "none", "detail": ""}

    async def complete(self, req, on_delta) -> LLMResult:
        self.requests += 1
        if self.requests in self.during:               # something that happens while this request is in flight
            self.during[self.requests]()
        usage = {"input_tokens": 10, "output_tokens": 5}
        if self.requests > self.stop_after:
            return LLMResult([{"type": "text", "text": "Done."}], "end_turn", usage, req.model)
        return LLMResult([{"type": "tool_use", "id": f"toolu_{self.requests}", "name": "read_messages", "input": {}}],
                         "tool_use", usage, req.model)


def test_a_turn_woken_only_for_a_legacy_is_capped_at_six_model_calls(tmp_path):
    async def scenario(app: App):
        c = crew(app)
        app.db.update("tasks", c["task"], status="done")
        app.provider = Looper(stop_after=1000)
        assert app.lineage.ask_legacy(c["worker"], "task w0 is done")
        await settled(app)
        worker = app.store.agent_row(c["worker"])
        assert app.provider.requests == 6 and (worker["status"], worker["error"], worker["turns"]) == ("idle", None, 1)
        assert_valid_transcript(app, c["worker"])
        stops = [json.loads(e["data"])["stop"] for e in app.db.all("SELECT data FROM events WHERE type='agent.turn_finished'")]
        assert stops == ["end_turn"]

        app.provider = Looper(stop_after=9)                                        # any other turn runs as long as it needs
        app.store.push(c["worker"], "message", "One more thing.", sender="Director (director)")
        await settled(app)
        assert app.provider.requests == 10 and app.store.agent_row(c["worker"])["turns"] == 2

        # A legacy request that arrives alongside real work does not shorten the turn either.
        app.provider = Looper(stop_after=9)
        app.store.patch_agent_state(c["director"], legacy_asked=False)
        app.store.push(c["director"], "message", "Status?", sender="Lead (lead)", wake=False)
        assert app.lineage.ask_legacy(c["director"], "for the test")
        await settled(app)
        assert app.provider.requests == 10 and len(items(app, c["director"], "legacy")) == 1
        assert_valid_transcript(app, c["director"])

        # Nor does one that begins as a reflection and is handed real work part-way through.
        app.store.patch_agent_state(c["worker"], legacy_asked=False)
        app.provider = Looper(stop_after=9, during={2: lambda: app.store.push(
            c["worker"], "message", "While you are at it.", sender="Director (director)")})
        assert app.lineage.ask_legacy(c["worker"], "again, for the test")
        await settled(app)
        assert app.provider.requests == 10 and app.store.agent_row(c["worker"])["turns"] == 3
        assert_valid_transcript(app, c["worker"])
    run(tmp_path, scenario)
