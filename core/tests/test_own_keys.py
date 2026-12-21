"""People's own API keys on a shared install (own_keys.py): whose key is used, what happens when one does not work, and that
a key reaches the model endpoint its owner agreed to and nothing and nobody else. The endpoint is a server of the test's."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import anthropic
import pytest
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import api as api_module, config, llm, own_keys, procenv, sealing, usage  # noqa: E402
from wardroom.db import DB, now  # noqa: E402
from wardroom.llm import LLMError, LiveProvider  # noqa: E402
from wardroom.runtime import MAX_RETRIES  # noqa: E402
from wardroom.own_keys import ORGANIZATION, Credential  # noqa: E402
from wardroom.upgrade import VERSION, version_of  # noqa: E402

from helpers_endpoint import FakeAPI, clean, text_stream  # noqa: E402
from helpers_lineage import crew, http  # noqa: E402
from helpers_oidc import provider  # noqa: E402
from test_live_provider import request_for  # noqa: E402
from test_long_mission import LONG_AGO, make_app, says  # noqa: E402
from test_pipeline import until  # noqa: E402
from test_sealing import FILE, cfg_at, close, holds  # noqa: E402
from test_shared import BOB, PUBLIC, ROOT, Install  # noqa: E402

ANN = {"sub": "ann-1", "email": "ann@example.com", "name": "Ann", "groups": []}
ORG = "fake-key-of-the-organization-0000"
KEYS = {"ann": "sk-ant-api03-zqannzqannzqannzqann-0001", "ann2": "sk-ant-api03-zqannzqannzqannzqann-0002", "bob": "sk-ant-api03-zqbobzqbobzqbobzqbob-0001"}


def credentials(headers) -> list[str]:
    """Older versions of the SDK send a key as x-api-key, and newer ones as a bearer value."""
    return [headers[n].removeprefix("Bearer ") for n in ("x-api-key", "authorization") if n in headers]


class Keyed(FakeAPI):
    """The Messages API, answering each key as the test says: `answers[key]` is a status and what the error says."""

    def __init__(self):
        super().__init__()
        self.answers: dict[str, tuple[int, str]] = {}
        self.everybody: tuple[int, str] | None = None

    @property
    def keys(self) -> list[str]:
        """The credential of every request. One with two of them would show here as neither."""
        return [" and ".join(credentials(h)) for _, h in self.seen]

    async def _handle(self, request: web.Request):
        self.seen.append((await request.json(), {k.lower(): v for k, v in request.headers.items()}))
        failure = self.everybody or self.answers.get(self.keys[-1])
        if failure:
            return web.json_response({"type": "error", "error": {"type": "an_error", "message": failure[1]}}, status=failure[0], headers={"x-should-retry": "false"})
        return web.Response(body=text_stream(self.reply_model), content_type="text/event-stream")


class Scripted:
    mode = "live"

    def __init__(self, reply):
        self.reply = reply

    async def complete(self, req, on_delta):
        out = self.reply(req)
        if isinstance(out, Exception):
            raise out
        return out

    def credentials(self):
        return {"present": True, "source": "file", "kind": "api_key", "detail": ""}

    def forget(self, user_id):
        pass


class Shared:
    def __init__(self, it, fake, browsers, ids):
        self.it, self.fake, self.browsers, self.ids, self.core = it, fake, browsers, ids, it.core

    async def do(self, who, method, path, body=None, status=200):
        got, answer = await self.browsers[who].change(method, "/api" + path, body)
        assert got == status, (who, method, path, got, answer)
        return answer

    async def get(self, who, path):
        status, answer = await self.browsers[who].get("/api" + path)
        assert status == 200, (who, path, answer)
        return answer

    async def save(self, who, key=None):
        shown = (await self.get(who, "/settings"))["own_key"]["sent_to"]
        return (await self.do(who, "PUT", "/settings/own-key", {"key": KEYS[key or who], "sent_to": shown}))["own_key"]

    async def ask(self, who, text="hello", namespace=None):
        return (await self.do(who, "POST", "/threads", {"message": text, "namespace_id": namespace}))["id"]

    async def answered(self, tid, n=1):
        await until(lambda: self.core.db.val("SELECT COUNT(*) FROM messages WHERE thread_id=? AND role='agent'", tid) >= n, what="an answer")

    def lead(self, tid):
        return self.core.db.one("SELECT * FROM agents WHERE thread_id=? AND role='lead'", tid)

    async def waits(self, tid):
        await until(lambda: self.core.orch.spending_hold(self.lead(tid)) == "own_key" and not self.core.runtime.turns, what="the agent to wait for a key")

    async def needs(self, who):
        return [i for i in (await self.get(who, "/attention"))["items"] if i["kind"] == "own_key"]


@asynccontextmanager
async def shared(tmp_path, monkeypatch, running=True):
    """An organization with a credential of its own, an administrator (root), ann and bob, and a model endpoint that is not Anthropic's."""
    clean(monkeypatch, tmp_path)
    async with Keyed() as fake, provider(tmp_path, time.time) as (oidc, settings):
        monkeypatch.setenv("ANTHROPIC_BASE_URL", fake.url)
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "fake-token-of-the-service")           # never to go out beside somebody's key
        cfg = replace(config.load(), home=tmp_path / "home", llm_mode="live", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off",
                      public_url=PUBLIC, oidc=settings, encryption=FILE)
        api = api_module.create_app(cfg)
        it = Install(api, oidc)
        it.core.runtime._tool_lists = {"lead": [], "crew": []}
        try:
            browsers = {name: await it.sign_in(person) for name, person in (("root", ROOT), ("ann", ANN), ("bob", BOB))}
            ids = {name: (await b.get("/api/settings"))[1]["user"]["id"] for name, b in browsers.items()}
            here = Shared(it, fake, browsers, ids)
            await here.do("root", "PUT", "/settings/api-key", {"key": ORG})
            if running:
                await it.core.start()
            yield here
        finally:
            if running:
                await it.core.runtime.shutdown()
                it.core._runner.cancel()
            await it.core.stoa.close()
            api.state.routes.viewers.close()
            procenv.restore_all()


