"""Questions the lead puts to the user (ask_user): options, the free-text answer, what waits on them, the reminder."""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import tools  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.db import LOCAL  # noqa: E402

from test_holds import LONG_AGO, hold, inbox, patrol, quiet_mission, settle  # noqa: E402
from test_pipeline import agent_messages, assert_valid_transcript, make_app, run, until  # noqa: E402

OPTIONS = [{"label": "SQLite", "description": "One file."}, {"label": "Postgres"}]


def new_thread(app: App) -> tuple[str, dict]:
    thread = app.store.create_thread("Questions")
    return thread["id"], app.store.agent_row(thread["lead_agent_id"])


def test_only_the_lead_can_ask():
    assert "ask_user" in {t["name"] for t in tools.tool_list("lead")}
    assert "ask_user" not in {t["name"] for t in tools.tool_list("crew")}


def test_pick_an_option(tmp_path):
    app = make_app(tmp_path)
    tid, lead = new_thread(app)
    q = app.ask_user(lead, "Which database should the prototype use?", OPTIONS)
    assert q["role"] == "agent" and q["meta"]["status"] == "open" and [o["label"] for o in q["meta"]["options"]] == ["SQLite", "Postgres"]
    assert app.store.thread_obj(tid)["open_questions"] == 1

    with pytest.raises(ValueError, match="not one of the options"):
        app.answer_question(q["id"], option="MySQL")
    out = app.answer_question(q["id"], option="SQLite")
    assert out["question"]["meta"]["status"] == "answered"
    assert out["question"]["meta"]["answer"] == {"text": "SQLite", "via": "option", "option": "SQLite"}
    assert out["message"]["role"] == "user" and out["message"]["content"] == "SQLite"
    assert app.store.thread_obj(tid)["open_questions"] == 0
    told = inbox(app, lead["id"], "user_message")
    assert len(told) == 1 and "Which database" in told[0]["body"] and told[0]["body"].endswith("SQLite")
    with pytest.raises(ValueError, match="already been answered"):
        app.answer_question(q["id"], option="Postgres")


def test_the_other_box_and_a_typed_reply_both_answer(tmp_path):
    app = make_app(tmp_path)
    tid, lead = new_thread(app)
    q = app.ask_user(lead, "Which database?", OPTIONS)
    with pytest.raises(ValueError, match="empty"):
        app.answer_question(q["id"], text="   ")
    out = app.answer_question(q["id"], text="DuckDB, I already have it installed")
    assert out["question"]["meta"]["answer"]["via"] == "other" and out["question"]["meta"]["answer"]["option"] is None
    assert out["message"]["content"] == "DuckDB, I already have it installed"

    # Typing in the conversation instead closes whatever was open, and the lead is told that it did.
    first = app.ask_user(lead, "Ship on Friday?", ["Yes", "No"])
    second = app.ask_user(lead, "And who reviews it?")              # an open question: no options, just the box
    assert second["meta"]["options"] == []
    app.post_user_message(tid, "Friday is fine, and Sam reviews")
    for q in (first, second):
        meta = app.store.message_obj(app.store.message_row(q["id"]))["meta"]
        assert meta["status"] == "answered" and meta["answer"]["via"] == "message"
    notices = inbox(app, lead["id"], "notice")
    assert len(notices) == 1 and "Ship on Friday?" in notices[0]["body"] and "ask it again" in notices[0]["body"]
    assert inbox(app, lead["id"], "user_message")[-1]["body"] == "Friday is fine, and Sam reviews"


@pytest.mark.parametrize("options, problem", [
    (["Only one"], "at least two"),
    ([str(i) for i in range(7)], "at most 6"),
    (["Yes", "yes"], "listed twice"),
    ([{"description": "no label"}, {"label": "B"}], "non-empty 'label'"),
])
def test_bad_options_are_refused_with_a_reason(tmp_path, options, problem):
    app = make_app(tmp_path)
    _, lead = new_thread(app)
    with pytest.raises(ValueError, match=problem):
        app.ask_user(lead, "Q?", options)


