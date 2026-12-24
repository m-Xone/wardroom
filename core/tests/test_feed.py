"""The feed, part 1: what is decided when a row is written.

Which earlier message a bus message answers (one pure rule, `feed.reply_target`), that the store applies it to
real traffic without disturbing what else reads the bus, and the record of every hand-in of a task.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import db as dbmod  # noqa: E402
from wardroom.feed import bus_reply_to, note_handoff, reply_target  # noqa: E402

from helpers_lineage import crew  # noqa: E402
from test_holds import hold, patrol, quiet_mission, settle  # noqa: E402
from test_pipeline import make_app  # noqa: E402


def agent(agent_id: str, role: str = "engineer", mission: str | None = "m1") -> dict:
    return {"id": agent_id, "role": role, "mission_id": mission}


def sent(message_id: str, sender: str | None, to: str, mission: str | None = "m1") -> dict:
    return {"id": message_id, "mission_id": mission, "from_agent_id": sender, "to_addr": to}


DIRECTOR, ENG, RES, LEAD = agent("D", "director"), agent("E"), agent("R", "researcher"), agent("L", "lead", None)


def answers(history: list[dict], sender: dict, recipient: dict | None, mission: str | None = "m1") -> str | None:
    return reply_target(history, sender, recipient, mission, lead_id="L", director_id="D")


# ---------------------------------------------------------------------- the rule
def test_a_direct_exchange_threads_turn_by_turn():
    history = [sent("1", "D", "E")]
    assert answers(history, ENG, DIRECTOR) == "1"
    history.append(sent("2", "E", "D"))
    assert answers(history, DIRECTOR, ENG) == "2"          # the director comes back on the answer
    history.append(sent("3", "D", "E"))
    assert answers(history, ENG, DIRECTOR) == "3"
    assert answers([], ENG, DIRECTOR) is None              # the first word of a conversation answers nothing
    assert answers(history, ENG, ENG) is None


def test_a_message_addressed_by_role_or_alias_can_be_answered():
    assert answers([sent("1", "D", "role:researcher")], RES, DIRECTOR) == "1"
    assert answers([sent("1", "D", "role:researcher")], ENG, DIRECTOR) is None      # not a researcher: it never got it
    assert answers([sent("1", "D", "role:engineer", "m2")], ENG, DIRECTOR) is None  # a role in another mission's crew
    assert answers([sent("1", "E", "director")], DIRECTOR, ENG) == "1"              # addressed as "director"
    assert answers([sent("1", "E", "lead")], LEAD, ENG) == "1"                      # addressed as "lead"
    assert answers([sent("1", "E", "lead")], DIRECTOR, ENG) is None                 # the director was not the lead
    assert answers([sent("1", "L", "E")], ENG, LEAD) == "1"                         # the lead is on no mission


def test_a_broadcast_is_answered_by_each_agent_that_replies():
    history = [sent("1", "D", "all")]
    assert answers(history, ENG, DIRECTOR) == "1"
    history.append(sent("2", "E", "D"))
    assert answers(history, RES, DIRECTOR) == "1"          # a second agent answers the same broadcast
    history.append(sent("3", "R", "D"))
    assert answers(history, ENG, DIRECTOR) is None         # the first has already said its piece
    assert answers([sent("1", "D", "all")], LEAD, DIRECTOR) is None      # the lead is not in the crew it went to


def test_a_message_with_no_single_addressee_answers_nothing():
    history = [sent("1", "D", "E")]
    assert answers(history, ENG, None) is None             # a broadcast or a role: recipient is None
    assert answers(history, None, DIRECTOR) is None        # no sending agent (the user)


def test_interleaved_conversations_with_different_peers_stay_apart():
    history = [sent("1", "D", "E"), sent("2", "R", "E"), sent("3", "D", "R")]
    assert answers(history, ENG, DIRECTOR) == "1"
    assert answers(history, ENG, RES) == "2"
    history.append(sent("4", "E", "R"))                    # answering the researcher does not use up the director's
    assert answers(history, ENG, DIRECTOR) == "1"
    assert answers(history, RES, ENG) == "4"
    assert answers(history, RES, DIRECTOR) == "3"


def test_a_new_topic_after_an_answered_one_starts_a_new_thread():
    history = [sent("1", "D", "E"), sent("2", "E", "D")]
    assert answers(history, ENG, DIRECTOR) is None         # E answered already; this is something new
    history.append(sent("3", "E", "D"))
    history.append(sent("4", "D", "E"))                    # the director replies to that
    assert answers(history, ENG, DIRECTOR) == "4"
    # A broadcast from the sender reached the recipient too, so it also counts as having spoken since.
    assert answers([sent("1", "D", "E"), sent("2", "E", "all")], ENG, DIRECTOR) is None
    assert answers([sent("1", "D", "E"), sent("2", "E", "role:director")], ENG, DIRECTOR) is None
    assert answers([sent("1", "D", "E"), sent("2", "E", "R")], ENG, DIRECTOR) == "1"   # said to someone else: no


def test_missions_are_isolated_from_one_another():
    history = [sent("1", "D", "E", "m1")]
    assert answers(history, ENG, DIRECTOR, "m2") is None
    history.append(sent("2", "D", "E", "m2"))
    assert answers(history, ENG, DIRECTOR, "m2") == "2" and answers(history, ENG, DIRECTOR, "m1") == "1"
    # What the sender said in another mission does not close this one's question.
    assert answers([sent("1", "D", "E", "m1"), sent("2", "E", "D", "m2")], ENG, DIRECTOR, "m1") == "1"
    assert answers([sent("1", "L", "E", None)], ENG, LEAD, None) == "1"


def test_the_most_recent_candidate_wins():
    history = [sent("1", "D", "E"), sent("2", "D", "all"), sent("3", "R", "D"), sent("4", "D", "role:engineer")]
    assert answers(history, ENG, DIRECTOR) == "4"
    assert answers(history[:3], ENG, DIRECTOR) == "2"


def test_a_message_the_sender_has_not_read_is_not_what_it_answers():
    """The director's question is still in the engineer's queue when the engineer writes: it is not the answer."""
    history = [sent("1", "D", "E"), {**sent("2", "D", "E"), "unread": True}]
    assert answers(history, ENG, DIRECTOR) == "1"          # the one it had read
    assert answers(history[1:], ENG, DIRECTOR) is None
    assert answers([{**sent("1", "D", "all"), "unread": True}], ENG, DIRECTOR) is None
    assert answers([{**sent("1", "D", "all"), "unread": False}], ENG, DIRECTOR) == "1"


# ---------------------------------------------------------------------- applied to real traffic
def send(app, sender: dict, to: str, body: str) -> None:
    """One agent reads its queue, then sends (what a turn does, without a runtime)."""
    app.store.claim_inbox(sender["id"])
    app.orch.send(sender, to, body)


def bus(app, thread_id: str) -> list[dict]:
    return app.db.all("SELECT * FROM bus WHERE thread_id=? ORDER BY rowid", thread_id)


def test_the_store_threads_what_agents_send(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, workers=2)
    row = app.store.agent_row
    director, first, second, lead = row(c["director"]), row(c["workers"][0]), row(c["workers"][1]), row(c["lead"])
    seen: list[dict] = []
    sub = app.events.subscribe(c["tid"])

    send(app, director, first["name"], "Which port does the prototype use?")
    send(app, first, "director", "8443.")
    send(app, director, "all", "Heads up: the API is paginated.")
    send(app, first, "director", "Noted, I will page through it.")
    send(app, second, director["id"], "Does that change my task?")
    send(app, director, second["name"], "No.")
    send(app, first, "lead", "Should the report cover Europe?")
    send(app, lead, first["name"], "US only.")
    send(app, lead, "director", "Budget is fine, carry on.")
    rows = bus(app, c["tid"])
    ids = [r["id"] for r in rows]
    assert [r["reply_to"] for r in rows] == [None, ids[0], None, ids[2], ids[2], ids[4], None, ids[6], None]
    while not sub.queue.empty():
        event = sub.queue.get_nowait()
        if event["type"] == "bus.message":
            seen.append(event["data"]["message"])
    assert [m["reply_to"] for m in seen] == [r["reply_to"] for r in rows]       # the API object carries it
    assert app.store.bus_obj(rows[1])["reply_to"] == ids[0]

    # Sent without having read what is waiting: the director's two questions are still in the engineer's queue
    # when it writes, so its message answers neither; once it has read them, its next one answers the later.
    send(app, director, first["name"], "And which host?")
    app.orch.send(director, first["name"], "And is TLS on?")
    app.orch.send(first, "director", "By the way, the build is green.")
    send(app, director, first["name"], "Good.")
    app.orch.send(director, first["name"], "Still need the host.")
    send(app, first, "director", "localhost, and TLS is on.")
    late = bus(app, c["tid"])[9:]
    assert [r["reply_to"] for r in late] == [ids[3], None, None, late[2]["id"], None, late[4]["id"]]
    # A broadcast is not pushed onto anyone, so it stays unread until its recipient next runs.
    send(app, director, "all", "Stand-up in five.")
    app.orch.send(second, "director", "Unrelated: my task is done.")
    assert bus(app, c["tid"])[-1]["reply_to"] is None


def test_the_lead_answers_the_right_mission(tmp_path):
    """The lead belongs to no mission and its messages are filed under the most recent one. What it tells a
    crew member still threads with that member's own mission."""
    app = make_app(tmp_path)
    one = crew(app, title="One")
    two = crew(app, title="Two", tid=one["tid"])
    app.db.update("missions", one["mid"], created_at="2020-01-01T00:00:00.000Z")       # unmistakably the older one
    lead, old, new = (app.store.agent_row(i) for i in (one["lead"], one["director"], two["director"]))
    send(app, old, "lead", "Question from the first mission")
    send(app, new, "lead", "Question from the second mission")
    send(app, lead, old["id"], "Answer to the first")                 # filed under mission two, meant for mission one
    send(app, lead, "director", "Answer to the second")               # "director" is the latest mission's
    rows = bus(app, one["tid"])
    assert rows[2]["mission_id"] == two["mid"] and rows[2]["reply_to"] == rows[0]["id"]
    assert rows[3]["to_addr"] == "director" and rows[3]["reply_to"] == rows[1]["id"]
    send(app, lead, old["id"], "One more thing")                      # already answered: a new topic
    send(app, old, "lead", "Understood")
    rows = bus(app, one["tid"])
    assert rows[4]["reply_to"] is None and rows[5]["reply_to"] == rows[4]["id"]
    assert bus_reply_to(app.db, one["tid"], one["mid"], None, old["id"]) is None


