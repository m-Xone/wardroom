"""People's own API keys where things go wrong around them: a key service that refuses one person, an endpoint that refuses for a
while or says too much, an address that changes unseen, a key that is removed in the middle of a call."""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import own_keys  # noqa: E402
from wardroom.db import now  # noqa: E402
from wardroom.llm import LLMError, quiet_libraries  # noqa: E402
from wardroom.own_keys import Credential  # noqa: E402
from wardroom.runtime import MAX_RETRIES  # noqa: E402

from helpers_endpoint import make_api, req  # noqa: E402
from helpers_lineage import crew  # noqa: E402
from test_live_provider import request_for  # noqa: E402
from test_long_mission import LONG_AGO  # noqa: E402
from test_own_keys import KEYS, ORG, Keyed, crew_of, first_again, of, quiet, turn  # noqa: E402
from test_sealing import holds, remote  # noqa: E402,F401


def failure(status, kind, message, **headers):
    return web.json_response({"type": "error", "error": {"type": kind, "message": message}}, status=status, headers={"x-should-retry": "false", **headers})


async def call(core, credential):
    r = request_for()
    r.credential = credential
    return await core.provider.complete(r, lambda *a: None)


# ------------------------------------------------------------------ the key service refuses one person
@pytest.mark.parametrize("first", ["mission", "question", "goal", "request"])
def test_one_person_whose_keys_are_refused_stops_nobody_else(remote, first):
    _, app, kms = remote
    app.store.shared = True
    clock = [1000.0]
    app.db.seal.ring._clock = lambda: clock[0]
    for user in ("ann", "bob"):
        app.store.add_user(user, user.capitalize())
    team = app.namespaces.create("ann", "Team")["id"]
    app.namespaces.set_member(team, "bob")
    hers = crew(app, title="hers", tid=app.store.create_thread("a", "ann", team)["id"])
    his = crew(app, title="his", tid=app.store.create_thread("b", "bob", team)["id"])
    app.db.insert("own_keys", {"user_id": "ann", "version": "v", "secret": KEYS["ann"], "goes_to": " Anthropic", "saved_at": now()})
    app.db.run("UPDATE agents SET last_active_at=?, status='waiting' WHERE role != 'lead'", LONG_AGO)
    # Something of hers that each of the loops comes to before it comes to his mission.
    if first == "question":
        app.db.set_user_setting("ann", "limits", {"question_reminder_minutes": 1})
        app.ask_user(app.store.agent_row(hers["lead"]), "Which?", ["A", "B"])
        app.db.run("UPDATE messages SET created_at=? WHERE question_status='open'", LONG_AGO)
    if first == "goal":
        app.db.insert("goals", {"id": "g", "namespace_id": team, "thread_id": hers["tid"], "title": "t", "brief": "b", "done_when": "d", "status": "active", "created_at": LONG_AGO})
    if first == "request":
        app.db.insert("requests", {"id": "r", "namespace_id": team, "from_thread_id": his["tid"], "from_agent_id": his["lead"], "to_thread_id": hers["tid"], "title": "t",
                                   "brief": "b", "done_when": "d", "status": "open", "created_at": LONG_AGO})
    clock[0] += 7200
    kms.refuse_context = "user:ann"
    app.orch.watchdog()                                                          # one round is enough, and it does not raise
    nudged = {r["agent_id"] for r in app.db.all("SELECT agent_id FROM inbox WHERE kind='nudge'")}
    assert his["worker"] in nudged and not nudged & {hers["worker"], hers["lead"]}
    assert app.db.seal.broken == {"namespace": {"ann"}}
    app.orch.watchdog()                                                          # and so are the next, while it stays that way
    assert app.orch.model_away(hers["tid"]) and not app.orch.model_away(his["tid"]) and app.orch.spending_hold(app.store.agent_row(hers["worker"])) == "unreadable"