def of(test):
    """An async test on a shared install."""
    def wrapped(tmp_path, monkeypatch, caplog):
        caplog.set_level(logging.DEBUG)

        async def go():
            async with shared(tmp_path, monkeypatch) as here:
                await test(here, tmp_path, caplog)
        asyncio.run(go())
    wrapped.__name__ = test.__name__
    return wrapped


# ------------------------------------------------------------------ whose
@of
async def test_the_key_follows_the_owner_of_the_thread(here, tmp_path, caplog):
    assert (await here.get("bob", "/settings"))["own_key"]["uses"] == "organization"
    assert (await here.save("ann"))["uses"] == "own"
    team = (await here.do("ann", "POST", "/namespaces", {"name": "Team"}))["id"]
    await here.do("ann", "PUT", f"/namespaces/{team}/members/{here.ids['bob']}", {"role": "manager"})
    hers, his = await here.ask("ann", namespace=team), await here.ask("bob", namespace=team)
    await here.answered(hers), await here.answered(his)
    assert sorted(here.fake.keys) == sorted([KEYS["ann"], ORG])                  # each with one credential, and none with the service's token
    here.fake.seen.clear()
    await here.do("bob", "POST", f"/threads/{hers}/messages", {"content": "I say something in her thread"})
    await here.answered(hers, 2)
    assert here.fake.keys == [KEYS["ann"]]
    await here.do("ann", "POST", f"/namespaces/{team}/leave")                    # her thread is taken over, and is paid for by whoever does
    await here.do("bob", "POST", f"/threads/{hers}/take")
    await here.do("bob", "POST", f"/threads/{hers}/messages", {"content": "and now it is mine"})
    await here.answered(hers, 3)
    assert here.fake.keys[1:] == [ORG]
    await here.do("ann", "DELETE", "/settings/own-key")
    alone = await here.ask("ann")
    await here.answered(alone)
    assert here.fake.keys[2:] == [ORG]


@of
async def test_an_administrator_can_have_everybody_bring_their_own(here, tmp_path, caplog):
    await here.save("ann")
    assert (await here.do("bob", "PATCH", "/settings", {"own_key_required": True}, status=403))["error"].startswith("Only an administrator")
    await here.do("root", "PATCH", "/settings", {"own_key_required": "yes"}, status=400)
    assert (await here.do("root", "PATCH", "/settings", {"own_key_required": True}))["own_key"] | {"detail": ""} == {
        "saved": False, "saved_at": None, "problem": "missing", "detail": "", "required": True, "uses": None, "sent_to": here.fake.url.split("//")[1]}
    hers, his = await here.ask("ann"), await here.ask("bob")
    await here.answered(hers), await here.waits(his)
    assert here.fake.keys == [KEYS["ann"]]
    told, = await here.needs("bob")
    assert told["problem"] == "missing" and "Settings, Your API key" in told["detail"] and not await here.needs("ann") and len(await here.needs("root")) == 1
    notices = lambda: [m["content"] for m in here.core.db.all("SELECT content FROM messages WHERE thread_id=? AND role='notice'", his)]  # noqa: E731
    await until(lambda: len(notices()) == 1, what="the notice in his thread")
    assert "Nothing has failed" in notices()[0]
    await here.save("bob")                                                       # and it goes on by itself
    await here.answered(his)
    assert here.fake.keys == [KEYS["ann"], KEYS["bob"]] and not await here.needs("bob") and len(notices()) == 1
    await here.do("bob", "DELETE", "/settings/own-key")
    await here.do("bob", "POST", f"/threads/{his}/messages", {"content": "again"})
    await here.waits(his)
    await here.do("root", "PATCH", "/settings", {"own_key_required": False})
    await here.answered(his, 2)
    assert here.fake.keys[2:] == [ORG]