def test_what_the_user_tells_an_agent_is_on_the_bus_and_changes_nothing_else(tmp_path):
    app = make_app(tmp_path)
    m = quiet_mission(app)
    director, worker = app.store.agent_row(m["director"]), app.store.agent_row(m["workers"][0])
    app.orch.send(director, "lead", "Should the report cover Europe as well?")
    settle(app, m)
    patrol(app, m, 2)
    assert hold(app, m)["reason"] == "waiting"                        # the crew's question is open
    app.orch.user_message_to_agent(worker["id"], "Use the staging database")
    row = bus(app, m["tid"])[-1]
    assert (row["from_agent_id"], row["from_name"], row["to_addr"], row["reply_to"]) == (None, "You", worker["id"], None)
    queued = app.db.one("SELECT kind, sender, body FROM inbox WHERE agent_id=? ORDER BY id DESC LIMIT 1", worker["id"])
    assert queued == {"kind": "message", "sender": "user", "body": "Use the staging database"}
    # A word from the user to the crew counts as an answer, exactly as it did before the feed existed.
    assert app.orch._open_question(app.store.mission_row(m["id"]), app.db.all("SELECT * FROM agents WHERE mission_id=?", m["id"])) is None
    # A reply from the feed names the post it answers; nothing else about the message differs.
    app.orch.user_message_to_agent(worker["id"], "And keep it short", reply_to=row["id"])
    assert bus(app, m["tid"])[-1]["reply_to"] == row["id"]