def test_a_key_service_that_is_away_is_still_everybodys(remote):
    _, app, kms = remote
    clock = [1000.0]
    app.db.seal.ring._clock = lambda: clock[0]
    app.store.shared = True
    app.store.add_user("ann", "Ann")
    crew(app, tid=app.store.create_thread("a", "ann")["id"])
    app.db.insert("own_keys", {"user_id": "ann", "version": "v", "secret": KEYS["ann"], "goes_to": " Anthropic", "saved_at": now()})
    app.db.run("UPDATE agents SET last_active_at=?, status='waiting' WHERE role != 'lead'", LONG_AGO)
    clock[0] += 7200
    kms.away = True
    with pytest.raises(own_keys.CryptoError) as e:
        app.orch._each([{}], lambda _: app.keys.trouble("ann"))                  # about her key, and yet not about her
    assert e.value.place[0] == "own_keys" and app.db.seal.concerns(e.value) is None
    with pytest.raises(own_keys.CryptoError):
        app.orch.watchdog()
    assert not app.db.seal.broken


# ------------------------------------------------------------------ what a refusal says, and for how long
@quiet
async def test_what_an_account_may_not_do_does_not_condemn_its_key(here):
    """Somebody else in the thread chose a model that its owner's account may not use."""
    await here.save("ann")
    core, ann = here.core, here.ids["ann"]
    hers, other = crew_of(here, "ann"), crew_of(here, "ann")
    here.fake.answers[KEYS["ann"]] = (403, "your account may not use this model")
    for n in range(MAX_RETRIES + 1):
        core.store.push(hers["worker"], "task_assignment", "go") if n == 0 else None
        core.runtime.last_ok[ann] = time.time() + 1                             # her other agents get through
        await turn(core, hers["worker"])
        assert core.keys.trouble(ann) is None and not core.runtime.outages and core.orch.spending_hold(core.store.agent_row(other["lead"])) is None
        assert core.store.agent_row(hers["worker"])["status"] == ("waiting" if n < MAX_RETRIES else "error"), n
    error = core.store.agent_row(hers["worker"])["error"]
    assert "may not do this" in error and "your account" not in error
    assert core.db.val("SELECT status FROM tasks WHERE id=?", hers["task"]) == "failed"        # its director finds another way


@quiet
async def test_when_nothing_gets_through_with_a_key_the_work_is_not_given_up(here):
    """Some gateways say 403 to a key that was withdrawn."""
    await here.save("ann")
    core = here.core
    hers = crew_of(here, "ann")
    here.fake.answers[KEYS["ann"]] = (403, "your account may not")
    core.store.push(hers["worker"], "task_assignment", "go")
    for _ in range(MAX_RETRIES + 4):
        await turn(core, hers["worker"])
    assert core.store.agent_row(hers["worker"])["status"] == "waiting" and core.db.val("SELECT status FROM tasks WHERE id=?", hers["task"]) == "running"
    told = [r["content"] for r in core.db.all("SELECT content FROM messages WHERE thread_id=? AND role='notice'", hers["tid"])]
    assert len(told) == 1 and "goes on trying" in told[0] and "your account" not in told[0]
    here.fake.answers.clear()
    await turn(core, hers["worker"])
    assert not core.store.agent_state(hers["worker"]).get("retries")


@of
async def test_only_one_agent_is_woken_to_try_a_key_again(here, tmp_path, caplog):
    await here.save("ann")
    here.fake.answers[KEYS["ann"]] = (401, "no")
    first = await here.ask("ann")
    await here.waits(first)
    for _ in range(3):
        await here.ask("ann")
    db = here.core.db
    rows = lambda: db.val("SELECT COUNT(*) FROM transcript")                    # noqa: E731
    before = rows()
    for n in range(2, 5):
        db.run("UPDATE own_keys SET problem_at=?", now(-4000))
        await until_keys(here, n)
    assert rows() - before <= 3, "agents that did not try were woken all the same"