# ------------------------------------------------------------------ one that does not work
@of
async def test_a_refused_key_stops_its_owners_agents_and_nobody_elses(here, tmp_path, caplog):
    team = (await here.do("ann", "POST", "/namespaces", {"name": "Team"}))["id"]
    await here.do("ann", "PUT", f"/namespaces/{team}/members/{here.ids['bob']}")
    here.fake.answers[KEYS["ann"]] = (401, f"invalid x-api-key {KEYS['ann']}")
    await here.save("ann")
    hers = await here.ask("ann", namespace=team)
    await here.waits(hers)
    await here.ask("ann"), await here.ask("ann")
    his = await here.ask("bob")
    await here.answered(his)
    assert here.fake.keys == [KEYS["ann"], ORG]                                  # her other agents did not try the same key again
    lead = here.lead(hers)
    assert (lead["status"], lead["error"]) == ("waiting", None) and "API key" in lead["activity"]
    told, = await here.needs("ann")
    assert told["problem"] == "refused" and "refused" in told["detail"]
    said = json.dumps([await here.get("bob", p) for p in (f"/threads/{hers}/messages", f"/agents/{lead['id']}", f"/agents/{lead['id']}/transcript", "/attention", "/settings")])
    assert "refused" not in said and "Ann is told what to do" in said and not await here.needs("bob")          # what is wrong with it is her business
    await here.save("ann", "ann2")
    await here.answered(hers)
    assert here.fake.keys[2:] and set(here.fake.keys[2:]) == {KEYS["ann2"]} and not await here.needs("ann")


@of
async def test_a_used_up_key_waits_and_is_tried_again_by_one_agent(here, tmp_path, caplog):
    here.fake.answers[KEYS["ann"]] = (400, "Your credit balance is too low to access the Anthropic API.")
    await here.save("ann")
    threads = [await here.ask("ann")]
    await here.waits(threads[0])
    threads += [await here.ask("ann"), await here.ask("ann")]
    assert here.fake.keys == [KEYS["ann"]] and (await here.needs("ann"))[0]["problem"] == "used_up"
    db = here.core.db
    before = "UPDATE own_keys SET problem_at='2020-01-01T00:00:00.000Z'"
    db.run(before)                                                               # an hour later
    await until(lambda: len(here.fake.keys) == 2 and not here.core.runtime.turns, what="one more try")
    await asyncio.sleep(0.6)
    assert len(here.fake.keys) == 2 and (await here.needs("ann"))[0]["problem"] == "used_up"
    here.fake.answers.clear()
    db.run(before)
    for tid in threads:
        await here.answered(tid)
    assert not await here.needs("ann") and db.val("SELECT problem FROM own_keys") is None and ORG not in here.fake.keys
    # And without waiting for the hour, when its owner says so.
    here.fake.answers[KEYS["ann"]] = (402, "payment required")
    late = await here.ask("ann")
    await here.waits(late)
    here.fake.answers.clear()
    await here.do("ann", "POST", "/settings/own-key/again", {"sent_to": (await here.get("ann", "/settings"))["own_key"]["sent_to"]})
    await here.answered(late)


@of
async def test_an_outage_is_of_one_credential(here, tmp_path, caplog):
    core = here.core
    await here.save("ann")

    async def down(who, payer, answered):
        """Fails until everything that uses this credential is paused; meanwhile the other goes on."""
        tid = await here.ask(who)
        for _ in range(3):
            await until(lambda: core.db.val("SELECT COUNT(*) FROM inbox WHERE is_retry=1 AND delivered_at IS NULL AND thread_id=?", tid) and not core.runtime.turns, what="a retry")
            if payer not in core.runtime.outages:
                core.db.run("UPDATE inbox SET available_at=? WHERE is_retry=1 AND delivered_at IS NULL", now(-1))
                core.runtime.poke()
                await asyncio.sleep(0.3)
        assert list(core.runtime.outages) == [payer]
        later = await here.ask(who)
        tries = len(here.fake.keys)
        await here.answered(await here.ask(answered))
        assert len(here.fake.keys) == tries + 1
        return [tid, later]
    here.fake.answers[KEYS["ann"]] = (529, f"Overloaded for {KEYS['ann']}")
    hers = await down("ann", here.ids["ann"], "bob")
    notice = core.db.val("SELECT content FROM messages WHERE thread_id=? AND role='notice'", hers[0])
    assert "the API key of Ann" in notice and "zqann" not in notice
    here.fake.answers.clear()
    core.runtime.outages[here.ids["ann"]]["next_probe"] = 0
    for tid in hers:
        await here.answered(tid)
    assert not core.runtime.outages
    here.fake.answers[ORG] = (500, "down")                                       # the organization's: whoever has a key goes on
    his = await down("bob", ORGANIZATION, "ann")
    here.fake.everybody = (503, "nobody gets through")                           # and a real outage is found with every credential
    tid = await here.ask("ann")
    for _ in range(3):
        await until(lambda: core.db.val("SELECT COUNT(*) FROM inbox WHERE is_retry=1 AND delivered_at IS NULL AND thread_id=?", tid) and not core.runtime.turns, what="a retry")
        core.db.run("UPDATE inbox SET available_at=? WHERE is_retry=1 AND delivered_at IS NULL AND thread_id=?", now(-1), tid)
        core.runtime.poke()
        await asyncio.sleep(0.3)
    assert set(core.runtime.outages) == {ORGANIZATION, here.ids["ann"]}
    here.fake.everybody, here.fake.answers = None, {}
    for o in core.runtime.outages.values():
        o["next_probe"] = 0
    for t in (tid, *his):
        await here.answered(t)
    assert not core.runtime.outages and core.db.val("SELECT COUNT(*) FROM agents WHERE status='error'") == 0