# ---------------------------------------------------------------------- the record of hand-ins
def reviewed_task(app) -> dict:
    """A work task with one reviewer, handed in, sent back, handed in again and approved. No runtime."""
    c = crew(app)
    app.db.update("tasks", c["task"], reviewers='["reviewer"]')
    worker = app.store.agent_row(c["worker"])
    app.orch.complete_task(worker, "First draft.")
    first = app.db.one("SELECT * FROM tasks WHERE review_of=?", c["task"])
    app.orch.submit_review(app.store.agent_row(first["assignee_agent_id"]), "revise", "Cite the output.")
    app.orch.complete_task(app.store.agent_row(c["worker"]), "Second draft, with the output cited.")
    second = app.db.one("SELECT * FROM tasks WHERE review_of=? AND id != ?", c["task"], first["id"])
    app.orch.submit_review(app.store.agent_row(second["assignee_agent_id"]), "approve", "Good.")
    return {**c, "reviews": [first["id"], second["id"]]}


def test_every_hand_in_is_recorded_and_keeps_its_text(tmp_path):
    app = make_app(tmp_path)
    c = reviewed_task(app)
    task = app.store.task_row(c["task"])
    log = json.loads(task["data"])["handoffs"]
    assert task["status"] == "done" and task["result"].startswith("Second draft")
    assert [(e["attempt"], e["status"], e["agent_id"]) for e in log] == [(1, "review", c["worker"]), (2, "review", c["worker"])]
    assert log[0]["body"] == "First draft." and log[0]["truncated"] is False and "body" not in log[1]
    assert log[0]["ts"] <= log[1]["ts"] <= task["updated_at"]
    review = app.store.task_row(c["reviews"][0])
    entry = json.loads(review["data"])
    assert entry["verdict"] == "revise" and entry["attempt"] == 1          # what the orchestrator keeps is untouched
    assert [(e["attempt"], e["status"]) for e in entry["handoffs"]] == [(1, "done")]
    # Changes that hand nothing in record nothing; a to-do item never does.
    assert note_handoff(app.db, c["task"], {"status": "done"}, "2030-01-01T00:00:00.000Z") == {"status": "done"}
    todo = app.store.create_task(c["tid"], "Buy milk", kind="todo", status="ready")
    assert "handoffs" not in json.loads(app.store.set_task(todo["id"], result="bought")["data"])
    long = app.store.set_task(c["task"], result="x" * 9000, attempt=3)
    app.store.set_task(c["task"], result="short", attempt=4)
    kept = json.loads(app.store.task_row(c["task"])["data"])["handoffs"]
    assert long["result"] == "x" * 9000 and len(kept[2]["body"]) == 4000 and kept[2]["truncated"] is True
    assert [e["attempt"] for e in kept] == [1, 2, 3, 4]


