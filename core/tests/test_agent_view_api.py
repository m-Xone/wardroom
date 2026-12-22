"""The agent page's endpoints (docs/API.md §1.3): an agent's traffic, changing what it runs on, and turn start times.
Driven through the real ASGI app without the runtime, so every row is put there by the test."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config  # noqa: E402
from wardroom.api import create_app  # noqa: E402
from wardroom.db import dumps  # noqa: E402

from helpers_lineage import crew, http, state  # noqa: E402
from test_succession import hand_over  # noqa: E402

ITEM_KEYS = {"id", "ts", "direction", "kind", "peer", "body", "truncated", "delivered_at", "via"}
AGENT_KEYS = {"id", "thread_id", "mission_id", "task_id", "role", "name", "model", "effort", "status", "activity",
              "pending_inbox", "turns", "created_at", "last_active_at", "usage", "error",
              "parent_id", "heir_id", "generation", "retired_at", "elder", "age", "session"}
YOU = {"agent_id": None, "name": "You", "kind": "user"}


def make_api(tmp_path):
    cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="docker-not-installed-for-tests",
                  stoa_url="http://127.0.0.1:1")
    api = create_app(cfg)                     # the runtime is not started: these tests drive the API alone
    return api, api.state.core


def req(api, method: str, path: str, body: dict | None = None, query: str = ""):
    return asyncio.run(http(api, method, path, body, query))


def traffic(api, agent_id: str, query: str = "") -> dict:
    status, out = req(api, "GET", f"/api/agents/{agent_id}/traffic", query=query)
    assert status == 200 and set(out) == {"items", "has_more"}
    assert all(set(i) == ITEM_KEYS for i in out["items"])
    assert [i["ts"] for i in out["items"]] == sorted((i["ts"] for i in out["items"]), reverse=True)      # newest first
    return out


def tick() -> None:
    time.sleep(0.003)       # timestamps have millisecond resolution; keep the rows of a test in a known order


def brief(item: dict) -> tuple:
    return item["direction"], item["via"], item["kind"], item["peer"]["name"], item["peer"]["agent_id"], item["body"]


def test_traffic_lists_what_an_agent_received_and_sent(tmp_path):
    api, app = make_api(tmp_path)
    c = crew(app, workers=2)
    worker, other, director, lead = c["workers"][0], c["workers"][1], c["director"], c["lead"]
    name = lambda agent_id: app.store.agent_row(agent_id)["name"]      # noqa: E731

    app.store.push(worker, "task_assignment", "Build it.", sender=name(director), data={"task_id": c["task"]}); tick()
    app.orch.send(app.store.agent_row(worker), "director", "Which port?"); tick()
    app.orch.send(app.store.agent_row(director), name(worker), "Use 8443."); tick()
    app.orch.user_message_to_agent(worker, "Keep it small."); tick()
    app.orch.send(app.store.agent_row(worker), "all", "Port is 8443."); tick()
    app.store.push(worker, "task_update", "T1 is done.", sender="task queue"); tick()
    app.orch.send(app.store.agent_row(worker), "role:engineer", "Engineers: mind the BOM.")

    got = [brief(i) for i in traffic(api, worker)["items"]]
    assert got == [
        ("out", "bus", "message", "all Engineers", None, "Engineers: mind the BOM."),
        ("in", "queue", "task_update", "task queue", None, "T1 is done."),
        ("out", "bus", "message", "everyone", None, "Port is 8443."),
        ("in", "queue", "message", "You", None, "Keep it small."),
        ("in", "queue", "message", name(director), director, "Use 8443."),
        ("out", "bus", "message", name(director), director, "Which port?"),
        ("in", "queue", "task_assignment", name(director), director, "Build it."),
    ]
    items = traffic(api, worker)["items"]
    assert [i["peer"]["kind"] for i in items] == ["group", "system", "group", "user", "agent", "agent", "agent"]
    assert all(i["delivered_at"] is None and not i["truncated"] for i in items)
    assert len({i["id"] for i in items}) == len(items)

    # What the agent has read is marked delivered; what it sent never is (that is the recipients' business).
    claimed = app.store.claim_inbox(worker)
    after = traffic(api, worker)["items"]
    assert [bool(i["delivered_at"]) for i in after] == [i["direction"] == "in" for i in after] and len(claimed) == 4

    # The other side of the same conversation, and a broadcast as its recipients see it.
    assert [brief(i) for i in traffic(api, director)["items"]] == [
        ("in", "queue", "message", name(worker), worker, "Port is 8443."),
        ("out", "bus", "message", name(worker), worker, "Use 8443."),
        ("in", "queue", "message", name(worker), worker, "Which port?"),
    ]
    assert [brief(i) for i in traffic(api, other)["items"]] == [
        ("in", "queue", "message", name(worker), worker, "Engineers: mind the BOM."),
        ("in", "queue", "message", name(worker), worker, "Port is 8443."),
    ]


def test_traffic_of_a_lead_includes_the_conversation_and_resolves_roles(tmp_path):
    api, app = make_api(tmp_path)
    c = crew(app)
    lead, director = c["lead"], c["director"]
    lead_row = app.store.agent_row(lead)

    app.post_user_message(c["tid"], "Please build the importer."); tick()
    app.store.add_message(c["tid"], "agent", "On it.", lead); tick()
    app.store.add_message(c["tid"], "notice", "Settings changed", lead); tick()               # a notice is not something it said
    app.ask_user(lead_row, "CSV or XLSX first?", ["CSV", "XLSX"]); tick()
    app.store.push(lead, "mission_report", "All done.", sender="director", data={"mission_id": c["mid"], "status": "done"}); tick()
    app.store.push(lead, "mission_hold", "Paused at its budget.", sender="mission control", data={"mission_id": c["mid"]}); tick()
    app.store.push(director, "mission_kickoff", "Work order.", sender="lead", data={"mission_id": c["mid"]})

    director_name = app.store.agent_row(director)["name"]
    assert [brief(i) for i in traffic(api, lead)["items"]] == [
        ("in", "queue", "mission_hold", "mission control", None, "Paused at its budget."),
        ("in", "queue", "mission_report", director_name, director, "All done."),
        ("out", "thread", "question", "You", None, "CSV or XLSX first?"),
        ("out", "thread", "reply", "You", None, "On it."),
        ("in", "queue", "user_message", "You", None, "Please build the importer."),
    ]
    assert traffic(api, lead)["items"][2]["peer"] == YOU
    kickoff = traffic(api, director)["items"][0]
    assert brief(kickoff) == ("in", "queue", "mission_kickoff", lead_row["name"], lead, "Work order.")

    # Once a seat has changed hands, "director" (the seat) and "Director" (the agent of that name) differ.
    heir = hand_over(app, director)
    app.store.push(c["worker"], "task_assignment", "From the one who held the seat then.", sender=director_name); tick()
    app.store.push(lead, "mission_report", "From whoever holds it now.", sender="director", data={"mission_id": c["mid"]}); tick()
    assert traffic(api, c["worker"])["items"][0]["peer"] == {"agent_id": director, "name": director_name, "kind": "agent"}
    assert traffic(api, lead)["items"][0]["peer"] == {"agent_id": heir["id"], "name": heir["name"], "kind": "agent"}

    # A sender's name that two agents of the thread share is not guessed at.
    app.db.update("agents", c["worker"], name=director_name)
    app.store.push(lead, "notice", "From whom?", sender=director_name)
    newest = traffic(api, lead)["items"][0]
    assert newest["peer"] == {"agent_id": None, "name": director_name, "kind": "system"}


def test_traffic_clips_long_bodies_and_pages_backwards_by_timestamp(tmp_path):
    api, app = make_api(tmp_path)
    c = crew(app)
    worker = c["worker"]
    app.store.push(worker, "notice", "x" * 4001)
    app.store.push(worker, "notice", "y" * 4000)
    long, exact = sorted(traffic(api, worker)["items"], key=lambda i: i["id"])
    assert (len(long["body"]), long["truncated"]) == (4000, True) and (len(exact["body"]), exact["truncated"]) == (4000, False)
    app.db.run("DELETE FROM inbox")

    for n in range(7):
        app.store.push(worker, "notice", f"item {n}")
    rows = app.db.all("SELECT id FROM inbox ORDER BY id")
    stamps = ["2026-11-01T10:00:00.000Z", "2026-11-01T10:00:01.000Z", "2026-11-01T10:00:02.000Z",       # items 2, 3 and 4
              "2026-11-01T10:00:02.000Z", "2026-11-01T10:00:02.000Z", "2026-11-01T10:00:03.000Z",       # share a millisecond
              "2026-11-01T10:00:04.000Z"]
    for row, ts in zip(rows, stamps):
        app.db.update("inbox", row["id"], created_at=ts)

    def bodies(out: dict) -> list[str]:
        return [i["body"] for i in out["items"]]

    assert bodies(traffic(api, worker)) == [f"item {n}" for n in (6, 5, 4, 3, 2, 1, 0)] and not traffic(api, worker)["has_more"]
    first = traffic(api, worker, "limit=3")
    # The page was cut inside the shared millisecond, so the rest of it comes along rather than being skipped.
    assert bodies(first) == ["item 6", "item 5", "item 4", "item 3", "item 2"] and first["has_more"]
    second = traffic(api, worker, f"limit=3&before={first['items'][-1]['ts']}")
    assert bodies(second) == ["item 1", "item 0"] and not second["has_more"]
    exact_fit = traffic(api, worker, "limit=2")
    assert bodies(exact_fit) == ["item 6", "item 5"] and exact_fit["has_more"]
    assert bodies(traffic(api, worker, "limit=7")) == bodies(traffic(api, worker)) and not traffic(api, worker, "limit=7")["has_more"]
    # `before` is read as a time, whatever form it arrives in.
    assert bodies(traffic(api, worker, "before=2026-11-01T10:00:01.000%2B00:00")) == ["item 0"]
    assert bodies(traffic(api, worker, "before=2026-11-01T10:00:00.000Z")) == []

    status, err = req(api, "GET", f"/api/agents/{worker}/traffic", query="before=yesterday")
    assert status == 400 and "ISO-8601" in err["error"]
    status, err = req(api, "GET", "/api/agents/ag_nobody/traffic")
    assert status == 404 and "not found" in err["error"]


def test_patch_agent_changes_what_a_crew_agent_runs_on(tmp_path):
    api, app = make_api(tmp_path)
    c = crew(app)
    worker = c["worker"]
    before = app.store.agent_row(worker)
    first_event = app.db.val("SELECT COALESCE(MAX(id), 0) FROM events")

    status, out = req(api, "PATCH", f"/api/agents/{worker}", {"model": "sonnet", "effort": "low"})
    assert status == 200 and set(out) == AGENT_KEYS
    assert (out["model"], out["effort"]) == ("claude-sonnet-5-5", "low") != (before["model"], before["effort"])
    row = app.store.agent_row(worker)
    assert (row["model"], row["effort"]) == ("claude-sonnet-5-5", "low")
    assert app.db.val("SELECT COUNT(*) FROM events WHERE id > ? AND type='agent.updated' AND agent_id=?", first_event, worker) == 1
    notes = state(app, worker)["system_notes"]
    assert len(notes) == 1 and "model = claude-sonnet-5-5" in notes[0] and "effort = low" in notes[0]
    # The thread's own settings are the lead's, and are untouched by a change to one of its crew.
    assert json.loads(app.store.thread_row(c["tid"])["settings"])["model"] == app.store.agent_row(c["lead"])["model"]

    status, out = req(api, "PATCH", f"/api/agents/{worker}", {"effort": "low"})           # nothing changes: nothing is said
    assert status == 200 and out["effort"] == "low" and len(state(app, worker)["system_notes"]) == 1
    status, out = req(api, "PATCH", f"/api/agents/{worker}", {"effort": "max"})
    assert status == 200 and (out["model"], out["effort"]) == ("claude-sonnet-5-5", "max")

    for body, problem in (({"model": "gpt-9"}, "unknown model"), ({"effort": "extreme"}, "effort must be one of"),
                          ({}, "give a 'model'"), ({"model": None, "effort": None}, "give a 'model'")):
        status, err = req(api, "PATCH", f"/api/agents/{worker}", body)
        assert status == 400 and problem in err["error"], body
    assert (app.store.agent_row(worker)["model"], app.store.agent_row(worker)["effort"]) == ("claude-sonnet-5-5", "max")
    status, err = req(api, "PATCH", "/api/agents/ag_nobody", {"effort": "low"})
    assert status == 404

    heir = hand_over(app, worker)
    status, err = req(api, "PATCH", f"/api/agents/{worker}", {"effort": "low"})
    assert status == 409 and "has retired" in err["error"] and app.store.agent_row(worker)["effort"] == "max"
    status, out = req(api, "PATCH", f"/api/agents/{heir['id']}", {"effort": "low"})          # its heir holds the seat now
    assert status == 200 and out["effort"] == "low"


def test_patch_agent_on_a_lead_goes_through_the_thread_settings(tmp_path):
    api, app = make_api(tmp_path)
    thread = app.store.create_thread("Settings")
    tid, lead = thread["id"], thread["lead_agent_id"]

    status, out = req(api, "PATCH", f"/api/agents/{lead}", {"model": "claude-haiku-5-5", "effort": "high"})
    assert status == 200 and set(out) == AGENT_KEYS and (out["model"], out["effort"]) == ("claude-haiku-5-5", "high")
    settings = json.loads(app.store.thread_row(tid)["settings"])
    assert (settings["model"], settings["effort"]) == ("claude-haiku-5-5", "high")
    notice = app.db.one("SELECT * FROM messages WHERE thread_id=? AND role='notice' ORDER BY seq DESC", tid)
    assert json.loads(notice["meta"]) == {"kind": "settings_changed", "changes": {"model": "claude-haiku-5-5", "effort": "high"}}
    assert "the user changed this thread's settings" in state(app, lead)["system_notes"][0]

    status, thread_obj = req(api, "GET", f"/api/threads/{tid}")
    assert thread_obj["settings"]["model"] == "claude-haiku-5-5"
    status, err = req(api, "PATCH", f"/api/agents/{lead}", {"model": "nope"})
    assert status == 400 and json.loads(app.store.thread_row(tid)["settings"])["model"] == "claude-haiku-5-5"

    # A lead that has handed over is retired like any other agent; the thread's settings now belong to its heir.
    heir = hand_over(app, lead)
    status, err = req(api, "PATCH", f"/api/agents/{lead}", {"effort": "low"})
    assert status == 409
    status, out = req(api, "PATCH", f"/api/agents/{heir['id']}", {"effort": "low"})
    assert status == 200 and out["effort"] == "low" and json.loads(app.store.thread_row(tid)["settings"])["effort"] == "low"


def test_activity_turns_says_when_each_running_turn_began(tmp_path):
    api, app = make_api(tmp_path)
    c = crew(app, workers=2)
    worker, fresh = c["workers"]
    assert req(api, "GET", "/api/activity/turns") == (200, {"turns": []})

    def row(agent_id: str, role: str, content: list, tags: list | None, ts: str) -> None:
        seq = (app.db.val("SELECT MAX(seq) FROM transcript WHERE agent_id=?", agent_id) or 0) + 1
        app.db.insert("transcript", {"agent_id": agent_id, "seq": seq, "role": role, "content": dumps(content),
                                     "meta": dumps({"tags": tags} if tags is not None else {}), "created_at": ts})

    text = lambda t: {"type": "text", "text": t}                                             # noqa: E731
    result = {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}
    use = {"type": "tool_use", "id": "toolu_1", "name": "fs_read", "input": {"path": "a"}}
    # An earlier turn, then the one in progress: its queue delivered, a tool round with a message folded in,
    # and a reply that was cut off by the output limit.
    row(worker, "user", [text("old")], [{"kind": "task_assignment", "from": "Director", "text": "old"}], "2026-11-01T09:00:00.000Z")
    row(worker, "assistant", [text("done")], None, "2026-11-01T09:00:05.000Z")
    row(worker, "user", [text("ctx"), text("new")], [{"kind": "context", "from": "system", "text": "ctx"},
                                                    {"kind": "message", "from": "user", "text": "new"}], "2026-11-01T10:00:00.000Z")
    row(worker, "assistant", [use], None, "2026-11-01T10:00:03.000Z")
    row(worker, "user", [result, text("steer")], [{"kind": "message", "from": "user", "text": "steer"}], "2026-11-01T10:00:04.000Z")
    row(worker, "assistant", [text("cut")], None, "2026-11-01T10:00:06.000Z")
    row(worker, "user", [text("Your reply was cut off by the output limit.")], [{"kind": "notice", "from": "system"}], "2026-11-01T10:00:07.000Z")
    app.db.update("agents", worker, status="running", turns=2, last_active_at="2026-11-01T10:00:07.500Z")
    app.db.update("agents", fresh, status="running", turns=1, last_active_at="2026-11-01T10:00:09.000Z")       # no transcript yet

    status, out = req(api, "GET", "/api/activity/turns")
    assert status == 200 and out == {"turns": [
        {"agent_id": worker, "thread_id": c["tid"], "turn": 2, "started_at": "2026-11-01T10:00:00.000Z"},
        {"agent_id": fresh, "thread_id": c["tid"], "turn": 1, "started_at": "2026-11-01T10:00:09.000Z"},
    ]}
    app.db.update("agents", worker, status="waiting")
    assert [t["agent_id"] for t in req(api, "GET", "/api/activity/turns")[1]["turns"]] == [fresh]