def test_a_key_that_failed_says_nothing_about_the_next(tmp_path, monkeypatch):
    async def go():
        async with shared(tmp_path, monkeypatch, running=False) as here:
            await here.save("ann")
            old = here.core.keys.credential(here.ids["ann"])
            await here.save("ann", "ann2")
            here.core.keys.failed(old, "refused")                                # a call that was under way when she saved another
            assert here.core.keys.trouble(here.ids["ann"]) is None
            here.core.keys.failed(here.core.keys.credential(here.ids["ann"]), "refused")
            assert here.core.keys.trouble(here.ids["ann"]) == "refused"
    asyncio.run(go())


def quiet(test):
    """An async test on a shared install whose engine does nothing by itself."""
    def wrapped(tmp_path, monkeypatch):
        async def go():
            async with shared(tmp_path, monkeypatch, running=False) as here:
                await test(here)
        asyncio.run(go())
    wrapped.__name__ = test.__name__
    return wrapped


async def turn(core, agent_id):
    core.db.run("UPDATE inbox SET available_at=?", LONG_AGO)
    await core.runtime._guarded_turn(agent_id)


def crew_of(here, who):
    return crew(here.core, title=who, tid=here.core.store.create_thread(who, here.ids[who])["id"])


@quiet
async def test_that_others_get_through_says_nothing_about_another_credential(here):
    """An agent that fails while the rest succeed gives its task up, as the trouble is its own. With another key it may be the key's."""
    await here.save("ann")
    core = here.core
    core.provider = Scripted(lambda req: LLMError("overloaded", "500", retryable=True) if req.credential else says())
    hers, his = crew_of(here, "ann"), crew_of(here, "bob")
    core.store.push(hers["worker"], "task_assignment", "go")
    for _ in range(MAX_RETRIES + 3):
        await turn(core, hers["worker"])
        core.store.push(his["lead"], "notice", "go")
        await turn(core, his["lead"])
        time.sleep(0.002)
    worker = core.store.agent_row(hers["worker"])
    assert worker["status"] == "waiting" and core.db.val("SELECT status FROM tasks WHERE id=?", worker["task_id"]) == "running"
    assert set(core.runtime.outages) == {here.ids["ann"]} and set(core.runtime.last_ok) == {ORGANIZATION}
    core.provider = LiveProvider(core.cfg, core.endpoint)
    await here.save("ann", "ann2")                                               # a new key: nothing that went wrong with the old one counts
    assert not core.runtime.outages and worker["id"] in core.store.wakeable_agents()


@quiet
async def test_one_agent_tries_again_for_everybody_with_its_credential(here):
    await here.save("ann")
    core, ann = here.core, here.ids["ann"]
    core.provider = Scripted(lambda req: LLMError("overloaded", "500", retryable=True))
    hers, his = [crew_of(here, "ann") for _ in range(3)], crew_of(here, "bob")
    for c in (*hers, his):
        core.store.push(c["lead"], "notice", "go")
    for payer in (ann, ORGANIZATION):
        core.runtime.outages[payer] = {"kind": "overloaded", "detail": "", "since": now(), "probes": 0, "next_probe": 0}
    core.runtime.step()
    assert his["lead"] in core.runtime.turns and len(core.runtime.turns) == 2    # one of hers, and one of those that use the organization's
    core.runtime.step()
    assert len(core.runtime.turns) == 2
    await asyncio.gather(*core.runtime.turns.values())


@quiet
async def test_nobody_is_prompted_or_given_up_on_while_there_is_no_key(here):
    core = here.core
    hers, his = crew_of(here, "ann"), crew_of(here, "bob")
    await here.save("bob")
    core.db.run("UPDATE agents SET last_active_at=?, status='waiting' WHERE role != 'lead'", LONG_AGO)
    core.keys.require(True)
    core.orch.watchdog()
    prompted = {r["agent_id"] for r in core.db.all("SELECT agent_id FROM inbox WHERE kind='nudge'")}
    assert his["worker"] in prompted and hers["worker"] not in prompted
    assert core.orch.model_away(hers["tid"]) and not core.orch.model_away(his["tid"])