@of
async def test_an_endpoint_that_refuses_everybody_for_a_moment_needs_no_click(here, tmp_path, caplog):
    await here.save("ann")
    here.fake.answers[KEYS["ann"]] = (401, "who are you")
    threads = [await here.ask("ann")]
    await here.waits(threads[0])
    threads += [await here.ask("ann"), await here.ask("ann")]
    db, ann = here.core.db, here.ids["ann"]

    def ago(seconds):
        db.run("UPDATE own_keys SET problem_at=?", now(-seconds))
    ago(50)
    await asyncio.sleep(0.6)
    assert len(here.fake.keys) == 1
    ago(70)                                                                      # after a minute one agent tries, and then not for five
    await until_keys(here, 2)
    ago(70)
    await asyncio.sleep(0.6)
    assert len(here.fake.keys) == 2 and here.core.keys.trouble(ann) == "refused"
    here.fake.answers.clear()
    ago(310)
    for t in threads:
        await here.answered(t)
    assert not await here.needs("ann") and ORG not in here.fake.keys


async def until_keys(here, n):
    from test_pipeline import until
    await until(lambda: len(here.fake.keys) == n and not here.core.runtime.turns, what=f"request {n}")


@quiet
async def test_that_an_account_cannot_pay_is_said_by_the_api_and_not_by_what_it_repeats(here):
    await here.save("ann")
    core = here.core
    key = core.keys.credential(here.ids["ann"])
    for status, kind, message, expected in ((400, "invalid_request_error", "messages.0: 'fix the billing page, my credit balance is too low, usage limit' is not valid", "bad_request"),
                                            (400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API.", "used_up"),
                                            (400, "invalid_request_error", "You have reached your specified API usage limits. You will regain access on 2027-01-01.", "used_up"),
                                            (400, "billing_error", "x", "used_up"), (402, "x", "x", "used_up")):
        async def answer(request, reply=(status, kind, message)):
            await request.read()
            return failure(*reply)
        here.fake._handle = answer
        async with first_again(here.fake) as url:
            os.environ["ANTHROPIC_BASE_URL"] = url
            core.endpoint.may_send = lambda agreed: True
            core.provider.forget(key.id)
            with pytest.raises(LLMError) as e:
                await call(core, key)
            assert e.value.kind == expected, message


# ------------------------------------------------------------------ where a key goes, and what is shown of it
@quiet
async def test_everything_about_the_destination_is_shown_and_agreed_to(here):
    env = {"HTTPS_PROXY": None, "SSL_CERT_FILE": None, "SSLKEYLOGFILE": None}
    ways = [({"base_url": "https://gw.example.com/one"}, "https://gw.example.com/one"), ({"base_url": "https://gw.example.com/two"}, "https://gw.example.com/two"),
            ({"env": {**env, "HTTPS_PROXY": "http://user:zqpassword@first.example:1"}}, "through the proxy first.example:1"),
            ({"env": {**env, "HTTPS_PROXY": "http://user:zqpassword@second.example:1"}}, "through the proxy second.example:1"),
            ({"env": {**env, "SSL_CERT_FILE": "/tmp/ca.pem"}}, "certificates"), ({"env": {**env, "SSLKEYLOGFILE": "/tmp/keys"}}, "written to a file")]
    page, seen = None, set()
    for change, words in ways:
        await here.do("root", "PATCH", "/settings", {"endpoint": change})
        own = (await here.get("ann", "/settings"))["own_key"]
        assert words in own["sent_to"] and "zqpassword" not in str(own) and own["destination"] not in seen
        assert here.core.endpoint.destination() not in str(own)                  # which a password could be guessed from
        if page:                                                                 # loaded before the change
            assert own["problem"] == "moved" and own["agreed_to"] == page["sent_to"] != own["sent_to"]
            for method, path in (("PUT", "/settings/own-key"), ("POST", "/settings/own-key/again")):
                await here.do("ann", method, path, {"key": KEYS["ann"], "destination": page["destination"]}, status=400)
        await here.do("ann", "PUT", "/settings/own-key", {"key": KEYS["ann"], "destination": own["destination"]})
        page = own
        seen.add(own["destination"])
    await here.do("root", "PATCH", "/settings", {"endpoint": {"env": {**env, "E_PLAIN": "x"}, "model_names": {"claude-opus-5-5": "house-opus"}}})
    await here.do("ann", "PUT", "/settings/own-key", {"key": KEYS["ann"], "destination": await here.destination()})
    await here.do("root", "PATCH", "/settings", {"endpoint": {"env": {"E_PLAIN": "y"}, "model_names": {"claude-opus-5-5": "another"}}})
    assert (await here.get("ann", "/settings"))["own_key"]["problem"] is None     # what does not change where it goes does not matter


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "SSL_CERT_FILE"])
def test_what_the_service_was_started_with_counts(tmp_path, monkeypatch, name):
    @quiet
    async def check(here):
        endpoint = here.core.endpoint
        monkeypatch.delenv("ANTHROPIC_BASE_URL")
        assert endpoint.shown_destination() is None and not endpoint.destination()
        monkeypatch.setenv(name, "http://ambient.example:3128")
        assert ("certificates" if name == "SSL_CERT_FILE" else "the proxy ambient.example:3128") in endpoint.shown_destination() and endpoint.shown_destination().startswith("Anthropic")
        assert endpoint.destination() and not endpoint.may_send("")
        await here.do("ann", "PUT", "/settings/own-key", {"key": KEYS["ann"]}, status=400)
        with pytest.raises(LLMError):
            await call(here.core, Credential(here.ids["ann"], "v", KEYS["ann"], ""))
        await here.save("ann")
        assert here.core.keys.trouble(here.ids["ann"]) is None
    check(tmp_path, monkeypatch)


