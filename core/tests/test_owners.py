"""Two users on one install. Neither can read, change or even find out about anything of the other's, through any route
or the event stream. Every route is tried, from the list the API itself declares, so a new one is covered by being there."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import api as api_module, config, routes as routes_module, viewer  # noqa: E402
from wardroom.db import ADMINS, DB, EVERYONE, LOCAL, now  # noqa: E402
from wardroom.routes import ADMIN, MEMBER, PUBLIC, RECORDS, STEWARD, USER  # noqa: E402

from helpers_lineage import crew, http  # noqa: E402

CORE = Path(__file__).resolve().parents[1] / "wardroom"
ANN, BOB, ROOT = ({"id": "ann", "role": "member"}, {"id": "bob", "role": "member"}, {"id": "root", "role": "admin"})
MARK = {"ann": "zebrafinch", "bob": "quagmarsh"}          # words in everything a user's records say
NOWHERE = "xx_000000000000"
# What a route is sent: enough for it to do its work, had it let the caller through.
BODIES = {"/api/decisions/{decision_id}": {"in_force": False}, "/api/threads/{thread_id}": {"title": "CHANGED"}, "/api/threads/{thread_id}/messages": {"content": "CHANGED"},
          "/api/messages/{message_id}/answer": {"text": "CHANGED"}, "/api/threads/{thread_id}/todos": {"title": "CHANGED"},
          "/api/tasks/{task_id}": {"title": "CHANGED"}, "/api/agents/{agent_id}/message": {"content": "CHANGED"},
          "/api/agents/{agent_id}": {"effort": "low"}, "/api/missions/{mission_id}/budget": {"budget_usd": 5},
          "/api/memory/{memory_id}": {"title": "CHANGED"}, "/api/namespaces/{namespace_id}": {"name": "CHANGED"},
          "/api/apps/{app_id}": {"tell_visitor": True}, "/api/apps/{app_id}/people": {"who": "root"}}


def records(app, user: str) -> dict:
    """One of everything, every text of it carrying the user's word. Returns path parameter -> id."""
    word, db, store = MARK[user], app.db, app.store
    store.add_user(user, word)
    tid = store.create_thread(f"{word} thread", user)["id"]
    c = crew(app, title=word, tid=tid)
    app.post_user_message(tid, f"{word} says")
    question = store.add_message(tid, "agent", f"{word}?", c["lead"], meta={"kind": "question", "status": "open", "options": [], "mission_ids": []})
    todo = store.create_task(tid, f"{word} todo", kind="todo", description=word, status="ready", created_by="user")
    store.push(c["worker"], "notice", word)
    store.append_transcript(c["worker"], "user", [{"type": "text", "text": word}])
    store.append_transcript(c["worker"], "assistant", [{"type": "text", "text": f"{word} thinks"}])
    ids = {"thread_id": tid, "message_id": question["id"], "task_id": todo["id"], "schedule_id": f"sc_{user}", "decision_id": f"de_{user}", "agent_id": c["worker"],
           "mission_id": c["mid"], "sandbox_id": f"sb_{user}", "director": c["director"]}
    db.insert("schedules", {"id": ids["schedule_id"], "thread_id": tid, "agent_id": c["lead"], "note": word, "next_run_at": now(3600), "created_at": now()})
    db.insert("sandboxes", {"id": ids["sandbox_id"], "thread_id": tid, "name": word, "image": "i", "runtime": "docker", "network": "none",
                            "status": "running", "container": word, "created_at": now(), "last_used_at": now()})
    db.insert("bus", {"id": f"bu_{user}", "thread_id": tid, "mission_id": c["mid"], "from_agent_id": c["worker"], "from_name": word,
                      "to_addr": "director", "to_name": "director", "body": word, "created_at": now()})
    db.insert("egress_log", {"ts": now(), "thread_id": tid, "sandbox_id": ids["sandbox_id"], "host": f"{word}.example", "port": 443,
                             "action": "deny", "reason": f"host not on the allowlist {word}"})
    db.insert("requests", {"id": f"rq_{user}", "namespace_id": user, "from_thread_id": tid, "from_agent_id": c["lead"], "to_thread_id": tid, "title": word,
                           "brief": word, "done_when": word, "status": "open", "created_at": now()})
    db.insert("goals", {"id": f"go_{user}", "namespace_id": user, "thread_id": tid, "title": word, "brief": word, "done_when": word, "status": "active", "created_at": now()})
    db.insert("goal_parts", {"id": f"gp_{user}", "goal_id": f"go_{user}", "namespace_id": user, "key": word, "title": word, "brief": word, "done_when": word,
                             "status": "blocked", "created_at": now(), "updated_at": now()})
    ids.update(namespace_id=user, request_id=f"rq_{user}", goal_id=f"go_{user}", finding_id=f"wf_{user}")
    db.insert("watch_signals", {"id": f"ws_{user}", "thread_id": tid, "agent_id": c["worker"], "kind": "scan", "weight": 3, "count": 1, "first_at": now(), "last_at": now(),
                                "examples": json.dumps([{"seq": 1, "text": word, "at": now()}])})
    db.insert("watch_findings", {"id": f"wf_{user}", "thread_id": tid, "agent_id": c["worker"], "source": "signals", "kinds": "scan", "level": "medium", "status": "open", "created_at": now(), "owner_id": user,
                                 "updated_at": now(), "signals": json.dumps([{"agent_id": c["worker"], "kind": "scan", "weight": 3, "count": 1, "examples": [{"seq": 1, "text": word, "at": now()}]}])})
    db.insert("watch_decoys", {"thread_id": tid, "seed": word, "created_at": now()})
    db.insert("watch_log", {"at": now(), "what": "flagged", "finding_id": f"wf_{user}", "thread_id": tid, "agent_id": c["worker"], "reason": word})
    db.insert("decisions", {"id": f"de_{user}", "thread_id": tid, "kind": "decision", "title": word, "content": word, "status": "active",
                            "created_at": now()})
    db.insert("workspace_versions", {"id": f"wv_{user}", "thread_id": tid, "label": word, "manifest": "{}", "created_at": now()})
    db.insert("jobs", {"id": f"jo_{user}", "thread_id": tid, "agent_id": c["worker"], "sandbox_id": ids["sandbox_id"], "command": word, "pid": "1",
                       "log_path": word, "status": "done", "started_at": now(), "keep_until": now()})
    db.insert("usage_log", {"ts": now(), "thread_id": tid, "agent_id": c["worker"], "model": "m", "input_tokens": 1, "output_tokens": 1,
                            "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 1.0})
    db.insert("apps", {"id": f"app-{user}", "namespace_id": user, "thread_id": tid, "name": word, "description": word, "created_by": user, "created_at": now()})
    db.insert("app_people", {"app_id": f"app-{user}", "user_id": user, "added_at": now()})
    db.insert("app_told", {"app_id": f"app-{user}", "user_id": user, "told_at": now()})
    db.insert("visits", {"id_hash": f"{word}visit", "session_hash": f"{word}hash", "user_id": user, "app_id": f"app-{user}", "created_at": now()})
    ids.update(app_id=f"app-{user}", verb="stop")
    db.insert("own_keys", {"user_id": user, "version": f"v_{user}", "secret": f"{word} key", "goes_to": word, "saved_at": now()})
    db.insert("sessions", {"id_hash": f"{word}hash", "user_id": user, "created_at": 1.0, "last_used_at": 1.0})
    store.mark_read(tid, user)
    db.insert("legal_holds", {"user_id": user, "set_by": user, "set_at": now(), "reason": word})
    db.insert("unlock_tickets", {"hash": f"{word}ticket", "user_id": user, "expires": 1.0})
    db.insert("access_notices", {"id": f"an_{user}", "namespace_id": user, "grant_id": f"un_{user}", "kind": "ended", "at": now(), "ended_at": now(),         # as the unlock service writes it
                                 "details": json.dumps({"by": {"id": "root", "name": "Root"}, "reason": word, "scope": {"namespace": user, "thread": tid},
                                                        "opened": [["threads", tid, now()], ["messages", question["id"], now()]]}), "mail": json.dumps({"ended": {user: f"{word} sent"}})})
    db.set_user_setting(user, "profile", {"instructions": word})
    db.add_usage(user, "m", {"input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 1.0})
    for scope, kind in (("global", "memory"), ("family", "lesson"), ("thread", "lesson"), ("mission", "memory")):
        item = store.memory_create(kind=kind, scope=scope, role="engineer" if kind == "lesson" else None, title=f"{word} {scope}", content=word, namespace_id=user,
                                   thread_id=tid if scope in ("thread", "mission") else None, mission_id=c["mid"] if scope == "mission" else None)
    ids["memory_id"] = item["id"]
    folder = app.cfg.workspace(tid)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "f.txt").write_text(word)
    return ids


async def app_host(method, path, **_):
    """Stoa, as far as these tests need it. (What there is to say about apps of several people is in test_hosting.py.)"""
    if path == "/api/apps":
        return []
    return {"name": path.split("/")[-1], "status": "running", "text": ""}


class World:
    def __init__(self, tmp_path, monkeypatch):
        cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off")
        self.api = api_module.create_app(cfg)
        self.app = self.api.state.core
        self.declared = self.api.state.routes.declared
        self.user = ANN
        self.loop = asyncio.new_event_loop()          # one for the whole test: the client to Stoa keeps to the loop it was made in
        monkeypatch.setattr(self.app.stoa, "_call", app_host)
        monkeypatch.setattr(api_module, "identify", lambda request, access: self.user)
        self.ids = {u: records(self.app, u) for u in MARK}

    def ask(self, user, method, path, body=None, query=""):
        """(status, the answer as text)"""
        self.user = user

        async def go():
            return await http(self.api, method, path, body, query)
        status, answer = self.loop.run_until_complete(go())
        return status, json.dumps(answer)

    def reading(self, user: dict) -> viewer.ReadDB:
        return viewer.reading(self.app.db, self.app.cfg.db_path, user)

    def rows(self, user: str) -> dict:
        """Everything of one user's in the database, asked of the database itself and not through the views."""
        tid, out = self.ids[user]["thread_id"], {}
        for table in self.app.db.tables():
            columns = self.app.db._columns(table)
            where = ("namespace_id=?1" if "namespace_id" in columns else "id=?1" if table == "namespaces" else "owner_id=?1" if "owner_id" in columns else "thread_id=?2" if "thread_id" in columns else
                     "agent_id IN (SELECT id FROM agents WHERE thread_id=?2)" if table == "transcript" else
                     "memory_id IN (SELECT id FROM memory WHERE namespace_id=?1)" if table == "memory_events" else
                     "app_id IN (SELECT id FROM apps WHERE namespace_id=?1)" if table == "app_people" else "user_id=?1" if "user_id" in columns else "id=?1" if table == "users" else None)
            if where:
                out[table] = self.app.db.all(f"SELECT * FROM {table} WHERE {where} AND ?1 != ?2", user, tid)
        return out

    def secrets(self, user: str) -> set[str]:
        """What must not reach anybody else: the user's word, and the id of every record of theirs."""
        found = {r["id"] for rows in self.rows(user).values() for r in rows if isinstance(r.get("id"), str)}
        return {MARK[user]} | (found - {user})


@pytest.fixture
def world(tmp_path, monkeypatch):
    made = World(tmp_path, monkeypatch)
    yield made
    made.loop.run_until_complete(made.app.stoa.close())
    made.loop.close()


def fill(path: str, ids: dict) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: ids.get(m[1], NOWHERE), path)


def queries(path: str) -> str:
    return "path=f.txt" if path.endswith(("/content", "/raw")) else ""


def in_order(declared):
    """Deleting last, and the thread after everything in it."""
    return sorted(declared, key=lambda r: (r[0] == "DELETE", r[1] == "/api/threads/{thread_id}", r[1] == "/api/apps/{app_id}", r[1], r[0]))


# ------------------------------------------------------------------ the routes
def test_the_test_has_something_of_everything(world):
    """A table that is empty here would make the tests below say nothing about it."""
    for user in MARK:
        rows = world.rows(user)
        assert set(rows) == set(viewer.RULES) - {"settings", "people_log"}         # the record is about people, and nobody's
        assert not [t for t, r in rows.items() if not r]


def test_every_record_of_somebody_elses_is_like_one_that_does_not_exist(world):
    tried, before, secrets = 0, world.rows("bob"), world.secrets("bob")
    files = {p: p.read_bytes() for p in (world.app.cfg.threads_dir / world.ids["bob"]["thread_id"]).rglob("*") if p.is_file()}
    for method, path in in_order(world.declared):
        if world.declared[(method, path)] not in (MEMBER, STEWARD):
            continue
        body = BODIES.get(path) if method in ("POST", "PATCH", "PUT") else None
        body = body or ({} if method == "POST" else None)
        theirs, nobodys = fill(path, world.ids["bob"]), fill(path, {})
        status, answer = world.ask(ANN, method, theirs, body, queries(path))
        assert status == 404, (method, path, answer)
        param = re.search(r"\{(\w+)", path)[1]
        assert (status, answer.replace(world.ids["bob"][param], NOWHERE)) == world.ask(ANN, method, nobodys, body, queries(path)), (method, path)
        assert not [s for s in secrets - {world.ids["bob"][param]} if s in answer]
        tried += 1
    assert tried > 35
    assert world.rows("bob") == before
    assert {p: p.read_bytes() for p in files} == files


def test_ones_own_records_are_reached_by_the_same_requests(world):
    """Without this, a guard that refuses everybody would pass the test above."""
    secrets = world.secrets("bob")
    for method, path in in_order(world.declared):
        if world.declared[(method, path)] not in (MEMBER, STEWARD) or path == "/api/threads/{thread_id}/files/raw":        # raw is not JSON
            continue
        body = BODIES.get(path) if method in ("POST", "PATCH", "PUT") else None
        status, answer = world.ask(ANN, method, fill(path, world.ids["ann"]), body or ({} if method == "POST" else None), queries(path))
        assert status != 404 and (status < 300 or status in (400, 409)), (method, path, status, answer)
        if method == "GET":
            assert status == 200
        assert not [s for s in secrets if s in answer], (method, path)
    assert not world.app.db.val("SELECT COUNT(*) FROM threads WHERE owner_id='ann'")          # the last request deleted it


def test_lists_hold_ones_own_and_no_filter_reaches_further(world):
    secrets, bob = world.secrets("bob"), world.ids["bob"]
    self_shown = set()
    posts = json.loads(world.ask(BOB, "GET", "/api/feed", query="limit=200")[1])["posts"]
    assert posts
    asked = ["", *(f"{k}={bob[k]}" for k in ("thread_id", "mission_id", "agent_id")), "q=" + MARK["bob"], "living=0", "archived=1", "status=all",
             "ids=" + ",".join(p["id"] for p in posts), "scope=global", "scope=family&role=engineer", f"thread_id={bob['thread_id']}&scope=thread"]
    for method, path in in_order(world.declared):
        if world.declared[(method, path)] != USER or method != "GET" or path in ("/api/events", "/api/users"):          # colleagues' names are for everybody
            continue
        for query in asked:
            for post in posts if "{post_id}" in path else posts[:1]:
                status, answer = world.ask(ANN, "GET", fill(path, {"role": "engineer", "post_id": post["id"]}), query=query)
                assert status in (200, 400, 404), (path, query, status)
                shown = answer.replace(MARK["bob"], "") if status != 200 and query == "" else answer
                named = {post["id"], *re.findall(r"=([^&]+)", query)} | {i for i in query.partition("ids=")[2].split(",") if i}
                assert not [s for s in secrets if s in shown and not any(s in n for n in named)], (path, query)
                if status == 200:
                    assert MARK["bob"] not in answer, (path, query)
                    if MARK["ann"] in answer:
                        self_shown.add(path)
    assert {"/api/threads", "/api/agents", "/api/activity", "/api/feed", "/api/attention", "/api/egress/log", "/api/egress/blocked", "/api/memory"} <= self_shown


def test_the_directory_says_who_there_is_and_nothing_else(world):
    assert {tuple(sorted(u)) for u in json.loads(world.ask(ANN, "GET", "/api/users")[1])} == {("email", "id", "name")}


def test_counts_are_of_ones_own(world):
    one = {p: world.ask(ANN, "GET", p)[1] for p in ("/api/memory/outline", "/api/lineage", "/api/lineage/engineer")}
    usage = json.loads(world.ask(ANN, "GET", "/api/activity")[1])["usage_today"]
    world.app.store.memory_create(kind="lesson", scope="family", role="engineer", title="t", namespace_id="bob")
    crew(world.app, title="more", tid=world.ids["bob"]["thread_id"], workers=3)
    assert {p: world.ask(ANN, "GET", p)[1] for p in one} == one
    assert json.loads(world.ask(ANN, "GET", "/api/activity")[1])["usage_today"] == usage and usage["cost_usd"] == 1.0


def test_an_id_in_a_body_is_checked_like_one_in_the_path(world):
    ann, bob, before = world.ids["ann"], world.ids["bob"], world.rows("bob")
    post = json.loads(world.ask(BOB, "GET", "/api/feed")[1])["posts"][0]["id"]
    note = {"kind": "memory", "scope": "thread", "title": "t", "content": "c"}
    tries = [("POST", "/api/memory", {**note, "thread_id": "ID"}, bob["thread_id"]),
             ("POST", "/api/memory", {**note, "scope": "mission", "thread_id": ann["thread_id"], "mission_id": "ID"}, bob["mission_id"]),
             ("PATCH", f"/api/memory/{ann['memory_id']}", {"scope": "thread", "thread_id": "ID"}, bob["thread_id"]),
             ("PATCH", f"/api/memory/{ann['memory_id']}", {"scope": "mission", "mission_id": "ID"}, bob["mission_id"]),
             ("POST", f"/api/threads/{ann['thread_id']}/messages", {"content": "x", "reply_to": "ID"}, post),
             ("POST", f"/api/agents/{ann['agent_id']}/message", {"content": "x", "reply_to": "ID"}, post)]
    for method, path, body, theirs in tries:
        answers = [world.ask(ANN, method, path, {k: i if v == "ID" else v for k, v in body.items()}) for i in (theirs, NOWHERE)]
        assert answers[0][0] in (400, 404), (path, answers)
        assert answers[0][1].replace(theirs, NOWHERE) == answers[1][1], path
    assert world.rows("bob") == before


def test_what_a_user_makes_is_theirs(world):
    status, thread = world.ask(ANN, "POST", "/api/threads", {"title": "new", "message": "hello"})
    tid = json.loads(thread)["id"]
    item = json.loads(world.ask(ANN, "POST", "/api/memory", {"kind": "memory", "scope": "global", "title": "t", "content": "c"})[1])
    owners = [world.app.db.val(f"SELECT namespace_id FROM {t} WHERE id=?", i) for t, i in (("threads", tid), ("memory", item["id"]))]
    assert status == 200 and owners == ["ann", "ann"]
    assert world.ask(BOB, "GET", f"/api/threads/{tid}")[0] == 404 and item["id"] not in world.ask(BOB, "GET", "/api/memory")[1]


def test_what_an_agent_writes_belongs_to_whoever_it_works_for(world):
    for scope, kind in (("global", "memory"), ("family", "lesson")):
        item = world.app.store.memory_create(kind=kind, scope=scope, role="engineer" if kind == "lesson" else None, title="t", actor=world.ids["bob"]["agent_id"], source="agent")
        assert world.app.db.val("SELECT namespace_id FROM memory WHERE id=?", item["id"]) == "bob"
        assert item["id"] not in world.ask(ANN, "GET", "/api/memory")[1]


def test_the_install_is_for_administrators(world):
    admin = [r for r, access in world.declared.items() if access == ADMIN]
    assert len(admin) >= 10
    for method, path in admin:
        assert world.ask(ANN, method, fill(path, {}), {} if method != "GET" else None)[0] == 403, (method, path)
    assert world.ask(ROOT, "GET", "/api/apps")[0] == 200 and world.ask(ROOT, "POST", "/api/login-code")[0] == 200


def test_an_administrator_sees_no_more_of_others_than_anybody_does(world):
    for user in MARK:
        secrets = world.secrets(user)
        for path in ("/api/threads", "/api/agents", "/api/feed", "/api/memory", "/api/attention", "/api/egress/log", "/api/activity"):
            assert not [s for s in secrets if s in world.ask(ROOT, "GET", path)[1]]
        assert world.ask(ROOT, "GET", f"/api/threads/{world.ids[user]['thread_id']}")[0] == 404


def test_without_a_user_only_the_public_routes_answer(world):
    for (method, path), access in world.declared.items():
        assert (world.ask(None, method, fill(path, world.ids["ann"]), {} if method == "POST" else None)[0] == 401) == (access != PUBLIC), path
    assert {r for r, access in world.declared.items() if access == PUBLIC} == {("GET", "/api/health"), ("POST", "/api/login")}


# ------------------------------------------------------------------ live events
def listen(world, user, query, during):
    """The event stream as this user gets it while `during` runs."""
    world.user = user
    sent = []

    async def go():
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "path": "/api/events", "raw_path": b"/api/events",
                 "query_string": query.encode(), "root_path": "", "scheme": "http", "headers": [(b"host", b"localhost:7700")],
                 "server": ("localhost", 7700), "client": ("127.0.0.1", 1)}

        async def receive():
            await asyncio.sleep(3600)

        async def send(m):
            sent.append(m.get("body", b""))
        stream = asyncio.create_task(world.api(scope, receive, send))
        while not any(b"connected" in s for s in sent):
            await asyncio.sleep(0.01)
        during()
        await asyncio.sleep(0.2)
        stream.cancel()
        with suppress(asyncio.CancelledError):
            await stream
    world.loop.run_until_complete(go())
    return b"".join(sent).decode()


def test_the_event_stream_carries_ones_own_live_and_missed(world):
    app, ids = world.app, world.ids

    def happenings():
        for user, word in MARK.items():
            app.store.add_message(ids[user]["thread_id"], "user", f"{word} live")
            app.events.emit("agent.delta", {"text": f"{word} delta"}, ids[user]["thread_id"], ids[user]["agent_id"])
            app.store.memory_create(kind="memory", scope="global", title=f"{word} item", namespace_id=user)
        app.events.emit("settings.changed", {"for": "all"}, to=EVERYONE)
        app.events.emit("app.changed", {"for": "admins"}, to=ADMINS)
    start = app.db.val("SELECT MAX(id) FROM events")
    for query in ("", f"thread_id={ids['ann']['thread_id']}", f"thread_id={ids['bob']['thread_id']}"):
        live, secrets = listen(world, ANN, query, happenings), world.secrets("bob")
        assert not [s for s in secrets if s in live]
        assert '"all"' in live and '"admins"' not in live
        assert ("zebrafinch delta" in live) == ("zebrafinch live" in live) == (ids["bob"]["thread_id"] not in query)
        missed = listen(world, ANN, f"after={start}&{query}", lambda: None)
        assert not [s for s in secrets if s in missed] and '"all"' in missed and '"admins"' not in missed
        assert ("zebrafinch live" in missed) == (ids["bob"]["thread_id"] not in query)
    assert '"admins"' in listen(world, ROOT, "", happenings)


def test_deleting_a_thread_is_news_to_its_owner_alone(world):
    seen = {}
    for user, who in (("bob", BOB), ("ann", ANN)):
        sub = world.app.events.subscribe(None, viewer.audiences(who))
        seen[user] = sub
    world.loop.run_until_complete(world.app.delete_thread(world.ids["bob"]["thread_id"]))

    def types(sub):
        return [sub.queue.get_nowait()["type"] for _ in range(sub.queue.qsize())]
    assert "thread.deleted" in types(seen["bob"]) and not types(seen["ann"])


def test_an_event_has_to_say_who_it_is_for(world):
    with pytest.raises(ValueError, match="who it is for"):
        world.app.events.emit("something", {})


# ------------------------------------------------------------------ what keeps it that way
def test_every_table_has_a_rule_and_one_without_reads_as_empty(world):
    assert set(world.app.db.tables()) == set(viewer.RULES), "say in viewer.py whose rows these are"
    world.app.db.conn.execute("CREATE TABLE later (id TEXT)")
    world.app.db.conn.execute("INSERT INTO later VALUES ('x')")
    if world.app.db.server:            # which gives nothing of a table it has not been told about, and learns of it when Wardroom starts
        with pytest.raises(sqlite3.Error, match="permission denied"):
            world.reading(ANN).all("SELECT * FROM later")
        DB(world.app.cfg.db_path)
    assert world.reading(ANN).all("SELECT * FROM later") == []


def test_each_table_as_a_user_sees_it_holds_exactly_their_rows(world):
    """The views on their own, without the guard in front of them."""
    for user in (ANN, BOB):
        db, rows = world.reading(user), world.rows(user["id"])
        for table in rows:
            hidden = table in ("own_keys", "legal_holds", "unlock_tickets", "watch_decoys")              # which not even the one they are about sees this way
            assert rows[table] and sorted(map(str, db.all(f"SELECT * FROM {table}"))) == sorted(map(str, [] if hidden else rows[table])), table


def test_a_row_without_an_owner_is_nobodys(world):
    world.app.db.run("UPDATE threads SET namespace_id=NULL WHERE namespace_id='bob'")
    for user in (ANN, BOB, ROOT, viewer.LOCAL_USER):
        assert world.ask(user, "GET", f"/api/threads/{world.ids['bob']['thread_id']}")[0] == 404


def test_a_users_connection_cannot_write(world):
    db = world.reading(ANN)
    for sql in ("UPDATE main.threads SET title='x'", "DELETE FROM main.memory", "INSERT INTO main.settings VALUES ('a','1')", "DELETE FROM threads"):
        with pytest.raises(sqlite3.Error):
            db.all(sql)
    with pytest.raises(ValueError):
        world.reading({"id": "x' OR '1'='1", "role": "admin"})


def test_a_route_that_does_not_say_who_may_call_it_stops_the_service(world):
    from fastapi import APIRouter
    router = APIRouter(prefix="/api")
    routes = routes_module.Routes(router, None)
    for path, access in (("/x", "anyone"), ("/x/{thread_id}", USER), ("/x", MEMBER), ("/x/{widget_id}", MEMBER)):
        with pytest.raises(RuntimeError):
            routes.get(path, access)
    router.get("/open")(lambda: None)
    with pytest.raises(RuntimeError, match="who may call it"):
        routes.check()


def test_the_api_reads_through_the_caller_alone():
    """`core.db` and `core.store` see everybody. The API may write with them; the settings are the install's."""
    writes = re.compile(r"core\.db\.(update|run)\(|core\.store\.(create_\w+|mark_read|touch_thread|set_task|memory_create|memory_update|memory_delete)\(")
    for n, line in enumerate((CORE / "api.py").read_text(encoding="utf-8").splitlines(), 1):
        for use in re.finditer(r"core\.(db|store|lineage|feed)\.\w+\(", line):
            assert writes.match(use[0]) or use[0] in ("core.store.profile(", "core.store.defaults(", "core.store.limits(", "core.store.several_users(", "core.store.directory(", "core.store.identity(", "core.lineage.retire_by_user("), \
                f"api.py:{n}: {line.strip()}"


def test_the_sole_user_of_an_install_without_sign_in_has_everything(tmp_path):
    cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off")
    api = api_module.create_app(cfg)
    c = crew(api.state.core)
    assert api.state.core.store.thread_row(c["tid"])["owner_id"] == LOCAL

    async def go():
        return [(await http(api, "GET", p))[0] for p in (f"/api/threads/{c['tid']}", f"/api/agents/{c['worker']}", "/api/apps", "/api/settings")]
    assert asyncio.run(go()) == [200] * 4
    assert set(RECORDS) == {"thread_id", "message_id", "task_id", "schedule_id", "decision_id", "agent_id", "mission_id", "sandbox_id", "memory_id", "namespace_id", "request_id", "goal_id", "app_id", "finding_id"}
