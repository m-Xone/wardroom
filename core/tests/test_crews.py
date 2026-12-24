"""Namespaces, and crews that work together in them: who can see and do what, messages and work between threads, and what
keeps them from running each other round in circles."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import crews  # noqa: E402
from wardroom.db import DB, LOCAL, now  # noqa: E402
from wardroom.runtime import render_item  # noqa: E402

from helpers_lineage import call, close_mission, crew, settled  # noqa: E402
from test_long_mission import LONG_AGO, agent, make_app  # noqa: E402
from test_owners import ANN, BOB, MARK, ROOT, listen, world  # noqa: E402,F401
from test_pipeline import make_app as live_app, until  # noqa: E402

CAT = {"id": "cat", "role": "member"}


def queue(app, aid, kind):
    return [{**r, "data": json.loads(r["data"])} for r in app.db.all("SELECT * FROM inbox WHERE agent_id=? AND kind=? ORDER BY id", aid, kind)]


@pytest.fixture
def team(world):
    """ann and bob share a namespace, with a thread each in it; cat is on the install and not in it."""
    world.app.store.add_user("cat", "Cat")
    ns = world.app.namespaces.create("ann", "Harbour")["id"]
    world.app.namespaces.set_member(ns, "bob")
    world.ns = ns
    world.a, world.b = (crew(world.app, title=f"{u} shared", tid=world.app.store.create_thread(f"{u} shared", u, ns)["id"]) for u in ("ann", "bob"))
    return world


@pytest.fixture
def pair(tmp_path):
    """One user's app with two threads, each with a crew at work."""
    app = make_app(tmp_path)
    return app, crew(app, title="Checkout"), crew(app, title="Billing")


# ------------------------------------------------------------------ who sees a namespace
def test_members_read_and_write_in_each_others_threads(team):
    tid = team.b["tid"]
    assert team.ask(ANN, "GET", f"/api/threads/{tid}")[0] == 200
    status, message = team.ask(ANN, "POST", f"/api/threads/{tid}/messages", {"content": "hello bob's lead"})
    assert status == 200 and json.loads(message)["meta"]["by"] == {"id": "ann", "name": MARK["ann"]}
    item = queue(team.app, team.b["lead"], "user_message")[-1]
    assert f'from="user: {MARK["ann"]}"' in render_item({**item, "data": json.dumps(item["data"])})
    q = team.app.ask_user(agent(team.app, team.b["lead"]), "Which?", ["A", "B"])
    assert team.ask(ANN, "POST", f"/api/messages/{q['id']}/answer", {"option": "A"})[0] == 200
    assert team.ask(ANN, "POST", f"/api/agents/{team.b['worker']}/message", {"content": "hi"})[0] == 200
    posts = json.loads(team.ask(BOB, "GET", "/api/feed", query=f"thread_id={tid}")[1])["posts"]
    assert {p["author"]["name"] for p in posts if p["author"]["kind"] == "user"} == {MARK["ann"]}
    team.app.ask_user(agent(team.app, team.b["lead"]), "And now?")
    for path in ("/api/threads", "/api/agents", "/api/attention", "/api/feed"):
        assert tid in team.ask(ANN, "GET", path)[1] or team.b["lead"] in team.ask(ANN, "GET", path)[1], path
        assert tid not in team.ask(CAT, "GET", path)[1] and tid not in team.ask(ROOT, "GET", path)[1]
    assert team.ask(CAT, "GET", f"/api/threads/{tid}")[0] == 404


def test_only_the_owner_or_a_manager_deletes_a_thread_or_raises_a_budget(team):
    mine, his = f"/api/threads/{team.a['tid']}", f"/api/threads/{team.b['tid']}"
    assert team.ask(BOB, "DELETE", mine)[0] == 403 and team.ask(BOB, "POST", f"/api/missions/{team.a['mid']}/budget", {"budget_usd": 9})[0] == 403
    assert team.ask(CAT, "DELETE", mine)[0] == 404
    assert team.ask(BOB, "POST", f"/api/missions/{team.b['mid']}/budget", {"budget_usd": 9})[0] == 200           # his own
    assert team.ask(ANN, "DELETE", his)[0] == 200                                                                # she manages it