@quiet
async def test_the_organizations_credential_changing_wakes_those_who_use_it(here):
    await here.save("ann")
    core, hers, his = here.core, crew_of(here, "ann"), crew_of(here, "bob")
    core.db.run("UPDATE agents SET status='error' WHERE role='lead'")
    await here.do("root", "PUT", "/settings/api-key", {"key": "another-key-of-the-organization"})
    assert [core.store.agent_row(c["lead"])["status"] for c in (hers, his)] == ["error", "queued"]
    await here.save("ann", "ann2")
    assert core.store.agent_row(hers["lead"])["status"] == "queued"


@quiet
async def test_a_client_does_not_outlive_its_key(here):
    await here.save("ann")
    core, ann = here.core, here.ids["ann"]
    here_now = lambda: core.provider._own_client(core.keys.credential(ann)) and list(core.provider._own)  # noqa: E731
    assert here_now() == [ann]
    await here.do("ann", "DELETE", "/settings/own-key")
    assert not core.provider._own
    await here.save("ann")
    assert here_now() == [ann]
    core.set_user_status(ann, "disabled")
    assert not core.provider._own
    core.set_user_status(ann, "active")
    assert here_now() == [ann]
    core.db.seal.broken["namespace"] = {ann}                                     # something else of hers is damaged, and her agents rest
    core.db.shadow()
    assert core.keys.whose(ann) == ann and core.keys.trouble(ann) is None        # which does not make the organization pay for her
    core.db.seal.ring.destroy_user(ann)
    with pytest.raises(sealing.CryptoError):
        core.keys.credential(ann)
    assert not core.provider._own


# ------------------------------------------------------------------ where a key goes
@of
async def test_a_key_goes_only_where_its_owner_agreed(here, tmp_path, caplog):
    shown = here.fake.url.split("//")[1]
    for wrong in (None, "", "api.anthropic.com"):
        assert "Where model calls are sent" in (await here.do("ann", "PUT", "/settings/own-key", {"key": KEYS["ann"], "sent_to": wrong}, status=400))["error"]
    assert (await here.save("ann"))["sent_to"] == shown
    async with Keyed() as elsewhere:
        await here.do("root", "PATCH", "/settings", {"endpoint": {"base_url": elsewhere.url}})
        hers, his = await here.ask("ann"), await here.ask("bob")
        await here.answered(his), await here.waits(hers)
        assert elsewhere.keys == [ORG]
        there = elsewhere.url.split("//")[1]
        told, = await here.needs("ann")
        assert told["problem"] == "moved" and there in told["detail"]
        await here.do("ann", "POST", "/settings/own-key/again", {"sent_to": shown}, status=400)
        assert elsewhere.keys == [ORG]
        await here.do("ann", "POST", "/settings/own-key/again", {"sent_to": there})
        await here.answered(hers)
        assert elsewhere.keys == [ORG, KEYS["ann"]]
        # A proxy that an administrator puts in between is somewhere else, too.
        await here.do("root", "PATCH", "/settings", {"endpoint": {"env": {"HTTPS_PROXY": "http://proxy.example:1"}}})
        now_shown = (await here.get("ann", "/settings"))["own_key"]
        assert now_shown["problem"] == "moved" and now_shown["sent_to"] == f"{there}, through a proxy or with certificates that an administrator has set"
        await here.do("root", "PATCH", "/settings", {"endpoint": {"env": {"HTTPS_PROXY": None, "E_PLAIN": "x"}, "model_names": {"claude-opus-5-5": "house-opus"}}})
        assert (await here.get("ann", "/settings"))["own_key"]["problem"] is None          # what does not change where it goes does not matter
        # Anthropic itself may always have it.
        os.environ.pop("ANTHROPIC_BASE_URL")
        await here.do("root", "PATCH", "/settings", {"endpoint": {"base_url": ""}})
        assert (await here.get("ann", "/settings"))["own_key"] | {"saved_at": ""} == {
            "saved": True, "saved_at": "", "problem": None, "detail": None, "required": False, "uses": "own", "sent_to": None}


def test_a_call_under_way_does_not_follow_the_endpoint(tmp_path, monkeypatch):
    """Between one try and the next of the same call the address may change. The key does not go along."""
    clean(monkeypatch, tmp_path)

    class Moving:
        version, place = 0, "here"

        def may_send(self, agreed):
            return self.place == agreed

        def client_options(self):
            return {"base_url": self.url}
        sent_to = lambda self: "x"  # noqa: E731
        wire_model = lambda self, m: m  # noqa: E731

    async def go():
        async with Keyed() as first, Keyed() as second:
            endpoint = Moving()
            endpoint.url = first.url

            async def refuse(request):
                endpoint.version, endpoint.url, endpoint.place = 1, second.url, "there"
                first.seen.append((await request.json(), {}))
                return web.json_response({"type": "error", "error": {"type": "invalid_request_error", "message": "fallbacks: unknown"}}, status=400)
            first._handle = refuse
            async with first_again(first) as url:
                endpoint.url = url
                p = LiveProvider(replace(config.load(), home=tmp_path), endpoint)
                req = request_for()
                req.credential = Credential("ann", "v1", KEYS["ann"], "here")
                with pytest.raises(LLMError) as e:
                    await p.complete(req, lambda *a: None)
            assert e.value.kind == "moved" and second.seen == [] and len(first.seen) == 1
    asyncio.run(go())


