"""An install that an organization shares, through the whole service: real requests, a real provider on loopback, and the
cookies a browser would keep. The parts it is made of have tests of their own (test_signin.py, test_sessions.py)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import api as api_module, config, shared, tools  # noqa: E402
from wardroom.db import LOCAL, now  # noqa: E402
from wardroom.oidc import ConfigError  # noqa: E402
from wardroom.sessions import IDLE_SECONDS  # noqa: E402
from wardroom.signin import SESSION_COOKIE  # noqa: E402

from helpers_lineage import crew  # noqa: E402
from helpers_oidc import provider, sync  # noqa: E402

PUBLIC = "https://wardroom.example"
ROOT = {"sub": "root-1", "email": "root@example.com", "name": "Root", "groups": ["wardroom-admins"]}
BOB = {"sub": "bob-1", "email": "bob@example.com", "name": "Bob", "groups": ["others"]}


class Browser:
    """Keeps cookies, and says where a change comes from, as browsers do."""

    def __init__(self, api, cookies=None):
        self.api, self.cookies = api, dict(cookies or {})

    def scope(self, method, target, headers):
        path, _, query = target.partition("?")
        sent = {"host": "wardroom.example", "content-type": "application/json", "cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}
        if method not in ("GET", "HEAD"):
            sent["origin"] = PUBLIC
        sent.update(headers or {})
        return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path, "raw_path": path.encode(),
                "query_string": query.encode(), "root_path": "", "scheme": "http", "server": ("10.0.0.1", 7700), "client": ("10.0.0.2", 1),
                "headers": [(k.encode(), v.encode()) for k, v in sent.items() if v is not None]}

    async def ask(self, method, target, body=None, headers=None, raw=None):
        """(status, headers, text)"""
        inbound, sent = [{"type": "http.request", "body": json.dumps(body or {}).encode() if raw is None else raw.encode(), "more_body": False}], []

        async def receive():
            if inbound:
                return inbound.pop(0)
            await asyncio.sleep(3600)

        async def send(message):
            sent.append(message)
        await self.api(self.scope(method, target, headers), receive, send)
        head = next(m for m in sent if m["type"] == "http.response.start")
        for name, value in head["headers"]:
            if name == b"set-cookie":
                for c in SimpleCookie(value.decode()).values():
                    if c["max-age"] == "0":
                        self.cookies.pop(c.key, None)
                    else:
                        self.cookies[c.key] = c.coded_value            # quotes included, as browsers keep them
        return head["status"], {k.decode(): v.decode() for k, v in head["headers"]}, b"".join(m.get("body", b"") for m in sent).decode()

    async def get(self, path, **headers):
        status, _, text = await self.ask("GET", path, headers={k.replace("_", "-"): v for k, v in headers.items()})
        return status, json.loads(text)

    async def change(self, method, path, body=None, headers=None):
        status, _, text = await self.ask(method, path, body, headers)
        return status, json.loads(text) if text else None

    @asynccontextmanager
    async def stream(self):
        """The live stream: a list that fills, and the task, which is done once the service ends the stream."""
        said, begun = [], [{"type": "http.request", "body": b"", "more_body": False}]

        async def receive():
            if begun:
                return begun.pop(0)
            await asyncio.sleep(3600)

        async def send(message):
            said.append(message.get("body", b"").decode())
        task = asyncio.create_task(self.api(self.scope("GET", "/api/events", {"x-wardroom-active": "1"}), receive, send))
        while not any("connected" in s for s in said):
            await asyncio.sleep(0.01)
        try:
            yield said, task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class Install:
    def __init__(self, api, fake):
        self.api, self.fake = api, fake
        self.core, self.access = api.state.core, api.state.access

    async def sign_in(self, person=None, to="/", browser=None):
        """The whole way: out to the provider and back. Returns the browser, now with a session."""
        self.fake.person = person or BOB
        browser = browser or Browser(self.api)
        status, head, _ = await browser.ask("GET", "/auth/sign-in?" + urlencode({"to": to}))
        assert status == 303
        status, head, text = await browser.ask("GET", "/auth/callback?" + self.fake.authorize(head["location"]))
        assert status == 303, text
        browser.landed = head["location"]
        return browser


@asynccontextmanager
async def install(tmp_path, **changes):
    async with provider(tmp_path, time.time) as (fake, settings):
        cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off",
                      public_url=PUBLIC, oidc=replace(settings, **changes))
        api = api_module.create_app(cfg)
        try:
            yield Install(api, fake)
        finally:
            await api.state.core.stoa.close()


async def me(browser):
    return (await browser.get("/api/settings"))[1]["user"]


# ---- signing in and out
@sync
async def test_signing_in_makes_a_user_with_a_space_of_their_own(tmp_path):
    async with install(tmp_path) as it:
        stranger = Browser(it.api)
        assert (await stranger.get("/api/threads"))[0] == 401
        bob = await it.sign_in(BOB, to="/#/feed")
        assert bob.landed == "/#/feed" and list(bob.cookies) == [SESSION_COOKIE]
        user = await me(bob)
        assert (user["name"], user["email"], user["role"]) == ("Bob", "bob@example.com", "member")
        status, thread = await bob.change("POST", "/api/threads", {"title": "mine"})
        assert status == 200
        row = it.core.store.thread_row(thread["id"])
        assert row["owner_id"] == row["namespace_id"] == user["id"]
        root = await it.sign_in(ROOT)
        assert (await me(root))["role"] == "admin"
        assert (await root.get(f"/api/threads/{thread['id']}"))[0] == 404          # an administrator is no exception


@sync
async def test_signing_out_ends_the_session_and_not_only_the_cookie(tmp_path):
    async with install(tmp_path) as it:
        bob = await it.sign_in()
        kept = Browser(it.api, bob.cookies)
        status, answer = await bob.change("POST", "/auth/sign-out")
        assert status == 200 and answer["location"].startswith(it.fake.issuer + "/logout") and not bob.cookies
        assert (await kept.get("/api/threads"))[0] == 401
        assert (await bob.ask("GET", "/auth/signed-out"))[0] == 200


@sync
async def test_a_refused_sign_in_says_so_and_leaves_no_session(tmp_path):
    async with install(tmp_path) as it:
        browser = Browser(it.api)
        status, _, text = await browser.ask("GET", "/auth/callback?code=x&state=%3Cscript%3E")
        assert status >= 400 and "You were not signed in" in text and "<script" not in text and not browser.cookies


# ---- what a session is asked for
@sync
async def test_the_launchers_ways_in_do_nothing(tmp_path):
    async with install(tmp_path) as it:
        assert not (tmp_path / "home" / "secrets" / "api_token").exists()
        # As it would be on an install that was a local one first.
        from wardroom.access import Access
        old = Access(tmp_path / "home" / "secrets" / "api_token")
        code, granted, browser = old.new_code(), old.redeem(old.new_code()), Browser(it.api)
        assert (await browser.get("/api/threads", authorization=f"Bearer {granted['token']}"))[0] == 401
        assert (await browser.ask("GET", f"/api/events?ticket={granted.get('ticket', '')}"))[0] == 401
        assert (await browser.change("POST", "/api/login", {"code": code}))[0] == 401
        root = await it.sign_in(ROOT)
        assert (await root.change("POST", "/api/login", {"code": code}))[0] == 404
        assert (await root.change("POST", "/api/login-code"))[0] == 404


@sync
async def test_only_the_public_address_and_its_own_pages_are_answered(tmp_path):
    async with install(tmp_path) as it:
        bob = await it.sign_in()
        for host in ("evil.example", "localhost:7700", "wardroom.example:444", "wardroom.example.evil.example", ""):
            assert (await bob.ask("GET", "/api/threads", headers={"host": host}))[0] == 403, host
            assert (await bob.ask("GET", "/auth/sign-in", headers={"host": host}))[0] == 403, host
        for origin in (None, "null", "https://evil.example", "http://wardroom.example", PUBLIC + ".evil.example", "http://localhost:7700"):
            for path in ("/api/threads", "/auth/sign-out"):
                assert (await bob.ask("POST", path, {"title": "x"}, {"origin": origin}))[0] == 403, (origin, path)
        assert (await bob.get("/api/threads"))[0] == 200 and not (await bob.get("/api/threads"))[1]
        status, health = await Browser(it.api).get("/api/health", host="10.0.0.1:7700")       # as the cluster asks
        assert status == 200 and health["ok"] and health["sign_in"] == "/auth/sign-in"


@sync
async def test_a_page_left_open_does_not_keep_a_session(tmp_path):
    async with install(tmp_path) as it:
        bob = await it.sign_in()
        store = it.access.sign_in.store
        began, real = time.time(), store.clock
        used = lambda: it.core.db.val("SELECT last_used_at FROM sessions")  # noqa: E731
        store.clock = lambda: began + 3600
        before = used()
        await bob.get("/api/threads")
        async with bob.stream():
            pass
        assert used() == before
        await bob.get("/api/threads", x_wardroom_active="1")
        assert used() == began + 3600
        store.clock = lambda: began + 7200
        await bob.change("POST", "/api/threads", {"title": "t"})
        assert used() == began + 7200
        store.clock = lambda: began + 7200 + IDLE_SECONDS
        assert (await bob.get("/api/threads", x_wardroom_active="1"))[0] == 401
        store.clock = real


# ---- the live stream
@sync
async def test_a_live_stream_ends_with_what_it_was_opened_on(tmp_path):
    was, api_module.STREAM_CHECK = api_module.STREAM_CHECK, 0.05
    try:
        async with install(tmp_path) as it:
            for end in ("sign out", "another role", "disabled"):
                bob = await it.sign_in()
                user = (await me(bob))["id"]
                async with bob.stream() as (said, task):
                    await asyncio.sleep(0.2)
                    assert not task.done()
                    if end == "sign out":
                        await bob.change("POST", "/auth/sign-out")
                    elif end == "another role":
                        it.core.db.update("users", user, role="admin")
                    else:
                        api_module.STREAM_CHECK = 60           # it does not wait for the next look
                        it.core.set_user_status(user, "disabled")
                    await asyncio.wait_for(task, 2)
    finally:
        api_module.STREAM_CHECK = was


# ---- administrators and people
@sync
async def test_people_are_for_administrators(tmp_path):
    async with install(tmp_path) as it:
        bob, root = await it.sign_in(BOB), await it.sign_in(ROOT)
        assert (await bob.get("/api/people"))[0] == 403
        assert (await bob.change("PATCH", f"/api/people/{(await me(root))['id']}", {"status": "disabled"}))[0] == 403
        status, people = await root.get("/api/people")
        assert status == 200 and [p["name"] for p in people] == ["Bob", "Root"]
        assert not {"subject", "issuer"} & set(people[0])


@sync
async def test_disabling_somebody(tmp_path):
    async with install(tmp_path) as it:
        bob, root = await it.sign_in(BOB), await it.sign_in(ROOT)
        ids = {b: (await me(b))["id"] for b in (bob, root)}
        tid = (await bob.change("POST", "/api/threads", {"title": "t"}))[1]["id"]
        agent = it.core.db.one("SELECT * FROM agents WHERE id=?", crew(it.core, tid=tid)["worker"])
        assert it.core.orch.spending_hold(agent) is None
        assert (await root.change("PATCH", f"/api/people/{ids[root]}", {"status": "disabled"}))[0] == 400
        assert (await root.change("PATCH", f"/api/people/{LOCAL}", {"status": "active"}))[0] == 404
        assert (await root.change("PATCH", f"/api/people/{ids[bob]}", {"status": "gone"}))[0] == 400
        it.core.db.update("agents", agent["id"], status="running")
        interrupted, it.core.runtime.interrupt = [], lambda agent_id: interrupted.append(agent_id)
        status, said = await root.change("PATCH", f"/api/people/{ids[bob]}", {"status": "disabled"})
        assert interrupted == [agent["id"]]
        assert status == 200 and said["status"] == "disabled"
        assert (await bob.get("/api/threads"))[0] == 401
        assert it.core.orch.spending_hold(agent) == "ownerless"
        browser = Browser(it.api)
        it.fake.person = BOB
        _, head, _ = await browser.ask("GET", "/auth/sign-in")
        assert (await browser.ask("GET", "/auth/callback?" + it.fake.authorize(head["location"])))[0] == 403
        assert not browser.cookies
        await root.change("PATCH", f"/api/people/{ids[bob]}", {"status": "active"})
        assert (await bob.get("/api/threads"))[0] == 401                         # the old session does not come back
        assert it.core.orch.spending_hold(agent) is None
        assert [t["id"] for t in (await (await it.sign_in(BOB)).get("/api/threads"))[1]] == [tid]


@sync
async def test_agents_pause_when_their_user_has_been_away_for_a_month(tmp_path):
    async with install(tmp_path) as it:
        bob = await it.sign_in()
        tid = (await bob.change("POST", "/api/threads", {"title": "t"}))[1]["id"]
        agent = it.core.db.one("SELECT * FROM agents WHERE id=?", crew(it.core, tid=tid)["worker"])
        user = (await me(bob))["id"]
        it.core.db.update("users", user, last_seen_at=now(-29 * 86_400))
        assert it.core.orch.spending_hold(agent) is None
        it.core.db.update("users", user, last_seen_at=now(-31 * 86_400))
        assert it.core.orch.spending_hold(agent) == "away"
        await it.sign_in()
        assert it.core.orch.spending_hold(agent) is None


# ---- what is different about a shared install
@sync
async def test_hosting_is_off_and_there_are_fair_shares(tmp_path):
    async with install(tmp_path) as it:
        bob = await it.sign_in()
        limits = (await bob.get("/api/settings"))[1]["limits"]
        assert (limits["max_agents_per_user"], limits["daily_budget_per_user_usd"]) == (6, 500)
        tid = (await bob.change("POST", "/api/threads", {"title": "t"}))[1]["id"]
        c = crew(it.core, tid=tid)
        for name, args in (("deploy_app", {"name": "abc", "source_dir": ".", "kind": "static"}), ("app_status", {"name": "abc"}), ("list_apps", {}),
                           ("sandbox_expose", {"port": 80})):
            who = next(a for a in (c["worker"], c["director"], c["lead"]) if tools.REGISTRY[name].who in ("both", "lead" if a == c["lead"] else "crew"))
            text, is_error = await tools.execute(it.core, it.core.store.agent_row(who), name, args)
            assert is_error and "no address for them yet" in text and "could not be hosted" in text, (name, text)


@sync
async def test_the_local_user_is_set_aside_and_comes_back(tmp_path):
    cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off")
    core = api_module.create_app(cfg).state.core
    c = crew(core)
    agent = core.db.one("SELECT * FROM agents WHERE id=?", c["worker"])
    assert core.orch.spending_hold(agent) is None
    await core.stoa.close()
    core.db.conn.close()
    async with install(tmp_path) as it:
        assert it.core.orch.spending_hold(agent) == "ownerless"
        root = await it.sign_in(ROOT)
        assert [p["name"] for p in (await root.get("/api/people"))[1]] == ["Root"]
        assert (await root.get(f"/api/threads/{c['tid']}"))[0] == 404
        assert LOCAL not in [u["id"] for u in (await root.get("/api/users"))[1]]
        it.core.db.conn.close()
    core = api_module.create_app(replace(cfg, leave_shared=True)).state.core
    assert core.orch.spending_hold(agent) is None
    await core.stoa.close()


@sync
async def test_pages_run_only_the_apps_own_code(tmp_path):
    async with install(tmp_path) as it:
        for path in ("/", "/api/health", "/auth/signed-out", "/js/app.js"):
            _, head, _ = await Browser(it.api).ask("GET", path)
            policy = head["content-security-policy"]
            assert "script-src 'self';" in policy and "frame-ancestors 'none'" in policy and head["x-content-type-options"] == "nosniff", path
    page = (Path(__file__).resolve().parents[2] / "web" / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)", page) and not re.search(r"\son\w+=", page)


# ---- the settings
def env(**changes):
    given = {"WARDROOM_PUBLIC_URL": PUBLIC, "WARDROOM_OIDC_ISSUER": "https://id.example.com", "WARDROOM_OIDC_CLIENT_ID": "w", **changes}
    return {k: v for k, v in given.items() if v is not None}


def test_the_settings():
    assert shared.from_environment({}) is None and shared.from_environment({"WARDROOM_PUBLIC_URL": PUBLIC}) is None
    public, oidc = shared.from_environment(env(WARDROOM_PUBLIC_URL=PUBLIC + "/", WARDROOM_OIDC_ADMIN_GROUP="admins"))
    assert public == PUBLIC and oidc.redirect_uri == PUBLIC + "/auth/callback" and oidc.admin_group == "admins" and oidc.client_secret_file is None
    for bad in (None, "", "wardroom.example", "http://wardroom.example", PUBLIC + "/app", PUBLIC + "?x=1", "https://u@wardroom.example"):
        with pytest.raises(ConfigError, match="WARDROOM_PUBLIC_URL"):
            shared.from_environment(env(WARDROOM_PUBLIC_URL=bad))
    for wrong in ({"WARDROOM_OIDC_ISSUER": "http://id.example.com"}, {"WARDROOM_OIDC_CLIENT_ID": None}):
        with pytest.raises(ConfigError):
            shared.from_environment(env(**wrong))
    assert urlsplit(shared.from_environment(env(WARDROOM_PUBLIC_URL="http://localhost:7700"))[0]).port == 7700


def test_the_service_says_what_is_wrong_with_them_and_stops(tmp_path):
    done = subprocess.run([sys.executable, "-m", "wardroom"], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "WARDROOM_HOME": str(tmp_path), "WARDROOM_OIDC_ISSUER": "https://id.example.com", "WARDROOM_PUBLIC_URL": ""})
    assert done.returncode == 5 and "WARDROOM_PUBLIC_URL" in done.stderr and "Traceback" not in done.stderr


# ---- what an independent review of the above found, in code from before there were several people
@sync
async def test_a_session_from_the_future_is_not_good(tmp_path):
    async with install(tmp_path) as it:
        store, began = it.access.sign_in.store, time.time()
        store.clock = lambda: began + 30 * 86_400
        bob = Browser(it.api)
        _, bob.cookies[SESSION_COOKIE] = store.sign_in(it.fake.issuer, "bob-1", name="Bob")
        assert (await bob.get("/api/threads"))[0] == 200
        store.clock = lambda: began
        assert (await bob.get("/api/threads"))[0] == 401


@sync
async def test_the_network_policy_is_the_administrators(tmp_path):
    async with install(tmp_path) as it:
        bob, root = await it.sign_in(BOB), await it.sign_in(ROOT)
        for who, status in ((bob, 403), (root, 200)):
            tid = (await who.change("POST", "/api/threads", {"title": "t"}))[1]["id"]
            said = await who.change("PATCH", f"/api/threads/{tid}", {"title": "changed", "settings": {"egress_allow": ["example.org"]}})
            row = it.core.store.thread_row(tid)
            assert said[0] == status and (row["title"] == "changed") == ("example.org" in row["settings"]) == (status == 200)


@sync
async def test_a_namespace_whose_manager_is_disabled_gets_another(tmp_path):
    async with install(tmp_path) as it:
        ann, bob, root = await it.sign_in({"sub": "ann", "name": "Ann"}), await it.sign_in(BOB), await it.sign_in(ROOT)
        ids = {b: (await me(b))["id"] for b in (ann, bob, root)}
        ns = (await ann.change("POST", "/api/namespaces", {"name": "Team"}))[1]["id"]
        alone = (await ann.change("POST", "/api/namespaces", {"name": "Alone"}))[1]["id"]
        await ann.change("PUT", f"/api/namespaces/{ns}/members/{ids[bob]}", {"role": "member"})
        await root.change("PATCH", f"/api/people/{ids[ann]}", {"status": "disabled"})
        role = lambda n, u: it.core.db.val("SELECT role FROM members WHERE namespace_id=? AND user_id=?", n, ids[u])  # noqa: E731
        assert role(ns, bob) == "manager" and role(ns, ann) == "manager" and role(alone, ann) == "manager"


@sync
async def test_disabling_somebody_stops_what_runs_in_their_sandboxes(tmp_path):
    async with install(tmp_path) as it:
        bob, root = await it.sign_in(BOB), await it.sign_in(ROOT)
        stopped = []

        async def stop(sandbox_id):
            stopped.append(sandbox_id)
        it.core.sandboxes.stop = stop
        for who in (bob, root):
            tid = (await who.change("POST", "/api/threads", {"title": "t"}))[1]["id"]
            it.core.db.insert("sandboxes", {"id": f"sb_{len((await me(who))['name'])}", "thread_id": tid, "name": "main", "image": "i", "runtime": "docker",
                                            "network": "none", "status": "running", "container": "c", "created_at": now(), "last_used_at": now()})
        await root.change("PATCH", f"/api/people/{(await me(bob))['id']}", {"status": "disabled"})
        assert stopped == ["sb_3"]


@sync
async def test_code_runs_in_containers_of_an_allowed_image(tmp_path):
    from wardroom import sandbox
    was = sandbox.detect
    d = sandbox.no_sandbox("auto", "linux", "", "")
    async with install(tmp_path) as it:
        try:
            for mode, available in (("process", False), ("container", True)):
                async def detect(_, mode=mode, **more):
                    return replace(d, mode=mode)
                sandbox.detect = detect
                assert (await it.core.sandboxes.detection(force=True)).available is available
        finally:
            sandbox.detect = was
        with pytest.raises(sandbox.SandboxError, match="administrator decides"):
            await it.core.sandboxes.ensure("th_1", "main", "ag_1", "registry.example/private")


@sync
async def test_a_shared_install_does_not_become_a_local_one_by_accident(tmp_path):
    from wardroom.upgrade import DatabaseError
    async with install(tmp_path) as it:
        bob = await it.sign_in()
        tid = (await bob.change("POST", "/api/threads", {"title": "t"}))[1]["id"]
        c = crew(it.core, tid=tid)
        it.core.db.conn.close()
        local = replace(it.core.cfg, public_url="", oidc=None)
        with pytest.raises(DatabaseError, match="shared install"):
            api_module.create_app(local)
        core = api_module.create_app(replace(local, leave_shared=True)).state.core
        assert core.orch.spending_hold(core.store.agent_row(c["worker"])) == "ownerless"
        core.db.conn.close()
        core = api_module.create_app(local).state.core                         # and from then on it is a local one
        assert core.orch.spending_hold(core.store.agent_row(c["worker"])) == "ownerless"
        core.db.conn.close()
        again = Install(api_module.create_app(it.core.cfg), it.fake)
        assert [t["id"] for t in (await (await again.sign_in()).get("/api/threads"))[1]] == [tid]
        again.core.db.conn.close()