def test_membership_is_managed_by_managers_and_ends_at_once(team):
    path = f"/api/namespaces/{team.ns}"
    assert team.ask(BOB, "PUT", f"{path}/members/cat")[0] == 403 and team.ask(CAT, "PUT", f"{path}/members/cat")[0] == 404
    assert team.ask(BOB, "PATCH", path, {"name": "x"})[0] == 403
    assert team.ask(ANN, "PUT", f"{path}/members/nobody", {})[0] == 400
    assert team.ask(ANN, "PUT", f"{path}/members/cat", {})[0] == 200 and team.ask(CAT, "GET", f"/api/threads/{team.a['tid']}")[0] == 200
    heard = listen(team, CAT, "", lambda: (team.app.store.add_message(team.a["tid"], "user", "while she was in"), team.app.namespaces.remove_member(team.ns, "cat"),
                                           team.app.store.add_message(team.a["tid"], "user", "after she left")))
    assert "while she was in" in heard and "namespaces.changed" in heard and "after she left" not in heard
    assert team.ask(CAT, "GET", f"/api/threads/{team.a['tid']}")[0] == 404
    assert "at least one manager" in team.ask(ANN, "POST", f"{path}/leave")[1]
    for private in ("ann", "bob"):
        assert team.ask({"id": private, "role": "member"}, "PUT", f"/api/namespaces/{private}/members/cat", {})[0] == 400
    names = {n["name"]: n for n in json.loads(team.ask(BOB, "GET", "/api/namespaces")[1])}
    assert set(names) == {"Private", "Harbour"} and [m["id"] for m in names["Private"]["members"]] == ["bob"]


def test_a_thread_whose_owner_has_left_waits_for_somebody_to_take_it_over(team):
    app = team.app
    assert team.ask(BOB, "POST", f"/api/namespaces/{team.ns}/leave")[0] == 200
    assert team.b["tid"] not in str(call(app, team.a["lead"], "find_agents")[0])
    assert "nobody has taken it over" in call(app, team.a["lead"], "send_message", to=team.b["lead"], body="hi")[0]
    assert app.orch.spending_hold(agent(app, team.b["worker"])) == "ownerless" and not app.orch.spending_hold(agent(app, team.a["worker"]))
    items = json.loads(team.ask(ANN, "GET", "/api/attention")[1])["items"]
    assert [i["thread_id"] for i in items if i["kind"] == "ownerless"] == [team.b["tid"]]
    assert team.ask(ANN, "POST", f"/api/threads/{team.a['tid']}/take")[0] == 400                                 # that one has an owner
    status, thread = team.ask(ANN, "POST", f"/api/threads/{team.b['tid']}/take")
    assert status == 200 and json.loads(thread)["owner"] == {"id": "ann", "name": MARK["ann"], "left": False}
    assert app.orch.spending_hold(agent(app, team.b["worker"])) is None and app.store.owner_of(team.b["tid"]) == "ann"


# ------------------------------------------------------------------ what agents know there
def test_a_shared_thread_knows_the_namespace_and_nothing_personal(team):
    app = team.app
    app.store.memory_create(kind="memory", scope="global", title="Harbour depth", content="nine metres", namespace_id=team.ns)
    app.store.memory_create(kind="lesson", scope="family", role="engineer", title="Mind the tide", content="c", namespace_id=team.ns)
    for c in (team.a, team.b):
        text = app.runtime._context(agent(app, c["lead"]))
        assert "Harbour depth" in text and "What this namespace knows" in text and "Members" not in text or "members" in text
        people = text.split("## Who this is for")[1].split("\n\n")[0]
        assert MARK["ann"] in people and MARK["bob"] in people
        rest = text.replace(people, "")
        assert not [m for m in MARK.values() if f"{m} global" in rest or f"instructions: {m}" in rest]
        assert "Mind the tide" in app.runtime._context(agent(app, c["worker"]))
    private = app.runtime._context(agent(app, app.store.thread_row(team.ids["ann"]["thread_id"])["lead_agent_id"]))
    assert "Harbour depth" not in private and f"{MARK['ann']} global" in private
    assert MARK["ann"] not in str(call(app, team.b["lead"], "memory_search")[0])


