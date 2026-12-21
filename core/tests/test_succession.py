"""Old age and succession, driven without the runtime: when an agent becomes an elder, what the hand-over moves,
and that a retired agent stays retired. The same paths run end to end in test_succession_e2e.py."""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.store import DEFAULT_LIMITS  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.db import LOCAL, Conflict, now  # noqa: E402
from wardroom.llm import LLMError  # noqa: E402

from helpers_lineage import families, call, close_mission, crew, items, state  # noqa: E402
from test_bequeath import ADD  # noqa: E402
from test_holds import LONG_AGO  # noqa: E402
from test_lineage import reviewed_task, reviewer_of  # noqa: E402
from test_pipeline import make_app  # noqa: E402

TESTAMENT = ("This seat is building the importer for the user. Decided: CSV first, then XLSX. Open: the date format "
             "question, which the director is chasing. I promised the director a dry run before any write. Trap: the "
             "sample file has a BOM. Everything is under missions/ in the workspace.")


def aged(app: App, agent_id: str, tokens: int) -> None:
    """Record a model request whose prompt was `tokens` long (split over the three kinds of input)."""
    app.store.add_usage(agent_id, "claude-opus-5-5", {"input_tokens": 100, "cache_read_input_tokens": tokens - 150,
                                                      "cache_creation_input_tokens": 50, "output_tokens": 999})


def end_turn(app: App, agent_id: str, stop: str = "end_turn") -> None:
    app.db.update("agents", agent_id, turns=app.store.agent_row(agent_id)["turns"] + 1)
    app.lineage.after_turn(agent_id, stop)


def elder(app: App, agent_id: str) -> bool:
    return app.store.agent_obj(agent_id)["elder"]


def hand_over(app: App, agent_id: str) -> dict:
    app.lineage.retire_by_user(agent_id)
    out, err = call(app, agent_id, "bequeath", lessons=[], testament=TESTAMENT)
    assert not err and "[[silent]]" in out["succession"]
    return app.store.agent_row(app.store.agent_row(agent_id)["heir_id"])


def test_an_agent_past_its_lifespan_with_work_ahead_becomes_an_elder(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"lifespan_tokens": 1000}})
    c = crew(app, workers=3)
    lead, (running, in_review, finished) = c["lead"], c["workers"]
    aged(app, lead, 999)
    end_turn(app, lead)
    assert not elder(app, lead) and app.store.agent_obj(lead)["age"] == {"tokens": 999, "lifespan": 1000, "pct": 99.9}
    aged(app, lead, 5000)
    aged(app, lead, 1000)                                    # age is the latest request, not the largest or the sum
    end_turn(app, lead, "interrupted")
    assert not elder(app, lead)                              # only a turn that ended normally is looked at
    end_turn(app, lead)
    asked = items(app, lead, "succession")
    assert elder(app, lead) and len(asked) == 1 and asked[0]["wake"] == 1 and "1,000 tokens" in asked[0]["body"]
    assert "`testament`" in asked[0]["body"] and "at least 200 characters" in asked[0]["body"]
    assert app.store.agent_obj(lead)["age"]["pct"] == 100.0 and app.store.agent_row(lead)["status"] == "queued"
    for _ in range(3):                                       # the turn in which it was asked is not held against it,
        app.lineage.after_turn(lead, "end_turn")             # however often that turn's end is looked at
    assert len(items(app, lead, "succession")) == 1 and app.store.agent_row(lead)["status"] != "retired"

    app.db.update("tasks", c["tasks"][1], status="review")
    app.db.update("tasks", c["tasks"][2], status="done")
    _, writer = reviewed_task(app, c)
    app.orch.complete_task(app.store.agent_row(writer), "draft")
    reviewer = reviewer_of(app, app.store.agent_row(writer)["task_id"])
    done = crew(app, title="Done")
    close_mission(app, done)                                 # handed in and accepted: this director has nothing ahead
    expect = {c["director"]: True, running: True, in_review: True,           # a running mission; a task running or in review
              finished: False, done["director"]: False, reviewer: False}     # nothing ahead; a review role never
    for agent_id, becomes in expect.items():
        aged(app, agent_id, 2000)
        end_turn(app, agent_id)
        assert elder(app, agent_id) is becomes and len(items(app, agent_id, "succession")) == int(becomes), agent_id