@asynccontextmanager
async def first_again(fake):
    """The same server again, with the handler it has now."""
    app = web.Application()
    app.router.add_post("/v1/messages", fake._handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        yield f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    finally:
        await runner.cleanup()


# ------------------------------------------------------------------ who else gets to see it
def test_a_key_is_nowhere_but_at_the_endpoint(tmp_path, monkeypatch, caplog):
    """An endpoint that repeats the key in everything it refuses, with the log as talkative as it gets."""
    caplog.set_level(logging.DEBUG)
    marks = [k.removeprefix("sk-ant-api03-")[:16] for k in KEYS.values()]

    def clean_of(what, text):
        assert not [m for m in marks if m in text], what

    async def go():
        async with shared(tmp_path, monkeypatch) as here:
            core, team = here.core, (await here.do("ann", "POST", "/namespaces", {"name": "Team"}))["id"]
            await here.do("ann", "PUT", f"/namespaces/{team}/members/{here.ids['bob']}")
            async with here.browsers["bob"].stream() as (his, _), here.browsers["ann"].stream() as (hers, _), here.browsers["root"].stream() as (roots, _):
                saved = await here.save("ann")
                await here.save("bob")
                clean_of("the answer to saving", json.dumps(saved))
                tids = []
                account = "3f2a1b4c-0000-4000-8000-0123456789ab"
                for status, message in ((400, "fallbacks: bad request by {key} of {account}"), (500, "oops {key} {account}"), (429, "slow down {key} {account}"), (404, "no model for {key} {account}"),
                                        (409, "conflict {key} {account}"), (403, "forbidden {key} {account}"), (401, "who is {key} {account}")):
                    here.fake.answers[KEYS["ann"]] = (status, message.format(key=KEYS["ann"], account=account))
                    seen = len(here.fake.keys)
                    tids.append(await here.ask("ann", f"status {status}", team))
                    await until(lambda: len(here.fake.keys) > seen and not core.runtime.turns, what=f"the call that ends in {status}")
                    if status == 403:
                        await here.save("ann", "ann2")
                        await here.save("ann")
                assert core.keys.trouble(here.ids["ann"]) == "refused"
                assert account not in json.dumps(core.db.all("SELECT * FROM agents") + core.db.all("SELECT * FROM messages"))
                for who in ("ann", "bob", "root"):
                    for path in ("/settings", "/attention", "/threads", "/activity", "/agents", "/feed", "/users", "/namespaces", *(("/people", "/usage/fleet") if who == "root" else ()),
                                 *(f"/threads/{t}{rest}" for t in tids if who != "root" for rest in ("", "/messages", "/activity", "/usage/requests")),
                                 *(f"/agents/{here.lead(t)['id']}{rest}" for t in tids if who != "root" for rest in ("", "/transcript", "/traffic"))):
                        clean_of((who, path), json.dumps(await here.get(who, path)))
                await asyncio.sleep(0.2)
                for said in (his, hers, roots):
                    assert len(said) > 1
                    clean_of("the live stream", "".join(said))
            clean_of("the environment", json.dumps([dict(os.environ), procenv.child_env()]))
            for table in ("agents", "messages", "transcript", "events", "inbox", "user_settings", "settings"):
                clean_of(table, json.dumps(core.db.all(f"SELECT * FROM {table}")))
            clean_of("a request, printed", repr(core.runtime._request(here.lead(tids[0]), [], [])) + repr(core.keys.credential(here.ids["ann"])) + str(vars(core.keys)))
            assert core.db.val("SELECT secret FROM own_keys WHERE user_id=?", here.ids["ann"]) == KEYS["ann"]       # the engine can, and it is
            sealed = core.db.conn.execute("SELECT secret FROM main.own_keys WHERE user_id=?", (here.ids["ann"],)).fetchone()[0]
            assert core.db.seal.ring.store.data_key(sealed.split(":")[2])["user_id"] == here.ids["ann"]             # ... under her own key
            for m in marks:
                assert holds(tmp_path, m) == [], m
            # Removed, it is not left on disk in the encrypted form either.
            assert holds(tmp_path, sealed)
            await here.do("ann", "DELETE", "/settings/own-key")
            assert holds(tmp_path, sealed) == [] and here.ids["ann"] not in core.provider._own
    asyncio.run(go())
    clean_of("the log", caplog.text)


def test_what_is_not_a_key_is_refused_without_repeating_it(tmp_path, monkeypatch):
    async def go():
        async with shared(tmp_path, monkeypatch, running=False) as here:
            shown = here.fake.url.split("//")[1]
            for bad in ("zqsecretzq", "zqsecretzq with spaces in it, and long", "zqsecretzq\u2019" + "x" * 30, "sk-ant-oat01-zqsecretzqzqsecretzq", "sk-ant-admin01-zqsecretzqzqsecretzq", "", "zqsecretzq" * 60):
                answer = await here.do("ann", "PUT", "/settings/own-key", {"key": bad, "sent_to": shown}, status=400)
                assert "zqsecretzq" not in json.dumps(answer)
            assert not here.core.db.val("SELECT COUNT(*) FROM own_keys")
            await here.do("ann", "POST", "/settings/own-key/again", {"sent_to": shown}, status=400)
    asyncio.run(go())
    with pytest.raises(ValueError, match="sk-ant-"):
        own_keys.check("some-key-of-a-gateway-1234567890", elsewhere=False)
    assert own_keys.check(" ANTHROPIC_API_KEY=\"" + KEYS["ann"] + "\"\n", elsewhere=False) == KEYS["ann"]


def test_a_damaged_key_is_said_to_be_and_nothing_of_it_is_kept(tmp_path, monkeypatch):
    async def go():
        async with shared(tmp_path, monkeypatch, running=False) as here:
            await here.save("ann")
            db, ann = here.core.db, here.ids["ann"]
            good = db.conn.execute("SELECT secret FROM main.own_keys").fetchone()[0]
            db.conn.execute("UPDATE main.own_keys SET goes_to='planted'")
            assert here.core.keys.trouble(ann) == "unreadable" and "again" in (await here.needs("ann"))[0]["detail"] and not db.seal.broken
            state = sealing.state_of(db.conn)
            assert sealing.repair(db.conn, db.seal, here.core.cfg.home, state["columns"], {}) == 1
            assert here.core.keys.trouble(ann) == "unreadable"                   # and not as if she had none, which the organization would pay for
            assert good not in "".join(p.read_text("utf-8") for p in (here.core.cfg.home / "unreadable").iterdir())
            await here.save("ann")
            assert here.core.keys.trouble(ann) is None
    asyncio.run(go())


# ------------------------------------------------------------------ clients
def test_every_key_has_a_client_of_its_own_and_only_so_many_are_kept(tmp_path, monkeypatch):
    clean(monkeypatch, tmp_path)
    monkeypatch.setattr(llm, "MAX_OWN_CLIENTS", 2)

    async def go():
        async with Keyed() as fake:
            monkeypatch.setenv("ANTHROPIC_BASE_URL", fake.url)
            monkeypatch.setenv("ANTHROPIC_API_KEY", ORG)
            p = LiveProvider(replace(config.load(), home=tmp_path))

            async def call(who=None, version="1", key=None):
                req = request_for()
                req.credential = Credential(who, version, key or f"key-of-{who}-aaaaaaaaaaaa", "") if who else None
                await p.complete(req, lambda *a: None)
                return p._own[who].client if who else p._client
            a, org = await call("a"), await call()
            assert await call("a") is a and await call() is org and a is not org and await call("b") is not a
            assert fake.keys == ["key-of-a-aaaaaaaaaaaa", ORG, "key-of-a-aaaaaaaaaaaa", ORG, "key-of-b-aaaaaaaaaaaa"]
            changed = await call("a", "2", "another-key-of-a-aaaa")
            assert changed is not a and fake.keys[-1] == "another-key-of-a-aaaa"
            await call("c")                                                      # b's was unused the longest
            assert list(p._own) == ["a", "c"] and p._client is org
            p.forget("a")
            assert list(p._own) == ["c"]

            # A version of the SDK that adds the token of the service, from the environment, to whatever key it is given.
            real_client = anthropic.AsyncAnthropic

            class Adding(real_client):
                def __init__(self, **options):
                    super().__init__(**options)
                    self.auth_token = "fake-token-of-the-service"
            with monkeypatch.context() as m:
                m.setattr(anthropic, "AsyncAnthropic", Adding)
                assert (await call("c", "2")).auth_token is None

            # What the API turns down for one account is still asked for with the others.
            real = fake._handle

            async def no_fallbacks(request):
                body = await request.json()
                if "fallbacks" in body and credentials({k.lower(): v for k, v in request.headers.items()})[0].startswith("key-of-c"):
                    return web.json_response({"type": "error", "error": {"type": "invalid_request_error", "message": "fallbacks: not for you"}}, status=400)
                return await real(request)
            fake._handle = no_fallbacks
            async with first_again(fake) as url:
                monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
                p.forget("c")
                p._client = None
                fake.seen.clear()
                for who in ("c", "c", "a", None):
                    await call(who)
                assert ["fallbacks" in body for body, _ in fake.seen] == [False, False, True, True]
    asyncio.run(go())


# ------------------------------------------------------------------ who paid
@of
async def test_usage_says_by_name_whose_credential_paid(here, tmp_path, caplog):
    await here.save("ann")
    team = (await here.do("ann", "POST", "/namespaces", {"name": "Team"}))["id"]
    await here.do("ann", "PUT", f"/namespaces/{team}/members/{here.ids['bob']}")
    hers, his = await here.ask("ann", namespace=team), await here.ask("bob", namespace=team)
    await here.answered(hers), await here.answered(his)
    assert [r["paid_by"] for t in (hers, his) for r in await here.get("bob", f"/threads/{t}/usage/requests")] == ["Ann", None]
    fleet = await here.get("root", "/usage/fleet")
    assert sorted((c["name"], c["organization"], c["requests"]) for c in fleet["by_credential"]) == [("Ann", False, 1), ("The organization", True, 1)]
    assert sum(c["cost_usd"] for c in fleet["by_credential"]) == pytest.approx(fleet["total"]["cost_usd"], abs=1e-3) and len(fleet["people"]) == 2
    await here.do("ann", "DELETE", "/settings/own-key")
    await here.do("ann", "POST", f"/threads/{hers}/messages", {"content": "more"})
    await here.answered(hers, 2)
    fleet = await here.get("root", "/usage/fleet")
    assert {c["name"]: c["requests"] for c in fleet["by_credential"]} == {"Ann": 1, "The organization": 2}      # what was paid stays paid by whoever did


def test_what_was_used_before_the_upgrade_was_the_organizations(tmp_path, monkeypatch):
    monkeypatch.setenv("WARDROOM_ENCRYPTION", "off")
    app = make_app(tmp_path)
    c = crew(app)
    app.store.add_usage(c["worker"], "claude-opus-5-5", {"input_tokens": 10, "output_tokens": 2})
    before, conn = app.db.all("SELECT * FROM usage_daily"), app.db.conn
    conn.execute("ALTER TABLE usage_log DROP COLUMN paid_by")
    conn.execute("CREATE TABLE old (user_id TEXT NOT NULL, day TEXT NOT NULL, model TEXT NOT NULL, requests INTEGER NOT NULL, input_tokens INTEGER NOT NULL, "
                 "output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, cost_usd REAL NOT NULL, PRIMARY KEY (user_id, day, model))")
    conn.execute("INSERT INTO old SELECT user_id, day, model, requests, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd FROM usage_daily")
    for sql in ("DROP TABLE usage_daily", "ALTER TABLE old RENAME TO usage_daily", "DROP TABLE own_keys", "PRAGMA user_version=9"):
        conn.execute(sql)
    conn.close()
    db = DB(app.cfg.db_path)
    assert version_of(db.conn) == VERSION and db.all("SELECT * FROM usage_daily") == before and before[0]["paid_by"] == ORGANIZATION
    assert [r["paid_by"] for r in db.all("SELECT paid_by FROM usage_log")] == [ORGANIZATION] and db.all("SELECT * FROM own_keys") == []
    for paid_by in ("ann", ""):                                                  # the same day, model and person, with either
        db.add_usage(before[0]["user_id"], before[0]["model"], {**{k: 1 for k in usage.TOKENS}, "cost_usd": 1.0}, paid_by)
    assert sorted((r["paid_by"], r["requests"]) for r in db.all("SELECT * FROM usage_daily")) == [("", 2), ("ann", 1)]


# ------------------------------------------------------------------ a local install
def test_a_local_install_knows_nothing_of_it(tmp_path, monkeypatch):
    clean(monkeypatch, tmp_path)
    api = api_module.create_app(replace(cfg_at(tmp_path), llm_mode="mock"))
    core = api.state.core

    async def go():
        settings = (await http(api, "GET", "/api/settings"))[1]
        assert "own_key" not in settings and "own_key_required" not in settings["shared_limits"]
        for method, path, body in (("PUT", "/api/settings/own-key", {"key": KEYS["ann"]}), ("DELETE", "/api/settings/own-key", None), ("POST", "/api/settings/own-key/again", {}),
                                   ("PATCH", "/api/settings", {"own_key_required": True})):
            assert (await http(api, method, path, body))[0] == 404, path
        c = crew(core)
        core.store.add_usage(c["worker"], "claude-opus-5-5", {"input_tokens": 10})
        assert "by_credential" not in (await http(api, "GET", "/api/usage/fleet"))[1]
        assert "paid_by" not in (await http(api, "GET", f"/api/threads/{c['tid']}/usage/requests"))[1][0]
        await core.stoa.close()
    asyncio.run(go())
    # Even if there is a key in the database, from when the install was a shared one.
    core.db.insert("own_keys", {"user_id": "local", "version": "v", "secret": KEYS["ann"], "goes_to": "", "saved_at": now()})
    core.db.set_setting(own_keys.REQUIRED, True)
    assert core.keys.trouble("local") is None and core.keys.credential("local") is None and core.keys.whose("local") == ORGANIZATION
    close(core)