@quiet
async def test_an_address_is_shown_without_what_may_be_secret_in_it(here):
    os.environ["ANTHROPIC_BASE_URL"] = "https://user:zqpassword@gw.example.com/path?token=zqtoken"
    assert here.core.endpoint.shown_destination() == "https://gw.example.com/path"


@quiet
async def test_a_redirect_is_not_followed(here):
    core = here.core
    async with Keyed() as other:
        async def move(request):
            await request.read()
            return web.Response(status=307, headers={"Location": other.url + "/v1/messages", "x-should-retry": "false"})
        here.fake._handle = move
        async with first_again(here.fake) as url:
            os.environ["ANTHROPIC_BASE_URL"] = url
            await here.save("ann")
            with pytest.raises(LLMError) as e:
                await call(core, core.keys.credential(here.ids["ann"]))
        assert other.seen == [] and e.value.kind == "connection" and e.value.retryable


# ------------------------------------------------------------------ a key that goes away meanwhile
@pytest.mark.parametrize("how", ["feature", "sdk"])
@pytest.mark.parametrize("what", ["remove", "replace", "disable"])
def test_a_key_that_is_gone_is_not_used_for_another_try(tmp_path, monkeypatch, how, what):
    @quiet
    async def check(here):
        core, ann = here.core, here.ids["ann"]
        await here.save("ann")
        asked = []

        async def answer(request):
            asked.append((await request.json(), dict(request.headers)))
            if len(asked) == 1:
                if what == "remove":
                    core.keys.remove(ann)
                elif what == "replace":
                    core.keys.save(ann, KEYS["ann2"], core.endpoint.token())
                else:
                    core.set_user_status(ann, "disabled")
            if how == "sdk":                                                     # which it tries again by itself
                return failure(529, "overloaded_error", "busy", **{"x-should-retry": "true", "retry-after-ms": "10"})
            return failure(400, "invalid_request_error", "fallbacks: unknown")
        here.fake._handle = answer
        async with first_again(here.fake) as url:
            os.environ["ANTHROPIC_BASE_URL"] = url
            await here.do("ann", "POST", "/settings/own-key/again", {"destination": await here.destination()})
            with pytest.raises(LLMError) as e:
                await call(core, core.keys.credential(ann))
        assert len(asked) == 1 and e.value.kind == "moved" and ann not in core.provider._own
    check(tmp_path, monkeypatch)