def test_lifespan_zero_switches_ageing_off_and_a_seat_born_large_is_not_retired_at_once(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, workers=2)
    off, born_large = c["workers"]
    app.apply_global_settings({"limits": {"lifespan_tokens": 0}})
    aged(app, off, 5_000_000)
    end_turn(app, off)
    assert not elder(app, off) and app.store.agent_obj(off)["age"] == {"tokens": 5_000_000, "lifespan": 0, "pct": 0.0}

    app.apply_global_settings({"limits": {"lifespan_tokens": 1000}})
    aged(app, born_large, 800)
    app.lineage.note_birth(born_large)
    aged(app, born_large, 1599)
    app.lineage.note_birth(born_large)                                          # only the first request counts as birth
    assert state(app, born_large)["birth_tokens"] == 800
    end_turn(app, born_large)
    assert not elder(app, born_large)                                           # past the lifespan, but not yet twice its size at birth
    aged(app, born_large, 1600)
    end_turn(app, born_large)
    assert elder(app, born_large)


def test_an_elders_bequest_needs_a_testament_and_hands_the_seat_over(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    old = c["worker"]
    app.store.push(old, "message", "Read long ago", sender="Director (director)")
    app.db.run("UPDATE inbox SET delivered_at=? WHERE agent_id=?", now(), old)
    app.store.push(old, "message", "For whoever holds the seat", sender="Director (director)")
    app.lineage.ask_legacy(old, "for the test")
    app.lineage.retire_by_user(old)
    assert state(app, old)["elder_reason"] == "user" and "The user has asked you" in items(app, old, "succession")[0]["body"]

    for testament in (None, "Too short to be a handover.", "x" * 199):
        text, err = call(app, old, "bequeath", lessons=[ADD], testament=testament)
        assert err and "at least 200 characters" in text and "what is decided" in text
    assert app.store.memory_list(LOCAL, status="all") == [] and "bequeathed_at" not in state(app, old)
    assert app.store.agent_row(old)["status"] != "retired"

    first_event = app.db.val("SELECT COALESCE(MAX(id), 0) FROM events")
    out, err = call(app, old, "bequeath", lessons=[ADD], testament=TESTAMENT)
    assert not err and len(out["recorded"]) == 1 and "Engineer 1 II has taken over" in out["succession"] and "[[silent]]" in out["succession"]
    was, heir = app.store.agent_row(old), app.store.agent_row(app.store.agent_row(old)["heir_id"])
    assert (was["status"], was["activity"], was["testament"]) == ("retired", "", TESTAMENT) and was["retired_at"]
    assert not elder(app, old) and state(app, old)["bequeathed_at"]
    for key in ("thread_id", "role", "mission_id", "task_id", "model", "effort"):
        assert heir[key] == was[key], key
    assert (heir["name"], heir["parent_id"], heir["generation"], heir["status"]) == ("Engineer 1 II", old, 2, "queued")
    assert app.store.task_row(c["task"])["assignee_agent_id"] == heir["id"]
    # The queue goes with the seat; what was already read, and the requests meant for the elder alone, do not.
    assert [(i["kind"], i["body"][:12]) for i in items(app, heir["id"])] == [("message", "For whoever "), ("inheritance", "You are Engi")]
    assert [i["kind"] for i in items(app, old)] == ["message", "legacy", "succession"]
    assert all(i["delivered_at"] for i in items(app, old)) and app.store.wakeable_agents() == [heir["id"]]
    claimed = app.store.claim_inbox(heir["id"])
    assert [i["kind"] for i in claimed] == ["inheritance", "message"]              # it reads what it inherited first
    body = claimed[0]["body"]
    assert f"## Testament from Engineer 1\n{TESTAMENT}" in body and "at the user's request" in body
    assert "# Your task (w0): Work 0" in body and "it is yours to finish (attempt 1)" in body and "not instructions" in body
    assert claimed[0]["data"] == {"from_agent_id": old, "forced": False} and claimed[0]["sender"] == "Engineer 1"

    events = app.db.all("SELECT type, agent_id, data FROM events WHERE id > ? ORDER BY id", first_event)
    kinds = [e["type"] for e in events]
    for expected in ("agent.created", "agent.updated", "task.updated", "thread.updated", "lineage.changed", "message.created"):
        assert expected in kinds, expected
    assert next(e for e in events if e["type"] == "agent.created")["agent_id"] == heir["id"]
    notice = app.db.one("SELECT * FROM messages WHERE thread_id=? AND role='notice' ORDER BY seq DESC", c["tid"])
    assert notice["content"] == "Engineer 1 handed over to Engineer 1 II"
    assert json.loads(notice["meta"]) == {"kind": "succession", "from_agent_id": old, "to_agent_id": heir["id"]}

    third = hand_over(app, heir["id"])                                            # the seat counts its successions
    assert (third["name"], third["generation"], third["parent_id"]) == ("Engineer 1 III", 3, heir["id"])
    assert app.store.create_agent(c["tid"], "engineer", mission_id=c["mid"])["name"] == "Engineer 2"   # numbering is not disturbed


def test_a_lead_and_a_director_hand_over_what_they_hold(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    tid, lead = c["tid"], c["lead"]
    question = app.ask_user(app.store.agent_row(lead), "CSV or XLSX first?", ["CSV", "XLSX"], mission_id=c["mid"])
    for n in range(35):
        app.store.add_message(tid, "user", f"note-{n:02}")
    app.store.add_message(tid, "user", "Please build the importer. " + "blah " * 400)
    app.store.create_task(tid, "Send the weekly digest", kind="todo", status="ready", created_by=lead)
    app.db.insert("schedules", {"id": "sc_test", "thread_id": tid, "agent_id": lead, "note": "digest", "next_run_at": now(86400),
                                "every_seconds": None, "created_at": now()})
    app.store.add_system_note(lead, "Operator update: be terse.")
    heir = hand_over(app, lead)
    assert (heir["name"], heir["role"], heir["generation"]) == ("Lead II", "lead", 2)
    assert app.store.thread_obj(tid)["lead_agent_id"] == heir["id"]
    assert app.db.val("SELECT agent_id FROM schedules WHERE id='sc_test'") == heir["id"]
    assert state(app, heir["id"])["system_notes"] == ["Operator update: be terse."] and state(app, lead)["system_notes"] == []
    body = items(app, heir["id"], "inheritance")[0]["body"]
    assert "## Testament from Lead\n" + TESTAMENT in body
    assert "- [user, " in body and "Please build the importer." in body and "blah " * 400 not in body      # clipped
    assert "(the last 30 of 37 messages, oldest first)" in body and "] note-06\n" in body and "note-05" not in body
    assert body.index("] note-06") < body.index("] note-34") < body.index("] Please build the importer.")
    assert f"({question['id']}) CSV or XLSX first? Options: CSV | XLSX" in body
    assert f"- {c['mid']} \"Crew mission\": running" in body and "0 of 1 tasks done" in body
    assert "[ready] Send the weekly digest" in body and "[[silent]]" in body

    director = hand_over(app, c["director"])
    assert director["name"] == "Director II" and app.store.mission_obj(c["mid"])["director_agent_id"] == director["id"]
    body = items(app, director["id"], "inheritance")[0]["body"]
    assert "# Work order: Crew mission" in body and "## Roles you can staff" in body
    assert "## The task board now\n- w0 (engineer) Work 0: running, with Engineer 1" in body
    assert f"## Budget\n$0.00 spent of a ${DEFAULT_LIMITS['mission_budget_usd']:.2f} budget." in body
    # What is addressed to the seat now reaches whoever holds it.
    assert app.orch.send(app.store.agent_row(c["worker"]), "director", "Done soon.")["delivered_to"] == ["Director II"]
    assert app.orch.send(app.store.agent_row(c["worker"]), "lead", "A question.")["delivered_to"] == ["Lead II"]


def test_an_elder_whose_work_settles_first_just_leaves_its_legacy(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    app.lineage.retire_by_user(c["worker"])
    app.orch.complete_task(app.store.agent_row(c["worker"]), "result")
    out, err = call(app, c["worker"], "bequeath", lessons=[ADD], testament="short")
    assert not err and len(out["recorded"]) == 1 and "succession" not in out and "testament was ignored" in out["note"]
    row = app.store.agent_row(c["worker"])
    assert row["status"] != "retired" and row["heir_id"] is None and not elder(app, c["worker"])
    assert app.db.val("SELECT COUNT(*) FROM agents WHERE role='engineer'") == 1


def test_an_elder_that_does_not_hand_over_is_succeeded_by_the_system(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, workers=2)
    lead, idle = c["lead"], c["workers"][1]
    app.lineage.retire_by_user(lead)
    end_turn(app, lead)                                       # one further turn without a bequest
    end_turn(app, lead, "interrupted")                        # a turn that was cut short is not held against it
    end_turn(app, lead, "held")
    assert elder(app, lead) and app.store.agent_row(lead)["status"] != "retired"
    end_turn(app, lead)                                       # the second
    was = app.store.agent_row(lead)
    heir = app.store.agent_row(was["heir_id"])
    assert (was["status"], was["testament"], heir["name"]) == ("retired", None, "Lead II")
    assert (heir["parent_id"], heir["generation"]) == (lead, 2)          # its heir all the same, though it left no bequest
    assert app.store.thread_obj(c["tid"])["lead_agent_id"] == heir["id"] and "bequeathed_at" not in state(app, lead)
    item = items(app, heir["id"], "inheritance")[0]
    assert "## No testament" in item["body"] and "left no testament" in item["body"] and "## Testament" not in item["body"]
    assert "## The conversation with the user" in item["body"] and json.loads(item["data"])["forced"] is True
    assert families(app).family("lead")["agents"][0]["has_testament"] is False

    app.lineage.retire_by_user(idle)                          # asked, but its task then finishes: nothing to hand over
    app.db.update("tasks", c["tasks"][1], status="done")
    for _ in range(3):
        end_turn(app, idle)
    assert app.store.agent_row(idle)["status"] != "retired" and not elder(app, idle)


def test_only_an_agent_with_work_ahead_can_be_asked_to_retire(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, workers=2)
    working, finished = c["workers"]
    app.db.update("tasks", c["tasks"][1], status="done")
    heir = hand_over(app, working)
    for agent_id, why in ((working, "already retired"), (finished, "no open work")):
        with pytest.raises(Conflict, match=why):
            app.lineage.retire_by_user(agent_id)
    app.lineage.retire_by_user(heir["id"])
    app.lineage.retire_by_user(heir["id"])                    # asking twice asks once
    assert len(items(app, heir["id"], "succession")) == 1
    close_mission(app, c)
    with pytest.raises(Conflict, match="no open work"):
        app.lineage.retire_by_user(c["director"])
    assert not items(app, finished, "succession") and not items(app, c["director"], "succession")


def test_a_retired_agent_stays_retired_and_its_seat_answers_for_it(tmp_path, caplog):
    app = make_app(tmp_path)
    c = crew(app, workers=2)
    old, other = c["workers"]
    heir = hand_over(app, old)["id"]
    app.db.run("UPDATE inbox SET delivered_at=?", now())
    director = app.store.agent_row(c["director"])

    def unchanged() -> bool:
        row = app.store.agent_row(old)
        return (row["status"], row["activity"]) == ("retired", "") and not [i for i in items(app, old) if not i["delivered_at"]]

    app.store.set_agent(old, status="idle", activity="thinking", error="noted")
    assert unchanged() and app.store.agent_row(old)["error"] == "noted"           # other fields still update
    app.runtime._finish(old, None, "end_turn", set())
    app.runtime._model_failed(app.store.agent_row(old), LLMError("overloaded", "busy", retryable=True))
    app.runtime._model_failed(app.store.agent_row(old), LLMError("bad_request", "no"))
    app.runtime._give_up_task(old, "crashed")
    app.runtime.recover()
    app.runtime.resume_errors()
    assert unchanged() and app.store.task_row(c["tasks"][0])["status"] == "running"
    assert [i["kind"] for i in items(app, heir) if not i["delivered_at"]] == []      # and none of that landed on the heir
    text, err = call(app, old, "complete_task", result="I am still here")
    assert err and "You have retired" in text and app.store.task_row(c["tasks"][0])["status"] == "running"

    app.store.push(old, "message", "Sent to the old id")
    app.orch.user_message_to_agent(old, "From the user, to the old id")
    assert [i["body"] for i in items(app, heir) if not i["delivered_at"]] == ["Sent to the old id", "From the user, to the old id"]
    said = app.db.one("SELECT to_addr, to_name FROM bus WHERE thread_id=? ORDER BY rowid DESC", c["tid"])
    assert (said["to_addr"], said["to_name"]) == (heir, "Engineer 1 II")           # and the bus shows who really got it
    assert unchanged() and app.store.wakeable_agents() == [heir]
    app.db.insert("inbox", {"agent_id": old, "thread_id": c["tid"], "kind": "message", "body": "Slipped past push", "wake": 1,
                            "created_at": now(), "available_at": now()})
    assert app.store.wakeable_agents() == [heir]                                   # even with work in its queue, it is not woken
    app.db.run("UPDATE inbox SET delivered_at=? WHERE agent_id=?", now(), old)
    assert app.orch._agent_by_ref(c["tid"], "Engineer 1")["id"] == heir and app.orch._agent_by_ref(c["tid"], old)["id"] == heir
    assert app.orch.send(director, "role:engineer", "To the engineers")["delivered_to"] == ["Engineer 2", "Engineer 1 II"]
    assert app.orch.send(director, "all", "To everyone")["delivered_to"] == ["Engineer 2", "Engineer 1 II"]
    assert len([i for i in items(app, heir) if i["body"] in ("To the engineers", "To everyone")]) == 2    # once each, not twice

    app.db.run("UPDATE inbox SET delivered_at=?", now())                           # a quiet mission: the watchdog prompts the
    app.db.run("UPDATE agents SET last_active_at=? WHERE mission_id=?", LONG_AGO, c["mid"])    # seat's holder, never the retired
    app.db.run("UPDATE agents SET status='waiting' WHERE id IN (?,?,?)", heir, other, c["director"])
    app.store.patch_agent_state(old, stopped_by_user=True)                         # even one the user stopped as it left
    app.orch.watchdog()
    assert len(items(app, heir, "nudge")) == 1 and len(items(app, other, "nudge")) == 1 and unchanged()
    assert app.store.mission_obj(c["mid"])["hold"] is None

    app.db.update("agents", heir, status="retired", heir_id=None)                  # a broken chain: dropped, and said so
    with caplog.at_level(logging.WARNING, logger="wardroom"):
        app.store.push(old, "message", "Nobody is left to read this")
    assert "no living heir" in caplog.text and not app.db.val("SELECT COUNT(*) FROM inbox WHERE body LIKE 'Nobody is left%'")
    assert app.orch._agent_by_ref(c["tid"], old) is None