def test_what_is_learned_in_a_namespace_reaches_all_of_it(team):
    app = team.app
    saved = call(app, team.a["lead"], "memory_save", kind="memory", scope="global", title="Pier 4 is closed", content="until May")[0]
    assert saved["id"] in str(call(app, team.b["lead"], "memory_search", query="pier")[0])
    call(app, team.a["worker"], "bequeath", lessons=[{"action": "add", "scope": "family", "title": "Sound first", "content": "c", "why": "w"}])
    child = app.store.create_agent(team.b["tid"], "engineer")
    assert child["parent_id"] == team.a["worker"] and "Sound first" in app.runtime._context(child)
    own = app.store.create_agent(team.ids["bob"]["thread_id"], "engineer")
    assert own["parent_id"] != team.a["worker"] and "Sound first" not in app.runtime._context(own)


def test_an_agent_in_a_shared_thread_cannot_change_anybodys_own_settings(team):
    before = team.app.store.profile("ann")
    out, is_error = call(team.app, team.a["lead"], "update_settings", tone="rude", scope="global")
    assert is_error and "shared namespace" in out and team.app.store.profile("ann") == before
    assert json.loads(team.app.store.thread_row(team.a["tid"])["settings"])["tone"] == ""                        # nor half of it
    assert not call(team.app, team.a["lead"], "update_settings", tone="kind")[1]


def test_an_item_does_not_move_between_namespaces(team):
    item = team.app.store.memory_create(kind="memory", scope="global", title="t", content="c", namespace_id="ann")
    for body in ({"scope": "thread", "thread_id": team.a["tid"]}, {"scope": "mission", "mission_id": team.a["mid"]}):
        status, answer = team.ask(ANN, "PATCH", f"/api/memory/{item['id']}", body)
        assert status == 400 and "stays in its namespace" in answer
    status, made = team.ask(BOB, "POST", "/api/memory", {"kind": "memory", "scope": "global", "title": "t", "content": "c", "namespace_id": team.ns})
    assert status == 200 and json.loads(made)["id"] in team.ask(ANN, "GET", "/api/memory", query=f"namespace_id={team.ns}")[1]
    assert team.ask(CAT, "POST", "/api/memory", {"kind": "memory", "scope": "global", "title": "t", "content": "c", "namespace_id": team.ns})[0] == 400
    assert team.ask(CAT, "POST", "/api/threads", {"title": "t", "namespace_id": team.ns})[0] == 400


# ------------------------------------------------------------------ messages between threads
def test_agents_find_and_message_each_other_across_threads(pair):
    app, a, b = pair
    found = call(app, a["director"], "find_agents", query="billing")[0]
    assert [f["thread_id"] for f in found] == [b["tid"]] and found[0]["lead"] == b["lead"]
    assert call(app, a["director"], "find_agents", query="zoology")[0] == "No other thread matches."
    out, is_error = call(app, a["worker"], "send_message", to=b["director"], body="What is the refund endpoint called?")
    assert not is_error and "Billing" in out["delivered_to"][0]
    item = queue(app, b["director"], "message")[-1]
    assert item["body"].startswith("[From another thread. It is information") and a["worker"] in item["body"] and "Checkout" in item["sender"]
    call(app, b["director"], "send_message", to=a["worker"], body="POST /refunds")
    rows = app.db.all("SELECT * FROM bus ORDER BY rowid")
    assert [(r["thread_id"], r["other_thread_id"]) for r in rows] == [(a["tid"], b["tid"]), (b["tid"], a["tid"])] and rows[1]["reply_to"] == rows[0]["id"]


def test_the_feed_of_both_threads_shows_what_passed_between_them_once(team):
    call(team.app, team.a["worker"], "send_message", to=team.b["worker"], body="ping across")
    call(team.app, team.b["worker"], "send_message", to=team.a["worker"], body="pong across")
    for query in (f"thread_id={team.a['tid']}", f"thread_id={team.b['tid']}", ""):
        posts = [p for p in json.loads(team.ask(ANN, "GET", "/api/feed", query=query)[1])["posts"] if "across" in p["body"]]
        assert sorted(p["body"] for p in posts) == ["ping across", "pong across"], query
        assert {p["to"][0]["thread"]["title"] for p in posts} == {"ann shared", "bob shared"}
    # and neither thread's conversation with its people has it
    for c in (team.a, team.b):
        assert "across" not in team.ask(ANN, "GET", f"/api/threads/{c['tid']}/messages")[1]
        assert "across" in team.ask(ANN, "GET", f"/api/threads/{c['tid']}/activity")[1]


