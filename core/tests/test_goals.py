"""Shared goals: parts that go to threads, start when what they need is done, and come together again."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import goals  # noqa: E402
from wardroom.attention import attention  # noqa: E402
from wardroom.viewer import LOCAL_USER, Viewer  # noqa: E402

from helpers_lineage import call, close_mission, crew, http, settled  # noqa: E402
from test_crews import CAT, queue, team  # noqa: E402,F401
from test_long_mission import LONG_AGO, agent, make_app  # noqa: E402
from test_owners import ANN, BOB, world  # noqa: E402,F401
from test_pipeline import make_app as live_app, until  # noqa: E402


def part(key, *needs, **more):
    return {"key": key, "title": key.title(), "brief": f"Do {key}.", "done_when": f"{key} works", "depends_on": list(needs), **more}


def goal(tmp_path, **kw):
    app = make_app(tmp_path)
    t = app.store.create_thread("Shop")
    app.orch.open_goal(t["id"], "Open the shop", "A shop that sells.", "Somebody can buy.", "local", **kw)
    return app, t


def parts(app):
    return {p["key"]: p for p in app.db.all("SELECT * FROM goal_parts")}


def finish(app, key, report="It is in out/."):
    p = parts(app)[key]
    mid = app.db.val("SELECT mission_id FROM requests WHERE id=?", p["request_id"])
    app.orch.tick()
    app.orch.tick()
    m = app.store.mission_row(mid)
    close_mission(app, {"mid": mid, "director": m["director_agent_id"]}, report)


# ------------------------------------------------------------------ from plan to end
def test_parts_start_when_what_they_need_is_done_and_are_given_its_results(tmp_path):
    app, t = goal(tmp_path)
    app.apply_global_settings({"limits": {"max_concurrent_missions": 9}})
    out = call(app, t["lead_agent_id"], "goal_plan", parts=[part("api"), part("web"), part("launch", "api", "web")])[0]
    assert [p["status"] for p in out["parts"]] == ["working", "working", "waiting"]
    ps = parts(app)
    assert ps["api"]["thread_id"] != ps["web"]["thread_id"] and {app.store.owner_of(ps[k]["thread_id"]) for k in ("api", "web")} == {"local"}
    brief = app.db.val("SELECT m.brief FROM requests r JOIN missions m ON m.id=r.mission_id WHERE r.id=?", ps["api"]["request_id"])
    assert "A shop that sells" in brief and "Do api" in brief and "- web: Web" in brief
    finish(app, "api", "The api is in out/api.")
    assert parts(app)["launch"]["status"] == "waiting" and not queue(app, t["lead_agent_id"], "goal_ready")
    finish(app, "web", "The page is in out/web.")
    launch = parts(app)["launch"]
    assert launch["status"] == "working"
    brief = app.db.val("SELECT brief FROM missions WHERE thread_id=?", launch["thread_id"])
    assert "The api is in out/api." in brief and "The page is in out/web." in brief and f'fs_import` with thread "{ps["api"]["thread_id"]}"' in brief
    assert "not settled yet: launch" in call(app, t["lead_agent_id"], "goal_finish", report="r")[0]
    finish(app, "launch")
    assert len(queue(app, t["lead_agent_id"], "goal_ready")) == 1 and len(queue(app, t["lead_agent_id"], "request_result")) == 3
    assert call(app, t["lead_agent_id"], "goal_finish", report="Open for business.")[0]["status"] == "done"
    g = app.db.one("SELECT * FROM goals")
    assert (g["status"], g["report"]) == ("done", "Open for business.") and app.orch.goal_of(t["id"]) is None


def test_a_part_goes_to_a_thread_that_knows_the_subject_or_stays_here(tmp_path):
    app, t = goal(tmp_path)
    c = crew(app, title="Billing")
    call(app, t["lead_agent_id"], "goal_plan", parts=[part("pay", thread=c["tid"]), part("own", thread="here")])
    ps = parts(app)
    assert ps["pay"]["status"] == "asked" and ps["own"]["status"] == "working" and ps["own"]["thread_id"] == t["id"]
    rid = queue(app, c["lead"], "work_request")[-1]["data"]["request_id"]
    call(app, c["lead"], "answer_request", request_id=rid, accept=True)
    assert parts(app)["pay"]["status"] == "working"
    finish(app, "own")
    assert parts(app)["own"]["status"] == "done" and not queue(app, t["lead_agent_id"], "request_result")         # it has the mission report
    assert "Goal: Open the shop" in call(app, c["lead"], "goal_board")[0] and "Goal: Open the shop" in app.runtime._context(agent(app, t["lead_agent_id"]))


def test_a_blocked_part_waits_for_a_decision_and_what_needs_it_waits_too(tmp_path):
    app, t = goal(tmp_path)
    c = crew(app, title="Billing")
    lead = t["lead_agent_id"]
    call(app, lead, "goal_plan", parts=[part("pay", thread=c["tid"]), part("ship", "pay")])
    rid = queue(app, c["lead"], "work_request")[-1]["data"]["request_id"]
    call(app, c["lead"], "answer_request", request_id=rid, accept=False, note="Frozen until May.")
    p = parts(app)
    assert p["pay"]["status"] == "blocked" and "Frozen until May" in p["pay"]["note"] and p["ship"]["status"] == "waiting" and queue(app, lead, "request_answer")
    assert call(app, lead, "goal_update", key="pay", action="retry", thread="new", brief="Do it simply.")[0]["status"] == "working"
    mid = app.db.val("SELECT mission_id FROM requests WHERE id=?", parts(app)["pay"]["request_id"])
    assert app.store.mission_row(mid)["brief"].startswith("Do it simply.")
    app.orch.fail_mission(mid, "no access")
    assert parts(app)["pay"]["status"] == "blocked"
    call(app, lead, "goal_update", key="pay", action="drop")
    assert parts(app)["ship"]["status"] == "working"                         # it no longer waits for it


def test_dropping_a_part_stops_its_crew_without_telling_the_lead_what_it_decided(tmp_path):
    app, t = goal(tmp_path)
    call(app, t["lead_agent_id"], "goal_plan", parts=[part("a"), part("b")])
    mid = app.db.val("SELECT mission_id FROM requests WHERE id=?", parts(app)["a"]["request_id"])
    call(app, t["lead_agent_id"], "goal_update", key="a", action="drop")
    assert app.store.mission_row(mid)["status"] == "cancelled" and not queue(app, t["lead_agent_id"], "request_result") and parts(app)["a"]["status"] == "dropped"


def test_more_parts_can_be_added_when_the_whole_does_not_hold(tmp_path):
    app, t = goal(tmp_path)
    lead = t["lead_agent_id"]
    call(app, lead, "goal_plan", parts=[part("a")])
    finish(app, "a")
    assert len(queue(app, lead, "goal_ready")) == 1
    call(app, lead, "goal_plan", parts=[part("fix", "a")])
    finish(app, "fix")
    assert len(queue(app, lead, "goal_ready")) == 2


@pytest.mark.parametrize("bad, why", [([part("a", "b"), part("b", "a")], "wait for each other"), ([part("a", "x")], "no other part"), ([part("a", "a")], "no other part"),
                                      ([part("a"), part("a")], "is taken"), ([{"key": "a"}], "needs a key"), ([], "at least one"), ([part("a", thread="th_nowhere")], "no other thread"),
                                      ([part(f"p{n}") for n in range(goals.MAX_PARTS + 1)], "at most")])
def test_a_plan_that_cannot_work_changes_nothing(tmp_path, bad, why):
    app, t = goal(tmp_path)
    out, is_error = call(app, t["lead_agent_id"], "goal_plan", parts=bad)
    assert is_error and why in out and not parts(app) and app.db.val("SELECT COUNT(*) FROM threads") == 1


def test_a_goal_is_not_divided_into_goals(tmp_path):
    app, t = goal(tmp_path)
    call(app, t["lead_agent_id"], "goal_plan", parts=[part("a")])
    inner = app.store.thread_row(parts(app)["a"]["thread_id"])["lead_agent_id"]
    args = {"title": "t", "brief": "b", "done_when": "d"}
    assert "not divided into goals again" in call(app, inner, "goal_start", **args)[0]
    assert "coordinates a goal already" in call(app, t["lead_agent_id"], "goal_start", **args)[0]
    assert "coordinates no open goal" in call(app, inner, "goal_plan", parts=[part("z")])[0]
    other = app.store.create_thread("Other")
    assert not call(app, other["lead_agent_id"], "goal_start", **args)[1]


# ------------------------------------------------------------------ the user's side
def test_a_plan_can_be_seen_before_anything_starts(tmp_path):
    app, t = goal(tmp_path, show_plan=True)
    out = call(app, t["lead_agent_id"], "goal_plan", parts=[part("a")])[0]
    assert out["parts"][0]["status"] == "waiting" and "wants" not in out["note"] and app.db.val("SELECT COUNT(*) FROM missions") == 0
    assert [i["kind"] for i in attention(Viewer(app, LOCAL_USER))["items"]] == ["goal_plan"]
    app.orch.start_goal(app.db.val("SELECT id FROM goals"))
    assert parts(app)["a"]["status"] == "working" and not attention(Viewer(app, LOCAL_USER))["items"]


def test_calling_a_goal_off_stops_its_own_threads_and_leaves_other_peoples(team):
    app = team.app
    status, made = team.ask(ANN, "POST", "/api/goals", {"title": "Big", "brief": "Do it.", "namespace_id": team.ns})
    g = json.loads(made)
    assert status == 200 and g["status"] == "planning" and [i["wake"] for i in queue(app, app.store.thread_row(g["thread_id"])["lead_agent_id"], "goal")] == [0]
    lead = app.store.thread_row(g["thread_id"])["lead_agent_id"]
    call(app, lead, "goal_plan", parts=[part("own"), part("his", thread=team.b["tid"]), part("asked", thread=team.a["tid"]), part("later", "own")])
    his = [i for i in queue(app, team.b["lead"], "work_request")][-1]["data"]["request_id"]
    call(app, team.b["lead"], "answer_request", request_id=his, accept=True)
    seen = json.loads(team.ask(BOB, "GET", f"/api/goals/{g['id']}")[1])
    assert {p["key"]: p["status"] for p in seen["parts"]} == {"own": "working", "his": "working", "asked": "asked", "later": "waiting"}
    assert next(p for p in seen["parts"] if p["key"] == "his")["owner"]["id"] == "bob"
    assert team.ask(CAT, "GET", f"/api/goals/{g['id']}")[0] == 404 and g["id"] not in team.ask(CAT, "GET", "/api/goals")[1]
    assert team.ask(BOB, "POST", f"/api/goals/{g['id']}/close")[0] == 403
    assert team.ask(ANN, "POST", f"/api/goals/{g['id']}/close")[0] == 200
    state = {r["title"]: (r["status"], app.db.val("SELECT status FROM missions WHERE id=?", r["mission_id"])) for r in app.db.all("SELECT * FROM requests WHERE part_id IS NOT NULL")}
    assert state["Own"] == ("cancelled", "cancelled") and state["His"][0] == "accepted" and state["His"][1] in ("queued", "running") and state["Asked"] == ("withdrawn", None)


def test_a_goal_that_has_gone_quiet_is_prompted_and_then_shown_to_the_user(tmp_path):
    app, t = goal(tmp_path)
    lead = t["lead_agent_id"]

    def quiet():
        app.db.run("DELETE FROM inbox")
        app.db.run("UPDATE agents SET last_active_at=?, status='idle'", LONG_AGO)
        app.orch.watchdog()
        return len(queue(app, lead, "nudge"))
    assert [quiet() for _ in range(goals.MAX_NUDGES + 1)] == [1] * goals.MAX_NUDGES + [0]
    assert [i["kind"] for i in attention(Viewer(app, LOCAL_USER))["items"]] == ["goal_stuck"]
    call(app, lead, "goal_plan", parts=[part("a")])
    assert not attention(Viewer(app, LOCAL_USER))["items"] and quiet() == 0


def test_deleting_the_threads_of_a_goal(tmp_path):
    app, t = goal(tmp_path)
    call(app, t["lead_agent_id"], "goal_plan", parts=[part("a"), part("b")])
    asyncio.run(app.delete_thread(parts(app)["a"]["thread_id"]))
    assert parts(app)["a"]["status"] == "blocked"
    b = parts(app)["b"]
    asyncio.run(app.delete_thread(t["id"]))
    assert not app.db.val("SELECT COUNT(*) FROM goals") and not parts(app) and app.db.val("SELECT status FROM missions WHERE thread_id=?", b["thread_id"]) == "cancelled"


def test_one_message_becomes_a_goal_reached_by_three_crews(tmp_path):
    """From the page's form to the final report, all of it by the scripted agents."""
    from dataclasses import replace

    from wardroom import api as api_module
    cfg = replace(live_app(tmp_path).cfg, home=tmp_path / "live")

    async def scenario():
        api = api_module.create_app(cfg)
        app = api.state.core
        app.provider.delay = 0.001
        await app.start()
        try:
            status, g = await http(api, "POST", "/api/goals", {"title": "Open the shop", "brief": "A shop that sells."})
            assert status == 200
            await until(lambda: app.db.val("SELECT status FROM goals") == "done", timeout=90, what="the goal to be reached")
            await settled(app, timeout=60)
            return app, (await http(api, "GET", f"/api/goals/{g['id']}"))[1]
        finally:
            await app.stop()
    app, g = asyncio.run(scenario())
    assert {p["key"]: p["status"] for p in g["parts"]} == {"api": "done", "web": "done", "launch": "done"} and g["report"] and g["spent_usd"] > 0
    done = {p["key"]: p for p in g["parts"]}
    started = app.db.val("SELECT created_at FROM requests WHERE part_id=?", done["launch"]["id"])
    assert started >= max(done["api"]["finished_at"], done["web"]["finished_at"]) and len({p["thread_id"] for p in g["parts"]}) == 3
    assert app.db.val("SELECT content FROM messages WHERE thread_id=? AND role='agent' ORDER BY seq DESC", g["thread_id"]) == "The goal is reached. Every part is done."
