"""A process that only answers the web (web.py): it says what the worker would say, and what it cannot say itself comes from the worker."""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import replace

import aiohttp
import helpers_postgres
import pytest
import uvicorn
from helpers_lineage import http
from test_owners import ANN, BOB, ROOT, World, fill
from wardroom import web
from wardroom.sessions import SessionStore

pytestmark = pytest.mark.skipif(not (helpers_postgres.URL and helpers_postgres.COPIES), reason="WARDROOM_TEST_POSTGRES says where a server is, and WARDROOM_TEST_COPIES=1 that it is used")
DEAD = "http://127.0.0.1:1"


@pytest.fixture(params=["plain", "encrypted"])
def world(tmp_path, monkeypatch, request):
    monkeypatch.setenv("WARDROOM_ENCRYPTION", "file" if request.param == "encrypted" else "off")
    made = World(tmp_path, monkeypatch)
    assert (made.app.db.seal is not None) == (request.param == "encrypted")
    yield made
    made.loop.run_until_complete(made.app.stoa.close())
    made.loop.close()


@pytest.fixture
def side(world):
    """A web process beside the worker of `world`, whose worker cannot be reached unless a test says where it is."""
    core = world.app
    world.loop.run_until_complete(core.copy.saved())
    made = web.create_web(replace(core.cfg, worker_url=DEAD))
    world.loop.run_until_complete(made.core.start())
    yield made
    if made._session:
        world.loop.run_until_complete(made._session.close())
    world.loop.run_until_complete(made.core.stop())


@asynccontextmanager
async def serving(app):
    """A real server, because what is handed on goes over a real connection."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", access_log=False, lifespan="off", timeout_graceful_shutdown=1))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        await task


def test_every_page_it_answers_is_a_route_that_reads(world):
    assert {("GET", p) for p in web.HERE} <= set(world.declared)


def test_it_says_what_the_worker_says(world, side):
    """To everybody, about their own records and about somebody else's."""
    said = 0
    for path in web.HERE:
        for who in (ANN, BOB, ROOT):
            for ids in world.ids.values():
                at = fill(path, {**ids, "role": "engineer", "post_id": "m:" + ids["message_id"]})
                status, answer = world.ask(who, "GET", at)
                got = world.loop.run_until_complete(http(side, "GET", at))
                assert (got[0], json.dumps(got[1])) == (status, answer), (who, at)
                said += status == 200
    assert said > 100


def test_what_somebody_changes_is_there_when_they_are_told(world, side):
    async def go():
        async with serving(world.api) as at:
            side.worker = web.URL(at)
            for i in range(20):
                status, made = await http(side, "POST", "/api/threads", {"title": f"New {i}"})
                assert status == 200
                side.worker = web.URL(DEAD)               # so that this can only come from here
                status, found = await http(side, "GET", f"/api/threads/{made['id']}")
                assert status == 200 and found["title"] == f"New {i}"
                side.worker = web.URL(at)
            status, wrong = await http(side, "PATCH", "/api/threads/th_nowhere", {"title": "x"})
            assert status == 404 and "not found" in wrong["error"]
    world.loop.run_until_complete(go())


def test_out_of_touch_with_the_server_the_worker_is_asked(world, side):
    async def go():
        assert (await http(side, "GET", "/api/threads"))[0] == 200
        side.core.follower.stop()
        side.core.follower.seen = time.monotonic() - web.STALE - 1
        status, said = await http(side, "GET", "/api/threads")
        assert status == 503 and "starting again" in said["error"]
        async with serving(world.api) as at:
            side.worker = web.URL(at)
            assert (await http(side, "GET", "/api/threads"))[0] == 200
    world.loop.run_until_complete(go())


def test_a_live_stream_is_passed_on_and_ends_with_the_browser(world, side):
    async def go():
        async with serving(world.api) as at:
            side.worker = web.URL(at)
            async with serving(side) as here, aiohttp.ClientSession() as browser:
                async with browser.get(f"{here}/api/events", headers={"Host": "localhost:7700"}) as stream:
                    assert (await stream.content.readline()).startswith(b": connected")
                    assert len(world.app.events.subs) == 1
                    world.app.events.emit("agent.delta", {"text": "zebra"}, thread_id=world.ids["ann"]["thread_id"])
                    lines = [await asyncio.wait_for(stream.content.readline(), 5) for _ in range(3)]
                    assert any(b"zebra" in line for line in lines)
                until = time.monotonic() + 10
                while world.app.events.subs and time.monotonic() < until:
                    await asyncio.sleep(0.05)
                assert not world.app.events.subs
    world.loop.run_until_complete(go())


def test_it_cannot_write(side):
    with pytest.raises(Exception, match="readonly|read-only|query_only"):
        side.core.db.set_setting("x", 1)
    with pytest.raises(RuntimeError, match="only answers the web"):
        side.core.runtime.poke()


def test_sessions_are_read_here_and_written_by_the_worker(world, side):
    clock = [time.time()]
    writes, reads = SessionStore(world.app.db.conn, lambda: clock[0]), side.core.sessions
    reads.clock = lambda: clock[0]

    def reach():
        async def go():
            await world.app.copy.saved()
            await side.core.follower.reached(world.app.copy.saver.batch)
        world.loop.run_until_complete(go())
    user, session = writes.sign_in("https://idp.example", "s1", name="Ann")
    reach()
    assert reads.check(session).id == user.id and not reads.to_note
    clock[0] += 90
    assert reads.check(session, touch=False).id == user.id and not reads.to_note
    assert reads.check(session).id == user.id and reads.to_note          # so this request goes to the worker, which notes the use
    writes.set_status(user.id, "disabled")
    reach()
    assert reads.check(session) is None
    other, session = writes.sign_in("https://idp.example", "s2")
    reach()
    clock[0] += 25 * 3600
    assert reads.check(session) is None                                   # over, and nothing is written about that here


def test_two_do_not_share_a_folder(world, side):
    with pytest.raises(web.DatabaseError, match="Another web process"):
        web.create_web(replace(world.app.cfg, worker_url=DEAD))


def test_a_destroyed_key_is_not_kept_here(world, side):
    """Nor is anything of the thread's that was read before."""
    if not world.app.db.seal:
        pytest.skip("nothing is encrypted")
    ring, thread = side.core.db.seal.ring, world.ids["ann"]["thread_id"]

    async def go():
        assert (await http(side, "GET", f"/api/threads/{thread}/messages"))[0] == 200
        of_it = {r["key_id"] for r in ring.store.data_keys("ann", "thread", thread)}
        held = lambda: {k for _, keys in ring._found.values() for k in keys.by_id}
        assert of_it and of_it <= held()
        await world.app.delete_thread(thread)
        await world.app.copy.saved()
        await side.core.follower.reached(world.app.copy.saver.batch)
        await asyncio.sleep(0)
        assert not of_it & held() and not ring.store.data_keys("ann", "thread", thread)
        assert (await http(side, "GET", f"/api/threads/{thread}/messages"))[0] == 404
        assert (await http(side, "GET", "/api/threads"))[0] == 200              # what is left can still be read
    world.loop.run_until_complete(go())


def test_the_settings_have_to_be_the_workers(world):
    world.loop.run_until_complete(world.app.copy.saved())
    from wardroom.sealing import Encryption
    other = None if world.app.cfg.encryption else Encryption("file")
    with pytest.raises(web.DatabaseError, match="the same settings as the worker"):
        web.create_web(replace(world.app.cfg, worker_url=DEAD, encryption=other))