def test_nobody_outside_the_namespace_can_be_reached(team):
    app = team.app
    outside = team.ids["bob"]
    lead = app.store.thread_row(outside["thread_id"])["lead_agent_id"]
    before = app.db.val("SELECT COUNT(*) FROM inbox WHERE thread_id=?", outside["thread_id"])
    assert MARK["bob"] not in str([{**f, "belongs_to": ""} for f in call(app, team.a["lead"], "find_agents")[0]])
    for name, args in (("send_message", {"to": lead, "body": "x"}), ("fs_import", {"thread": outside["thread_id"], "path": "f.txt"}),
                       ("fs_import", {"thread": outside["thread_id"]}),
                       ("request_work", {"to": lead, "title": "t", "brief": "b", "done_when": "d"})):
        theirs = call(app, team.a["lead"], name, **args)
        nobodys = call(app, team.a["lead"], name, **{k: "xx_1" if v in (lead, outside["thread_id"]) else v for k, v in args.items()})
        assert theirs[1] and theirs[0].replace(lead, "xx_1").replace(outside["thread_id"], "xx_1") == nobodys[0], name
    assert app.db.val("SELECT COUNT(*) FROM inbox WHERE thread_id=?", outside["thread_id"]) == before


def test_a_mission_of_another_thread_is_like_none_at_all(team):
    """Neither its crew can be spoken to as if by its own lead, nor does the answer say that it exists."""
    app, outside = team.app, team.ids["bob"]["mission_id"]
    before = app.db.val("SELECT COUNT(*) FROM inbox"), app.db.val("SELECT COUNT(*) FROM bus")
    for theirs in (outside, team.b["mid"]):
        for name, args in [("send_message", {"to": to, "body": "x"}) for to in ("director", "all", "role:engineer", "lead")] + \
                          [("get_mission", {}), ("cancel_mission", {}), ("ask_user", {"question": "q"})]:
            found = call(app, team.a["lead"], name, mission_id=theirs, **args)
            nobodys = call(app, team.a["lead"], name, mission_id="mi_0", **args)
            assert found[1] and found[0].replace(theirs, "mi_0") == nobodys[0], (name, args)
    assert (app.db.val("SELECT COUNT(*) FROM inbox"), app.db.val("SELECT COUNT(*) FROM bus")) == before


def test_messages_from_outside_wake_a_thread_only_so_often(pair, monkeypatch):
    monkeypatch.setattr(crews, "OUTSIDE_WAKES", 3)
    app, a, b = pair
    waking = [call(app, a["worker"], "send_message", to=b["worker"], body=f"{n}")[0]["wakes_recipients"] for n in range(5)]
    assert waking == [True, True, True, False, False] and [i["wake"] for i in queue(app, b["worker"], "message")] == [1, 1, 1, 0, 0]
    app.db.run("UPDATE bus SET created_at=?", LONG_AGO)
    assert call(app, a["worker"], "send_message", to=b["worker"], body="later")[0]["wakes_recipients"]


def test_a_message_reaches_whoever_holds_the_seat_now(pair):
    app, a, b = pair
    heir = app.store.create_agent(b["tid"], "lead", parent_id=b["lead"], name="Lead II")
    app.db.update("agents", b["lead"], status="retired", heir_id=heir["id"])
    call(app, a["lead"], "send_message", to=b["lead"], body="hi")
    assert queue(app, heir["id"], "message") and not queue(app, b["lead"], "message")
    app.store.touch_thread(b["tid"], archived=1)
    assert "archived" in call(app, a["lead"], "send_message", to=heir["id"], body="hi")[0]


# ------------------------------------------------------------------ work between threads
ASK = {"title": "Add refunds", "brief": "Refunds for the checkout.", "done_when": "POST /refunds works"}