def test_a_mission_waits_for_as_long_as_its_question_is_open(tmp_path):
    app = make_app(tmp_path)
    m = quiet_mission(app)
    lead, director = app.store.agent_row(m["lead"]), app.store.agent_row(m["director"])
    app.orch.send(director, "lead", "Should the report cover Europe as well, or only the US?")
    # The lead acknowledges the crew first, which used to end the wait, and then asks the user.
    app.orch.send(lead, "director", "Good question. I'll ask the user and come back to you.")
    q = app.ask_user(lead, "Should the report cover Europe as well?", ["US only", "US and Europe"])
    assert q["meta"]["mission_ids"] == [m["id"]]
    settle(app, m)
    patrol(app, m, 12)
    assert hold(app, m)["reason"] == "waiting" and "The lead asked you" in hold(app, m)["detail"]
    assert not inbox(app, m["director"], "nudge") and not inbox(app, m["workers"][0], "nudge")
    assert not inbox(app, m["lead"], "mission_hold")

    # Answered: it is no longer waiting on the user. (No runtime here, so nobody relays; the watchdog takes over.)
    app.answer_question(q["id"], option="US only")
    patrol(app, m, 1)
    assert hold(app, m) is None and len(inbox(app, m["workers"][0], "nudge")) == 1


def test_a_question_is_tied_to_a_mission_only_when_it_is_about_it(tmp_path):
    app = make_app(tmp_path)
    m = quiet_mission(app)
    lead, director = app.store.agent_row(m["lead"]), app.store.agent_row(m["director"])
    assert app.ask_user(lead, "Unrelated: light or dark theme?", ["Light", "Dark"])["meta"]["mission_ids"] == []
    assert app.ask_user(lead, "About the mission", ["A", "B"], mission_id=m["id"])["meta"]["mission_ids"] == [m["id"]]
    with pytest.raises(Exception):
        app.ask_user(lead, "Q", ["A", "B"], mission_id="mi_nope")

    # The crew asks, the lead answers it itself and has since spoken to the user: a later question is its own.
    app.post_user_message(m["tid"], "never mind those")                     # closes the two above
    app.orch.send(director, "lead", "Python 3.11 or 3.12?")
    app.orch.send(lead, "director", "3.12.")
    time.sleep(0.01)
    app.store.add_message(m["tid"], "agent", "The crew is making progress.", lead["id"])
    assert app.ask_user(lead, "Something else entirely?", ["Yes", "No"])["meta"]["mission_ids"] == []


def test_the_reminder_fires_once_and_only_if_asked_for(tmp_path):
    app = make_app(tmp_path)
    tid, lead = new_thread(app)
    q = app.ask_user(lead, "Which database?", OPTIONS)
    app.db.update("messages", q["id"], created_at=LONG_AGO)
    app.orch.watchdog()
    assert not inbox(app, lead["id"], "question_reminder")                   # off by default

    app.apply_global_settings({"limits": {"question_reminder_minutes": 45}})
    assert app.store.limits(LOCAL)["question_reminder_minutes"] == 45
    for _ in range(3):
        app.orch.watchdog()
    reminders = inbox(app, lead["id"], "question_reminder")
    assert len(reminders) == 1 and "Which database?" in reminders[0]["body"] and "do not call `ask_user` again" in reminders[0]["body"]
    assert app.store.message_obj(app.store.message_row(q["id"]))["meta"]["status"] == "open"

    fresh = app.ask_user(lead, "And the port?", ["8000", "8080"])            # asked just now: not due
    done = app.ask_user(lead, "Old but answered?", ["Yes", "No"])
    app.answer_question(done["id"], option="Yes")
    app.db.update("messages", done["id"], created_at=LONG_AGO)
    app.orch.watchdog()
    assert len(inbox(app, lead["id"], "question_reminder")) == 1
    assert "reminded_at" not in app.store.message_obj(app.store.message_row(fresh["id"]))["meta"]


def test_the_lead_asks_and_is_woken_by_the_answer(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Ask")
        tid, lead = thread["id"], thread["lead_agent_id"]
        app.post_user_message(tid, "Before you start, ask me which database to use")
        q = await until(lambda: app.store.open_questions(tid), what="the question")
        await until(lambda: app.store.agent_row(lead)["status"] == "idle", what="lead to end its turn")
        assert len(q) == 1 and len(q[0]["meta"]["options"]) == 3
        assert agent_messages(app, tid) == [q[0]["content"]]                 # the question, and nothing said on top of it
        app.answer_question(q[0]["id"], option="SQLite")
        await until(lambda: len(agent_messages(app, tid)) == 2, what="reply to the answer")
        assert agent_messages(app, tid)[-1].endswith("SQLite")
        assert not app.store.open_questions(tid)
        assert_valid_transcript(app, lead)
    run(tmp_path, scenario)
