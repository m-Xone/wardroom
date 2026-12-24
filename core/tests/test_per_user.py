"""What belongs to one user inside the engine: their memory, lessons, profile, limits and spending. No agent of one user is
ever shown, or can reach, anything of another's, and no user can take every place or spend for everybody."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.store import DEFAULT_LIMITS  # noqa: E402
from wardroom import tools, upgrade  # noqa: E402
from wardroom.db import DB, LOCAL, now  # noqa: E402

from helpers_lineage import call, crew, settled  # noqa: E402
from test_long_mission import LONG_AGO, Provider, agent, make_app, says  # noqa: E402
from test_owners import ANN, BOB, MARK, ROOT, world  # noqa: E402,F401
from test_pipeline import make_app as live_app  # noqa: E402

SPENT = {"input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0}


def spend(app, user, usd):
    app.db.add_usage(user, "m", {**SPENT, "cost_usd": usd})


def two(tmp_path, workers=1):
    app = make_app(tmp_path)
    for u in ("ann", "bob"):
        app.store.add_user(u, u.capitalize())
    return app, *(crew(app, title=u, tid=app.store.create_thread(u, u)["id"], workers=workers) for u in ("ann", "bob"))


def context(app, agent_id):
    return app.runtime._context(agent(app, agent_id))


# ------------------------------------------------------------------ what agents are shown
def test_an_agent_starts_with_what_is_its_own_users(world):
    for user, other in (("ann", "bob"), ("bob", "ann")):
        for seat in ("lead", "agent_id", "director"):
            ids = world.ids[user]
            aid = world.app.store.thread_row(ids["thread_id"])["lead_agent_id"] if seat == "lead" else ids[seat]
            text = context(world.app, aid)
            assert MARK[user] in text and not [s for s in world.secrets(other) if s in text], (user, seat)
        lead = context(world.app, world.app.store.thread_row(world.ids[user]["thread_id"])["lead_agent_id"])
        assert f"**{MARK[user]} global**" in lead and f"Standing instructions: {MARK[user]}" in lead


def test_no_tool_reaches_another_users_records(world):
    """Every tool, called by one user's lead and by a member of their crew with each id of the other's in every place."""
    app, ann, bob = world.app, world.ids["ann"], world.ids["bob"]
    app.db.update("agents", bob["agent_id"], testament=MARK["bob"])
    app.store.patch_agent_state(bob["agent_id"], bequeathed_at=now())
    theirs, before, called = sorted(set(bob.values())), world.rows("bob"), 0
    # The ids that are handed in come back in the caller's own records (a file of that name, say). What gives a leak away
    # is the word that is in every text of the other user's, and the ids that were never handed in.
    secrets = world.secrets("bob") - set(theirs)
    assert MARK["bob"] in secrets and len(secrets) > 8
    callers = [app.store.thread_row(ann["thread_id"])["lead_agent_id"], ann["director"], ann["agent_id"]]

    def fill(spec, value):
        kind = spec.get("type")
        if "enum" in spec:
            return spec["enum"][0]
        return {"string": value, "integer": 5, "number": 60, "boolean": False, "array": [value], "object": {}}[kind]
    for name, t in tools.REGISTRY.items():
        for caller in callers:
            for value in theirs:
                args = {k: fill(spec, value) for k, spec in t.properties.items() if k in t.required or "id" in k or k in ("to", "version")}
                out, _ = world.loop.run_until_complete(tools.execute(app, agent(app, caller), name, args))
                called += 1
                assert not [s for s in secrets if s in str(out)], (name, value)
        out = world.loop.run_until_complete(tools.execute(app, agent(app, callers[0]), name, {}))[0]
        assert not [s for s in secrets if s in str(out)], name
    assert called > 500 and world.rows("bob") == before


def test_memory_is_searched_changed_and_judged_only_within_ones_own(world):
    app, ann = world.app, world.ids["ann"]
    lead = app.store.thread_row(ann["thread_id"])["lead_agent_id"]
    found = call(app, lead, "memory_search")[0]
    assert found and MARK["bob"] not in str(found) and MARK["ann"] in str(found)
    for row in world.rows("bob")["memory"]:
        for name, args in (("memory_update", {"title": "x"}), ("memory_delete", {})):
            assert call(app, lead, name, id=row["id"], **args) == (f"memory {row['id']} not found", True)
        out = call(app, ann["agent_id"], "bequeath", lessons=[{"action": "drop", "id": row["id"], "why": "x"}])[0]
        assert out["recorded"] == [] and out["refused"][0]["reason"] == "there is no item with this id"


def test_an_agent_descends_only_from_its_own_users(tmp_path):
    app, a, b = two(tmp_path)
    app.store.patch_agent_state(a["worker"], bequeathed_at=now())
    app.store.patch_agent_state(b["worker"], bequeathed_at=now())          # the newest of the role, and somebody else's
    app.store.append_transcript(b["worker"], "assistant", [{"type": "text", "text": "bobs secret plan"}])
    child = app.store.create_agent(app.store.create_thread("t", "ann")["id"], "engineer")
    assert child["parent_id"] == a["worker"]
    assert app.store.create_agent(app.store.create_thread("t", "new")["id"], "engineer")["parent_id"] is None
    app.db.update("agents", child["id"], parent_id=b["worker"])            # even if the database said so
    assert "secret" not in str(call(app, child["id"], "consult_ancestors", query="secret plan")[0])


def test_a_full_estate_makes_room_only_among_ones_own_lessons(tmp_path):
    app, a, b = two(tmp_path)
    for user, n in (("ann", 3), ("bob", 5)):
        app.apply_global_settings({"limits": {"estate_size": 3}}, user)
        for i in range(n):
            app.store.memory_create(kind="lesson", scope="family", role="engineer", title=f"{user} {i}", namespace_id=user)
    out = call(app, a["worker"], "bequeath", lessons=[{"action": "add", "title": "new", "content": "c", "scope": "family", "why": "w"},
                                                      {"action": "add", "title": "bob 1", "content": "c", "scope": "family", "why": "w"}])[0]
    assert len(out["recorded"]) == 2 and all(d["title"].startswith("ann") for d in out["displaced"])
    assert len(app.store.memory_list("bob", scope="family")) == 5 and app.db.val("SELECT namespace_id FROM memory WHERE title='new'") == "ann"


def test_what_changed_is_told_to_ones_own_leads(tmp_path):
    app, a, b = two(tmp_path)
    for c in (a, b):
        app.store.append_transcript(c["lead"], "user", [{"type": "text", "text": "hi"}])
    app.store.memory_create(kind="memory", scope="global", title="bobs birthday", content="in May", namespace_id="bob")
    app.apply_global_settings({"profile": {"instructions": "call me Robert", "verbosity": "terse"}}, "bob")
    told = {}
    for c in (a, b):
        app.runtime._system_notes(agent(app, c["lead"]))
        told[c["tid"]] = str(app.db.all("SELECT content FROM transcript WHERE agent_id=? AND role='system'", c["lead"]))
    assert "birthday" in told[b["tid"]] and "Robert" in told[b["tid"]] and told[a["tid"]] == "[]"
    assert json.loads(app.store.thread_row(a["tid"])["settings"])["verbosity"] == "normal"
    call(app, a["lead"], "update_settings", tone="formal", scope="global")
    assert app.store.profile("ann")["tone"] == "formal" and app.store.profile("bob")["tone"] == ""


def test_two_users_at_work_at_once_never_meet(tmp_path):
    """Whole scripted missions, side by side, then a second round that inherits from the first."""
    words = {"ann": "zebrafinch", "bob": "quagmarsh"}

    async def scenario():
        app = live_app(tmp_path)
        app.provider.delay = 0.001
        await app.start()
        try:
            for user, word in words.items():
                app.store.add_user(user, user)
                app.apply_global_settings({"profile": {"instructions": f"mention {word}"}}, user)
            for n in range(2):
                for user, word in words.items():
                    app.post_user_message(app.store.create_thread(f"{word} {n}", user)["id"], f"remember that my project is {word}")
                    app.post_user_message(app.store.create_thread(f"{word} build {n}", user)["id"], f"Please research and build a prototype of a {word} calculator")
                await settled(app, timeout=90)
        finally:
            await app.stop()
        return app
    app = asyncio.run(scenario())
    rows = app.db.all("SELECT t.owner_id AS owner, a.id, a.parent_id, x.content FROM transcript x JOIN agents a ON a.id=x.agent_id JOIN threads t ON t.id=a.thread_id")
    ids = {u: {r["id"] for r in app.db.all("SELECT a.id FROM agents a JOIN threads t ON t.id=a.thread_id WHERE t.owner_id=?", u)} for u in words}
    ids["ann"] |= {r["id"] for r in app.db.all("SELECT id FROM memory WHERE namespace_id='ann'")}
    ids["bob"] |= {r["id"] for r in app.db.all("SELECT id FROM memory WHERE namespace_id='bob'")}
    for user, other in (("ann", "bob"), ("bob", "ann")):
        mine = "\n".join(r["content"] for r in rows if r["owner"] == user)
        assert words[user] in mine and words[other] not in mine and not [i for i in ids[other] if i in mine]
        assert {r["parent_id"] for r in rows if r["owner"] == user} & ids[user]                     # inheritance did happen
        assert not {r["parent_id"] for r in rows if r["owner"] == user} & ids[other]
        assert app.db.val("SELECT COUNT(*) FROM memory WHERE namespace_id=? AND kind='lesson'", user)
        assert not app.db.val("SELECT COUNT(*) FROM memory WHERE namespace_id=? AND (title LIKE ? OR content LIKE ?)", user, *[f"%{words[other]}%"] * 2)


# ------------------------------------------------------------------ settings
def test_each_user_has_settings_and_only_administrators_change_what_is_shared(world):
    world.app.db.private_namespace("root")                  # as everybody who signs in has
    def patch(user, body):
        status, answer = world.ask(user, "PATCH", "/api/settings", body)
        return status, json.loads(answer)
    status, out = patch(ANN, {"profile": {"tone": "warm"}, "defaults": {"crew_effort": "low"}, "limits": {"daily_budget_usd": 7, "estate_size": 5}})
    assert status == 200 and out["profile"]["tone"] == "warm" and out["limits"]["daily_budget_usd"] == 7 and out["user"] == ANN
    bob = json.loads(world.ask(BOB, "GET", "/api/settings")[1])
    assert (bob["profile"]["tone"], bob["defaults"]["crew_effort"], bob["limits"]["daily_budget_usd"], bob["limits"]["estate_size"]) == ("", "high", DEFAULT_LIMITS["daily_budget_usd"], 12)
    assert world.app.store.create_agent(world.ids["ann"]["thread_id"], "engineer")["effort"] == "low"
    for shared in ({"limits": {"max_concurrent_agents": 1}}, {"limits": {"daily_budget_per_user_usd": 1}}, {"egress": {"mode": "public"}},
                   {"endpoint": {"base_url": "https://elsewhere.example"}}, {"profile": {"tone": "cold"}, "limits": {"max_agents_per_user": 3}}):
        status, out = patch(ANN, shared)
        assert status == 403 and "administrator" in out["error"], shared
    assert world.app.store.profile("ann")["tone"] == "warm" and world.app.store.limits("ann")["max_concurrent_agents"] == 12
    assert patch(ROOT, {"limits": {"max_concurrent_agents": 9, "max_agents_per_user": 3, "daily_budget_per_user_usd": 5}})[0] == 200
    assert patch(BOB, {})[1]["limits"]["max_concurrent_agents"] == 9 and world.app.store.daily_cap("ann") == (5.0, True)
    assert "max_agents_per_user" in bob["shared_limits"]


def test_a_member_is_not_told_how_the_install_reaches_the_model(world):
    member, admin = (json.loads(world.ask(u, "GET", "/api/settings")[1]) for u in (ANN, ROOT))
    assert "endpoint" in admin and "stored" in admin["llm"] and "detail" in admin["llm"]["api_key"]
    assert "endpoint" not in member and "stored" not in member["llm"] and set(member["llm"]["api_key"]) == {"present", "source", "kind"}


def test_the_only_user_sees_no_rules_between_users(tmp_path):
    app = make_app(tmp_path)
    assert not app.store.several_users() and app.store.limits(LOCAL)["max_agents_per_user"] == 0


def test_a_change_of_settings_is_news_to_whom_it_concerns(world):
    world.app.db.private_namespace("root")                  # as everybody who signs in has
    from wardroom.viewer import audiences
    subs = {u["id"]: world.app.events.subscribe(None, audiences(u)) for u in (ANN, BOB)}
    world.app.apply_global_settings({"profile": {"tone": "x"}}, "ann")
    assert subs["ann"].queue.qsize() == 1 and subs["bob"].queue.qsize() == 0
    world.app.apply_global_settings({"limits": {"max_concurrent_agents": 5}}, "root")
    assert subs["ann"].queue.qsize() == 2 and subs["bob"].queue.qsize() == 1


# ------------------------------------------------------------------ fair use
async def started(app, user_of):
    """Who is given a turn by one step, with nobody finishing."""
    gate = asyncio.Event()

    async def turn(aid):
        await gate.wait()
    app.runtime._guarded_turn = turn
    app.runtime.step()
    out = [user_of[aid] for aid in app.runtime.turns]
    tasks = list(app.runtime.turns.values())
    gate.set()
    await asyncio.gather(*tasks)
    return out


def test_free_places_go_to_whoever_has_the_fewest_agents_running(tmp_path):
    async def scenario():
        app, a, b = two(tmp_path, workers=10)
        app.apply_global_settings({"limits": {"max_concurrent_agents": 6}})
        user_of = {**{w: "ann" for w in a["workers"]}, **{w: "bob" for w in b["workers"]}}
        for w in a["workers"] + b["workers"][:2]:             # ann's have all been waiting longer
            app.store.push(w, "notice", "go")
        out = await started(app, user_of)
        assert (out.count("ann"), out.count("bob")) == (4, 2)
    asyncio.run(scenario())


def test_one_user_alone_may_use_every_place_unless_there_is_a_share(tmp_path):
    async def scenario(each):
        app, a, _ = two(tmp_path / str(each), workers=8)
        app.apply_global_settings({"limits": {"max_concurrent_agents": 6, "max_agents_per_user": each}})
        for w in [*a["workers"], a["lead"]]:
            app.store.push(w, "notice", "go")
        out = await started(app, {**{w: "crew" for w in a["workers"]}, a["lead"]: "lead"})
        return out.count("crew"), out.count("lead")
    assert asyncio.run(scenario(0)) == (6, 1)
    assert asyncio.run(scenario(2)) == (2, 1)                 # the lead can still be reached


def test_queued_missions_start_in_turn(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"max_concurrent_missions": 3}})
    threads = {u: app.store.create_thread(u, u) for u in ("ann", "bob")}
    order = [app.orch.submit(threads[u]["id"], f"{u} {n}", "b", threads[u]["lead_agent_id"])["title"] for u, n in (("ann", 0), ("ann", 1), ("ann", 2), ("bob", 0))]
    app.orch.tick()
    assert [t for t in order if app.db.val("SELECT status FROM missions WHERE title=?", t) == "running"] == ["ann 0", "ann 1", "bob 0"]


def test_a_daily_limit_stops_the_user_who_reached_it(tmp_path):
    async def scenario():
        app, a, b = two(tmp_path)
        app.apply_global_settings({"limits": {"daily_budget_usd": 5}}, "ann")
        spend(app, "ann", 6)
        spend(app, "bob", 50)
        for c in (a, b):
            app.store.push(c["worker"], "notice", "go")
        assert await started(app, {a["worker"]: "ann", b["worker"]: "bob"}) == ["bob"]
        notices = [app.db.val("SELECT COUNT(*) FROM messages WHERE thread_id=? AND content LIKE 'Daily spending limit%'", c["tid"]) for c in (a, b)]
        assert notices == [1, 0]
        # The same rule for everyone, lower than bob's own limit of 100.
        app.apply_global_settings({"limits": {"daily_budget_per_user_usd": 40}})
        assert app.orch.spending_hold(agent(app, b["worker"])) == "daily"
        app.orch.announce_daily_hold(b["tid"])
        assert "an administrator raises" in app.db.val("SELECT content FROM messages WHERE thread_id=? AND role='notice' ORDER BY seq DESC", b["tid"])
        app.apply_global_settings({"limits": {"daily_budget_usd": 0}}, "bob")            # their own choice does not lift it
        assert app.orch.spending_hold(agent(app, b["worker"])) == "daily"
        await app.delete_thread(a["tid"])                                               # nor does deleting what was spent on
        assert app.store.spent_today("ann") == 6 and not app.db.val("SELECT COUNT(*) FROM usage_log")
    asyncio.run(scenario())


def test_one_users_limit_does_not_hold_up_anothers_missions(tmp_path):
    app, a, b = two(tmp_path)
    for user in ("ann", "bob"):
        app.apply_global_settings({"limits": {"question_reminder_minutes": 1}}, user)
    for c in (a, b):
        q = app.ask_user(agent(app, c["lead"]), "Which?", ["A", "B"])
        app.db.update("messages", q["id"], created_at=LONG_AGO)
    app.apply_global_settings({"limits": {"daily_budget_usd": 1}}, "ann")
    spend(app, "ann", 2)
    app.orch.watchdog()
    reminded = [app.db.val("SELECT COUNT(*) FROM inbox WHERE agent_id=? AND kind='question_reminder'", c["lead"]) for c in (a, b)]
    assert reminded == [0, 1]
    app.db.run("UPDATE messages SET question_status=NULL")
    app.db.run("UPDATE agents SET last_active_at=?", LONG_AGO)
    app.db.run("DELETE FROM inbox")
    app.orch.watchdog()                                       # both missions have gone quiet; ann's is only waiting for tomorrow
    assert [app.db.val("SELECT COUNT(*) FROM inbox WHERE thread_id=? AND kind='nudge'", c["tid"]) for c in (a, b)] == [0, 1]


def test_usage_is_added_up_by_user_day_and_model(tmp_path):
    async def scenario():
        app, a, b = two(tmp_path)
        app.provider = Provider(lambda n: says(tokens=1000))
        for c in (a, a, b):
            app.store.push(c["worker"], "notice", "go")
            await app.runtime._guarded_turn(c["worker"])
        rows = app.db.all("SELECT * FROM usage_daily ORDER BY user_id")
        assert [(r["user_id"], r["requests"], r["input_tokens"]) for r in rows] == [("ann", 2, 2000), ("bob", 1, 1000)]
        assert round(sum(r["cost_usd"] for r in rows), 6) == round(app.db.val("SELECT SUM(cost_usd) FROM usage_log"), 6) > 0
    asyncio.run(scenario())


# ------------------------------------------------------------------ installs from before
@pytest.mark.sqlite_only
def test_the_settings_and_usage_of_an_older_install_become_the_local_users(tmp_path):
    path = tmp_path / "wardroom.db"
    db = DB(path)
    old = {"profile": {"tone": "dry"}, "defaults": {"crew_effort": "low"}, "limits": {"max_concurrent_agents": 3, "daily_budget_usd": 9, "estate_size": 7}}
    for key, value in old.items():
        db.set_setting(key, value)
    db.set_setting("egress", {"mode": "public"})
    for ts, usd in ((now(), 2.0), (now(), 1.0), (LONG_AGO, 5.0)):
        db.insert("usage_log", {"ts": ts, "thread_id": "t", "agent_id": "a", "model": "m", "input_tokens": 1, "output_tokens": 1,
                                "cache_read_tokens": 4, "cache_write_tokens": None, "cost_usd": usd})
    db.run("DROP TABLE user_settings")
    db.run("DROP TABLE usage_daily")
    db.conn.close()
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version=2")
    conn.close()
    db = DB(path)
    from wardroom.store import Store
    store = Store(db, None)
    limits = store.limits(LOCAL)
    assert upgrade.version_of(db.conn) == upgrade.VERSION
    assert (limits["max_concurrent_agents"], limits["daily_budget_usd"], limits["estate_size"]) == (3, 9, 7)
    assert store.profile(LOCAL)["tone"] == "dry" and store.defaults(LOCAL)["crew_effort"] == "low" and store.spent_today(LOCAL) == 3.0
    assert store.profile("ann")["tone"] == "" and store.limits("ann")["max_concurrent_agents"] == 3 and store.limits("ann")["estate_size"] == 12
    assert db.get_setting("egress") == {"mode": "public"} and db.get_setting("limits") == {"max_concurrent_agents": 3} and db.get_setting("profile") is None
    assert [r["requests"] for r in db.all("SELECT * FROM usage_daily ORDER BY day")] == [1, 2]