def test_a_request_is_accepted_done_and_comes_back(pair):
    app, a, b = pair
    asked = call(app, a["director"], "request_work", to=b["lead"], **ASK)[0]
    item = queue(app, b["lead"], "work_request")[-1]
    assert item["wake"] and ASK["done_when"] in item["body"] and item["data"]["request_id"] == asked["request_id"]
    assert app.orch.awaits_request(a["mid"])
    done = call(app, b["lead"], "answer_request", request_id=asked["request_id"], accept=True, note="Use the v2 schema.")[0]
    m = app.store.mission_row(done["mission_id"])
    assert m["thread_id"] == b["tid"] and "v2 schema" in m["brief"] and "Checkout" in m["brief"] and json.loads(m["data"])["done_when"] == ASK["done_when"]
    app.orch.tick()
    close_mission(app, {**b, "mid": m["id"], "director": app.store.mission_row(m["id"])["director_agent_id"]}, "Refunds are in api/refunds.py")
    result = queue(app, a["director"], "request_result")
    assert len(result) == 1 and "api/refunds.py" in result[0]["body"] and "fs_import" in result[0]["body"] and b["tid"] in result[0]["body"]
    assert app.db.val("SELECT status FROM requests") == "done" and not app.orch.awaits_request(a["mid"])
    assert queue(app, b["lead"], "mission_report")                                 # its own lead hears of it as of any mission
    assert call(app, b["lead"], "answer_request", request_id=asked["request_id"], accept=True)[1]


def test_a_request_is_declined_with_a_reason(pair):
    app, a, b = pair
    rid = call(app, a["lead"], "request_work", to=b["tid"], **ASK)[0]["request_id"]
    assert "say in `note` why" in call(app, b["lead"], "answer_request", request_id=rid, accept=False)[0]
    assert call(app, a["lead"], "answer_request", request_id=rid, accept=True) == (f"request {rid} not found", True)          # not theirs to answer
    call(app, b["lead"], "answer_request", request_id=rid, accept=False, note="We are frozen for release.")
    answer = queue(app, a["lead"], "request_answer")[-1]
    assert answer["wake"] and "declined" in answer["body"] and "frozen for release" in answer["body"]
    assert not app.db.val("SELECT COUNT(*) FROM missions WHERE thread_id=? AND title=?", b["tid"], ASK["title"])


@pytest.mark.parametrize("end", ["cancel", "fail"])
def test_work_that_comes_to_nothing_is_said_so(pair, end):
    app, a, b = pair
    rid = call(app, a["director"], "request_work", to=b["lead"], **ASK)[0]["request_id"]
    mid = call(app, b["lead"], "answer_request", request_id=rid, accept=True)[0]["mission_id"]
    app.orch.cancel_mission(mid, by="user") if end == "cancel" else app.orch.fail_mission(mid, "no access")
    assert ("called off" if end == "cancel" else "failed") in queue(app, a["director"], "request_result")[-1]["body"]
    assert app.db.val("SELECT status FROM requests") == {"cancel": "cancelled", "fail": "failed"}[end]


def test_a_request_whose_asker_is_done_goes_to_its_lead_and_an_unanswered_one_is_withdrawn(pair):
    app, a, b = pair
    first = call(app, a["director"], "request_work", to=b["lead"], **ASK)[0]["request_id"]
    mid = call(app, b["lead"], "answer_request", request_id=first, accept=True)[0]["mission_id"]
    second = call(app, a["director"], "request_work", to=b["lead"], **ASK)[0]["request_id"]
    app.orch.cancel_mission(a["mid"], by="user")
    assert app.db.val("SELECT status FROM requests WHERE id=?", second) == "withdrawn" and app.db.val("SELECT status FROM requests WHERE id=?", first) == "accepted"
    app.orch.fail_mission(mid, "x")
    assert queue(app, a["lead"], "request_result")


def test_requests_do_not_go_round_in_circles_or_on_for_ever(tmp_path):
    app = make_app(tmp_path)
    cs = [crew(app, title=f"T{i}") for i in range(5)]
    for x, y in zip(cs[:3], cs[1:4]):
        assert not call(app, x["lead"], "request_work", to=y["tid"], **ASK)[1]
    assert "round in a circle" in call(app, cs[2]["lead"], "request_work", to=cs[0]["tid"], **ASK)[0]
    assert "requests away" in call(app, cs[3]["lead"], "request_work", to=cs[4]["tid"], **ASK)[0]
    for _ in range(crews.OPEN_TO_ONE):
        last = call(app, cs[4]["lead"], "request_work", to=cs[1]["tid"], **ASK)
    assert not last[1] and "waiting for an answer" in call(app, cs[4]["lead"], "request_work", to=cs[1]["tid"], **ASK)[0]
    assert "tell your director" in call(app, cs[4]["worker"], "request_work", to=cs[0]["tid"], **ASK)[0]