def test_a_fault_in_the_feed_never_stops_the_work(tmp_path, monkeypatch):
    """Threading and the hand-in record are niceties: if either breaks, the message and the result still land."""
    from wardroom import feed
    app = make_app(tmp_path)
    c = crew(app)
    director, worker = app.store.agent_row(c["director"]), app.store.agent_row(c["worker"])
    send(app, director, worker["name"], "Status?")

    def broken(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(feed, "reply_target", broken)
    send(app, worker, "director", "On it.")
    assert [(r["body"], r["reply_to"]) for r in bus(app, c["tid"])] == [("Status?", None), ("On it.", None)]
    assert app.db.val("SELECT COUNT(*) FROM inbox WHERE agent_id=? AND kind='message'", c["director"]) == 1
    # The record of hand-ins meets data it cannot use, or fails outright: the task is written as asked.
    # (The data column itself must be a JSON object: the store reads `assign_to` from it for every task.)
    for odd in ('{"handoffs": "nonsense"}', '{"handoffs": [1, "x", {"attempt": "one"}, {"ts": 5}], "assign_to": null}'):
        app.db.update("tasks", c["task"], status="running", data=odd)
        row = app.store.set_task(c["task"], status="done", result="Finished anyway.")
        assert (row["status"], row["result"]) == ("done", "Finished anyway.")
        assert json.loads(row["data"])["handoffs"][-1]["status"] == "done"
    monkeypatch.setattr(feed, "_note_handoff", broken)
    before = app.store.task_row(c["task"])["data"]
    row = app.store.set_task(c["task"], status="failed", result="And when the record itself breaks.", attempt=2)
    assert (row["status"], row["result"], row["attempt"], row["data"]) == ("failed", "And when the record itself breaks.", 2, before)


@pytest.mark.sqlite_only
def test_an_older_database_gains_the_columns(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    old = dbmod.SCHEMA.replace(", created_at TEXT NOT NULL, reply_to TEXT);", ", created_at TEXT NOT NULL);")
    assert old.count("reply_to") == 0
    conn.executescript(old)
    conn.execute("INSERT INTO bus (id, thread_id, from_name, to_addr, to_name, body, created_at) VALUES ('bm_1','th_1','A','all','everyone','hi','2026-01-01T00:00:00.000Z')")
    conn.commit()
    conn.close()
    db = dbmod.DB(path)
    assert db.one("SELECT reply_to FROM bus WHERE id='bm_1'") == {"reply_to": None}
    assert "reply_to" in {r["name"] for r in db.all("PRAGMA table_info(messages)")}
    names = {r["name"] for r in db.all("PRAGMA index_list(bus)")} | {r["name"] for r in db.all("PRAGMA index_list(tasks)")}
    assert {"bus_created", "bus_reply", "tasks_updated", "tasks_review_of"} <= names