# ------------------------------------------------------------------ what others are told
def test_nothing_an_endpoint_says_is_repeated(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    key = "marked+DUMMY/part=0123456789abcd"
    leaks = ["marked%2BDUMMY%2Fpart%3D0123456789abcd", "MARKED+DUMMY", "marked+DUM****abcd", "Acme Payroll", "wrkspc_01ABC", "ann@example.com", key]

    @quiet
    async def check(here):
        core, said = here.core, []
        await here.do("ann", "PUT", "/settings/own-key", {"key": key, "destination": await here.destination()})
        for status in (400, 401, 402, 403, 404, 409, 413, 418, 422, 429, 500, 529):
            here.fake.answers[key] = (status, "fallbacks: " + " ".join(leaks))
            with pytest.raises(LLMError) as e:
                await call(core, core.keys.credential(here.ids["ann"]))
            said.append(str(e.value))
            assert e.value.__cause__ is None and e.value.__context__ is None and str(status) in said[-1], said[-1]
        assert not [w for w in leaks if w in " ".join(said)], said
    check(tmp_path, monkeypatch)
    assert "rejected optional feature" in caplog.text
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("wardroom"))
    assert not [w for w in leaks if w in ours]


def test_the_libraries_are_not_made_to_log_what_people_say(tmp_path, monkeypatch):
    api, core = make_api(tmp_path, monkeypatch)
    status, answer = req(api, "PATCH", "/api/settings", {"endpoint": {"env": {"ANTHROPIC_LOG": "debug"}}})
    assert status == 400 and "log" in answer["error"]
    # And if the service itself was started with it, a shared install does not go along.
    script = ("import logging, os; os.environ['ANTHROPIC_LOG'] = 'debug'\nfrom wardroom.llm import quiet_libraries\nquiet_libraries()\nimport anthropic\n"
              "print([logging.getLogger(n).getEffectiveLevel() for n in ('anthropic', 'anthropic._base_client', 'httpx', 'httpx2', 'httpcore')])")
    out = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
    assert out.stdout.strip() == str([logging.WARNING] * 5), out.stderr


@quiet
async def test_a_shared_install_quiets_them_when_it_starts(here):
    assert logging.getLogger("anthropic").level == logging.getLogger("httpx2").level == logging.WARNING
    quiet_libraries()


# ------------------------------------------------------------------ on disk, and in the settings
@quiet
async def test_somebody_reading_holds_nothing_up_and_it_is_cleared_later(here):
    core = here.core
    await here.save("ann")
    sealed = core.db.conn.execute("SELECT secret FROM main.own_keys").fetchone()[0]
    reader = sqlite3.connect(core.cfg.db_path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM users").fetchone()
    began = time.monotonic()
    core.keys.remove(here.ids["ann"])
    assert time.monotonic() - began < 4 and holds(core.cfg.home, sealed)        # it did not wait the 5 s for the reader
    assert core.db.val("PRAGMA busy_timeout") == 5000
    reader.execute("COMMIT")
    core.runtime._last_watchdog = 0
    core.runtime._periodic()
    assert holds(core.cfg.home, sealed) == []
    reader.close()


@quiet
async def test_a_refused_request_does_not_turn_it_on(here):
    for bad in ({"defaults": {"lead_model": "no-such-model"}}, {"profile": {"verbosity": "x"}}, {"limits": {"estate_size": "x"}}, {"endpoint": {"base_url": "x"}}):
        await here.do("root", "PATCH", "/settings", {"own_key_required": True, **bad}, status=400)
        assert not here.core.keys.required(), bad
    await here.do("root", "PATCH", "/settings", {"own_key_required": True, "defaults": {"lead_effort": "low"}})
    assert here.core.keys.required()


@quiet
async def test_what_was_turned_down_is_remembered_without_the_client(here):
    await here.save("ann")
    core, key = here.core, here.core.keys.credential(here.ids["ann"])
    core.provider._turned_down(key).models["m"] = {"fallbacks"}
    core.provider._own.clear()                                                   # let go of, for others
    assert core.provider._turned_down(key).models == {"m": {"fallbacks"}}
    await here.save("ann", "ann2")
    assert core.provider._turned_down(core.keys.credential(here.ids["ann"])).models == {}