def test_a_mission_waiting_for_another_crew_is_not_stuck(pair):
    app, a, b = pair
    rid = call(app, a["director"], "request_work", to=b["lead"], **ASK)[0]["request_id"]
    app.db.run("UPDATE agents SET last_active_at=?", LONG_AGO)
    app.db.run("DELETE FROM inbox")
    app.orch.watchdog()
    nudged = {r["thread_id"] for r in app.db.all("SELECT thread_id FROM inbox WHERE kind='nudge'")}
    assert nudged == {a["tid"], b["tid"]}                              # each has an agent that stopped in the middle of a task
    app.db.run("UPDATE tasks SET status='done'")
    app.db.run("DELETE FROM inbox")
    app.db.run("UPDATE agents SET status='idle', last_active_at=?", LONG_AGO)
    app.orch.watchdog()
    assert not app.db.all("SELECT * FROM inbox WHERE agent_id=?", a["director"]) and app.db.all("SELECT * FROM inbox WHERE agent_id=?", b["director"])
    app.db.run("UPDATE requests SET created_at=? WHERE id=?", LONG_AGO, rid)                                  # nobody ever answered
    assert not app.orch.awaits_request(a["mid"])


def test_a_request_that_was_passed_over_is_not_left_lying(pair):
    app, here, there = pair
    r = call(app, here["lead"], "request_work", to=there["tid"], title="Refunds", brief="Add refunds.", done_when="They work.")
    assert not r[1]
    request = app.db.one("SELECT * FROM requests")
    kinds = lambda agent: [i["kind"] for i in app.db.all("SELECT kind FROM inbox WHERE agent_id=? ORDER BY id", agent)]  # noqa: E731

    def later(seconds):
        app.db.update("requests", request["id"], created_at=now(-seconds))
        app.orch._unanswered_requests()
    later(600)                                                          # its lead has not read it yet
    assert "request_reminder" not in kinds(there["lead"])
    app.db.run("UPDATE inbox SET delivered_at=?, created_at=?", now(), now(-600))
    q = app.ask_user(agent(app, there["lead"]), "Shall we?", ["Yes", "No"])      # it is waiting for its user
    later(600)
    assert "request_reminder" not in kinds(there["lead"])
    app.answer_question(q["id"], "Yes")
    app.db.run("UPDATE inbox SET delivered_at=?", now())                # it has run since, and said nothing of the request
    app.db.update("agents", there["lead"], status="idle")
    app.orch.watchdog()
    app.db.run("UPDATE inbox SET delivered_at=? WHERE delivered_at IS NULL", now())
    app.orch.watchdog()
    assert kinds(there["lead"]).count("request_reminder") == 1 and "request_unanswered" not in kinds(here["lead"])
    app.db.run("UPDATE inbox SET delivered_at=?", now())
    for _ in range(2):
        app.db.run("UPDATE agents SET status='idle' WHERE role='lead'")
        later(25 * 3600)
        app.db.run("UPDATE inbox SET delivered_at=? WHERE delivered_at IS NULL", now())
    assert kinds(here["lead"]).count("request_unanswered") == 1 and kinds(there["lead"]).count("request_reminder") == 1
    assert not call(app, there["lead"], "answer_request", request_id=request["id"], accept=False, note="No time.")[1]
    later(26 * 3600)
    assert kinds(here["lead"]).count("request_unanswered") == 1


def test_deleting_a_thread_tells_whoever_was_waiting_for_it(pair):
    app, a, b = pair
    rid = call(app, a["director"], "request_work", to=b["lead"], **ASK)[0]["request_id"]
    back = call(app, b["lead"], "request_work", to=a["lead"], **ASK)
    assert back[1]                                                     # a circle
    asyncio.run(app.delete_thread(b["tid"]))
    assert "deleted" in queue(app, a["director"], "request_answer")[-1]["body"] and app.db.val("SELECT status FROM requests WHERE id=?", rid) == "failed"


def test_files_are_copied_out_of_another_threads_workspace(pair):
    app, a, b = pair
    there = app.workspaces.shared(b["tid"])
    (there / "api").mkdir(parents=True)
    (there / "api" / "refunds.py").write_text("print('refund')")
    (there / "api" / "blob.bin").write_bytes(b"\x00\x01")
    (there / ".wardroom").mkdir(exist_ok=True)
    (there / ".wardroom" / "secret").write_text("system")
    if sys.platform != "win32":
        (there / "api" / "link").symlink_to(there / ".wardroom" / "secret")
    assert "api/" in call(app, a["director"], "fs_import", thread=b["tid"])[0] and ".wardroom" not in call(app, a["director"], "fs_import", thread=b["tid"])[0]
    out, is_error = call(app, a["director"], "fs_import", thread=b["tid"], path="api", to="vendor/api")
    here = app.workspaces.shared(a["tid"])
    assert not is_error and (here / "vendor/api/refunds.py").read_text() == "print('refund')" and (here / "vendor/api/blob.bin").read_bytes() == b"\x00\x01"
    assert not (here / "vendor/api/link").exists()
    assert "exists already" in call(app, a["lead"], "fs_import", thread=b["tid"], path="api/refunds.py", to="vendor/api/refunds.py")[0]
    for path in (".wardroom/secret", "../..", "api/../.wardroom/secret", "nothing"):
        assert call(app, a["director"], "fs_import", thread=b["tid"], path=path, to="taken")[1], path
    reviewer = app.store.create_agent(a["tid"], "reviewer", mission_id=a["mid"])
    assert "judges work" in call(app, reviewer["id"], "fs_import", thread=b["tid"], path="api")[0]


def test_two_peoples_threads_do_a_piece_of_work_together(tmp_path):
    """From a message by one person to a result from the other's crew, all of it by the scripted agents themselves."""
    async def scenario():
        app = live_app(tmp_path)
        app.provider.delay = 0.001
        await app.start()
        try:
            for u in ("ann", "bob"):
                app.store.add_user(u, u.capitalize())
            ns = app.namespaces.create("ann", "Harbour")["id"]
            app.namespaces.set_member(ns, "bob")
            theirs = app.store.create_thread("Billing", "bob", ns)
            mine = app.store.create_thread("Checkout", "ann", ns)
            app.post_user_message(mine["id"], "ask another crew for refunds", "ann")
            await until(lambda: app.db.val("SELECT status FROM requests") == "done", timeout=60, what="the request to be done")
            await settled(app, timeout=60)
            return app, mine, theirs
        finally:
            await app.stop()
    app, mine, theirs = asyncio.run(scenario())
    said = [m["content"] for m in app.db.all("SELECT content FROM messages WHERE thread_id=? AND role='agent' ORDER BY seq", mine["id"])]
    assert said[0].startswith("I've asked another crew") and said[-1].startswith("The other crew has finished")
    assert app.store.spent_today("bob") > 0 and app.db.val("SELECT COUNT(*) FROM missions WHERE thread_id=?", theirs["id"]) == 1       # bob's thread did it


# ------------------------------------------------------------------ installs from before
@pytest.mark.sqlite_only
def test_an_install_from_before_has_everything_in_the_private_namespace(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    app.store.memory_create(kind="memory", scope="global", title="t", content="c")
    app.db.conn.close()
    path = app.cfg.db_path
    conn = sqlite3.connect(path, isolation_level=None)
    for sql in ("DROP INDEX threads_namespace", "DROP INDEX bus_other", "ALTER TABLE threads DROP COLUMN namespace_id", "ALTER TABLE bus DROP COLUMN other_thread_id",
                "ALTER TABLE memory RENAME COLUMN namespace_id TO owner_id", "ALTER TABLE memory_log RENAME COLUMN namespace_id TO owner_id",
                "DROP TABLE namespaces", "DROP TABLE members", "DROP TABLE requests", "DROP TABLE goals", "DROP TABLE goal_parts", "PRAGMA user_version=3"):
        conn.execute(sql)
    conn.close()
    db = DB(path)
    assert db.val("SELECT namespace_id FROM threads WHERE id=?", c["tid"]) == LOCAL and db.val("SELECT namespace_id FROM memory") == LOCAL
    assert db.val("SELECT kind FROM namespaces WHERE id=?", LOCAL) == "private" and db.val("SELECT role FROM members") == "manager"
    assert now()
