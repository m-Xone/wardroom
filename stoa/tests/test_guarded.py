"""An install that several people share, as far as it is Stoa's: what an app may use, when it stops, and what is kept of before.
Who gets in is tested together with Wardroom, which decides it: core/tests/test_hosting.py."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer

from helpers import ADMIN, SERVICE, STATIC, FakeDocker, FakeResolver, Harness, running
from stoa import gate, walls
from stoa.apps import size_of
from stoa.config import Config, ConfigError
from stoa.docker import DockerError, run_args
from stoa.gate import here
from stoa.proxy import DockerResolver, Target, Upstream
from stoa.server import GATE, MONITOR, STORE
from stoa.state import DEFAULT_LIMITS as LIMITS, Store
from test_docker import SPEC, fake, recorded

APP = "app-0123456789"
HOST = f"{APP}.apps.example.net"
COOKIE = {"Cookie": "__Host-wardroom-app=" + "v" * 43, "Accept": "text/html"}
GUARDED = {"guarded": True, "apps_url": "https://apps.example.net", "wardroom_url": "https://wardroom.example", "gate_fresh": 0.05}


async def yes(path: str, body: dict[str, str]) -> tuple[int, dict[str, Any]]:
    return 200, {"ok": True}


def guarded(home: Path, **more: Any):
    return running(home, **{"ask": yes, **GUARDED, **more})


async def tick(stoa: Harness, times: int = 6) -> None:
    for _ in range(times):
        await stoa.app[MONITOR].tick()


async def waking(stoa: Harness) -> None:
    """Until what a visit began has ended, however slow the machine. A visit during it begins nothing (its page tries again by itself)."""
    await asyncio.gather(*list(stoa.app[MONITOR]._manager._waking.values()))


async def test_an_app_gets_its_share_and_no_more(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        assert await stoa.api("PUT", "/api/limits", json={**LIMITS, "memory_mb": 300, "disk_mb": 100, "idle_minutes": 5}) == (200, {**LIMITS, "memory_mb": 300, "disk_mb": 100, "idle_minutes": 5})
        status, app = await stoa.deploy(APP, SERVICE)
        assert (status, app["url"], app["limits"]["memory_mb"]) == (200, f"https://{HOST}/", 300)
        args = " ".join(run_args(stoa.docker.specs[f"stoa-app-{APP}"]))
        assert "--memory 300m --memory-swap 300m --cpus 1 --log-driver json-file --log-opt max-size=10m" in args and "2g" not in args
        for bad in ({}, {**LIMITS, "memory_mb": 1}, {**LIMITS, "disk_mb": True}, {**LIMITS, "idle_minutes": -1}, {**LIMITS, "max_running": "2"}):
            assert (await stoa.api("PUT", "/api/limits", json=bad))[0] == 400
        assert Store.load(stoa.config.state_path).limits["disk_mb"] == 100
    assert "--memory 2g --cpus 2" in " ".join(run_args(SPEC))  # one user's own machine is theirs to fill


async def test_an_app_nobody_uses_sleeps_and_the_next_visit_wakes_it(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        await stoa.deploy(APP, SERVICE)
        await stoa.deploy("app-aaaaaaaaaa", STATIC)
        record = stoa.app[STORE].apps[APP]
        await tick(stoa)
        assert record["status"] == "running"
        record["used_at"] = time.time() - 241 * 60
        await tick(stoa)
        assert (record["status"], record["asleep"], record["desired"]) == ("asleep", True, "running")
        assert not stoa.docker.containers[f"stoa-app-{APP}"].running and stoa.app[STORE].apps["app-aaaaaaaaaa"]["status"] == "running"
        await tick(stoa)  # it is left alone
        assert record["status"] == "asleep"
        runs = len([c for c in stoa.docker.calls if c[0] == "run"])
        for status, _, body in await asyncio.gather(*(stoa.get(HOST, headers=COOKIE) for _ in range(5))):
            assert status == 503 and b"This app is starting" in body and APP.encode() not in body
        await waking(stoa)
        assert len([c for c in stoa.docker.calls if c[0] == "run"]) == runs + 1 and not record["asleep"]
        await tick(stoa)
        assert record["status"] == "running" and time.time() - record["used_at"] < 5
        await stoa.api("PUT", "/api/limits", json={**LIMITS, "idle_minutes": 0})
        record["used_at"] = 1.0
        await tick(stoa)
        assert record["status"] == "running"  # 0: never
    async with guarded(tmp_path) as stoa:  # asleep over a restart, too
        await stoa.api("POST", f"/api/apps/{APP}/sleep")
    docker = FakeDocker()
    async with guarded(tmp_path, docker=docker) as stoa:
        await tick(stoa)
        assert docker.containers == {} and stoa.app[STORE].apps[APP]["asleep"]


async def test_an_app_that_fills_the_disk_is_stopped(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        await stoa.api("PUT", "/api/limits", json={**LIMITS, "disk_mb": 50, "idle_minutes": 0})
        assert (await stoa.deploy(APP, SERVICE))[0] == 200
        stoa.app[STORE].limits["disk_mb"] = 1  # below what may be set, so that no disk is really filled
        record, data = stoa.app[STORE].apps[APP], stoa.config.data_dir(APP)
        (data / "big").write_bytes(b"x" * 1_200_000)
        await tick(stoa)
        assert record["status"] == "running"  # it was only just started, and may be about to delete something
        stoa.app[MONITOR]._manager._launched[APP] -= 601
        await tick(stoa)
        assert record["status"] == "stopped" and "may use 1 MB" in record["status_detail"]
        shown = (await stoa.api("GET", f"/api/apps/{APP}"))[1]["usage"]
        assert 1_200_000 <= shown["disk_bytes"] < 1_300_000
        status, _, body = await stoa.get(HOST, headers=COOKIE)
        assert status == 503 and b"MB" not in body  # visitors are not told how it is run
        assert (await stoa.api("POST", f"/api/apps/{APP}/start"))[0] == 200
        stoa.docker.uses[f"stoa-app-{APP}"] = (1, 0.0, 1_000_000)  # written in the container itself, beside the volumes
        await tick(stoa)
        assert record["status"] == "stopped"  # twice as much is not waited for
        assert (await stoa.api("POST", f"/api/apps/{APP}/start"))[0] == 200  # that part went with the old container
        assert (await stoa.deploy(APP, STATIC))[0] == 413


async def test_no_way_to_start_an_app_goes_past_its_disk_limit(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        for _ in range(2):
            await stoa.deploy(APP, SERVICE)
        manager, record = stoa.app[MONITOR]._manager, stoa.app[STORE].apps[APP]
        await stoa.api("POST", f"/api/apps/{APP}/stop")
        manager.usage[APP] = {"disk_bytes": 9 * 2**30, "kept_bytes": 9 * 2**30}
        runs = len(stoa.docker.calls)
        for path, body in (("start", {}), ("restart", {}), ("rollback", {"release": 1})):
            status, said = await stoa.api("POST", f"/api/apps/{APP}/{path}", json=body)
            assert status == 409 and "far more disk" in said["error"], path
        assert (record["release"], record["desired"]) == (2, "stopped")
        record.update(desired="running", asleep=True, status="asleep")
        await stoa.get(HOST, headers=COOKIE)
        await waking(stoa)
        assert record["asleep"] and "far more disk" in record["status_detail"]
        record["asleep"] = False
        stoa.docker.containers.clear()
        await stoa.app[MONITOR].reconcile()  # as after the engine lost it
        assert record["asleep"] and not [c for c in stoa.docker.calls[runs:] if c[0] == "run"]


async def test_a_release_has_to_fit_and_older_ones_make_way(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        await stoa.api("PUT", "/api/limits", json={**LIMITS, "disk_mb": 50, "idle_minutes": 0})
        half = {"index.html": b"\x00" * 20_000_000}
        for _ in range(3):
            said = await stoa.deploy(APP, STATIC, half)
            assert said[0] == 200 and said[1].get("status") == "running", said
        kept = [r["n"] for r in (await stoa.api("GET", f"/api/apps/{APP}"))[1]["releases"]]
        assert kept == [3, 2] and sorted(p.name for p in stoa.config.release_dir(APP, 1).parent.iterdir()) == ["2", "3"]
        assert (await stoa.deploy(APP, STATIC, {"index.html": b"\x00" * 45_000_000}))[0] == 413
        assert (await stoa.api("GET", f"/api/apps/{APP}"))[1]["release"] == 3
        assert (await stoa.deploy("app-aaaaaaaaaa", STATIC, {"index.html": b"\x00" * 60_000_000}))[0] in (400, 413)


def test_size_of_counts_small_files_and_gives_up(tmp_path: Path) -> None:
    for n in range(50):
        (tmp_path / str(n)).write_text("x")
    if os.name == "posix":
        (tmp_path / "loop").symlink_to(tmp_path)
    assert size_of(tmp_path, 10**9) == (51 if os.name == "posix" else 50) * 4096 and size_of(tmp_path, 10_000) < 20_000 and size_of(tmp_path / "none", 10) == 0


@pytest.mark.skipif(os.name != "posix" or not os.getuid(), reason="needs folders that can be locked")
async def test_a_locked_folder_hides_nothing_and_is_deleted_too(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        await stoa.deploy(APP, SERVICE)
        locked = stoa.config.data_dir(APP) / "a" / "b"
        locked.mkdir(parents=True)
        (locked / "secret").write_text("x")
        locked.chmod(0)
        await tick(stoa)
        assert stoa.app[STORE].apps[APP]["status"] == "stopped"
        assert (await stoa.api("DELETE", f"/api/apps/{APP}"))[0] == 200
        assert not stoa.config.app_dir(APP).exists() and list(stoa.config.tmp_dir.iterdir()) == []


async def test_services_need_a_host_where_the_gate_is_the_only_way(tmp_path: Path) -> None:
    async with guarded(tmp_path / "a", publish=True) as stoa:
        status, body = await stoa.deploy(APP, SERVICE)
        assert status == 501 and "need a Linux host" in body["error"] and stoa.docker.calls == []
        assert (await stoa.deploy(APP, STATIC))[0] == 200 and "need a Linux host" in (await stoa.api("GET", "/api/health"))[1]["services"]
        assert (await stoa.api("POST", "/api/previews", json={"container": "wardroom-sbx-a", "port": 1}))[0] == 501


@pytest.mark.parametrize(
    ("answers", "says"),
    [
        ({"192.0.2.87": "silent"}, "are not in force"),  # no firewall: nobody is at any of the addresses
        ({"10.87.16.1:22": "refused"}, "10.87.16.1:22"),  # the host answers
        ({"10.87.16.1:9": "open"}, "10.87.16.1:9"),
        ({"169.254.169.254:80": "open"}, "169.254.169.254:80"),
        ({"192.168.255.254": "answered 113"}, "192.168.255.254"),  # "no route" is said by somebody it got through to
        ("connected", "reach each other"),
        ("none", "There is no network"),
    ],
)
async def test_services_start_only_behind_the_firewall(tmp_path: Path, answers: Any, says: str) -> None:
    docker = FakeDocker()
    if answers == "connected":
        docker.connected.add("stoa-apps")
    elif answers == "none":
        docker.networks.clear()
    else:
        docker.answers = answers
    async with guarded(tmp_path, docker=docker) as stoa:
        status, body = await stoa.deploy(APP, SERVICE)
        assert status == 503 and says in body["error"] and "ops/firewall.sh" in body["error"] and docker.containers == {}
        assert says in (await stoa.api("GET", "/api/health"))[1]["services"]
        assert (await stoa.deploy(APP, STATIC))[0] == 200
        docker.answers, docker.networks, docker.connected = {}, {"stoa-apps"}, set()
        stoa.app[MONITOR]._manager.walls._found = None  # as after a while
        assert (await stoa.deploy(APP, SERVICE))[1]["status"] == "running" and (await stoa.api("GET", "/api/health"))[1]["services"] == ""


async def test_apps_stop_when_the_firewall_goes_and_come_back_with_it(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        await stoa.deploy(APP, SERVICE)
        await stoa.deploy("app-aaaaaaaaaa", SERVICE)
        assert stoa.docker.trials == 1  # what was found is used for a while
        walls, record = stoa.app[MONITOR]._manager.walls, stoa.app[STORE].apps[APP]
        for failure, status in ((DockerError("the engine is busy"), "running"), (None, "asleep")):  # not to know is no reason to stop anybody's app
            async def tried(*_: Any, failure: Any = failure) -> str:
                raise failure
            real = stoa.docker.try_out
            if failure:
                stoa.docker.try_out = tried
            stoa.docker.answers = {"10.87.16.1:22": "open"}
            walls._found = None
            await tick(stoa)
            assert record["status"] == status
            stoa.docker.try_out = real
        assert "10.87.16.1:22" in record["status_detail"] and not [c for c in stoa.docker.containers.values() if c.running]
        for _ in range(2):
            assert b"cannot be started now" in (await stoa.get(HOST, headers=COOKIE))[2]
            await waking(stoa)
        assert record["asleep"] and not [c for c in stoa.docker.containers.values() if c.running]
        stoa.docker.answers = {}
        walls._found = None
        await stoa.get(HOST, headers=COOKIE)
        await waking(stoa)
        await tick(stoa)
        assert record["status"] == "running" and record["status_detail"] == ""


async def test_the_trial_runs_where_the_apps_are(tmp_path: Path) -> None:
    network = {"Options": {"com.docker.network.bridge.enable_icc": "false"}, "EnableIPv6": False, "IPAM": {"Config": [{"Subnet": "10.87.16.0/20", "Gateway": "10.87.16.1"}]}}
    docker, record = fake(tmp_path, {"network inspect": {"stdout": json.dumps(network)}, "run": {"stdout": "{}\r\r\n"}})  # as a Windows host may hand it on
    found = await docker.network("stoa-apps")
    assert found and (found.apart, found.ipv6, found.gateway, found.last(1)) == (True, False, "10.87.16.1", "10.87.31.254") and len(found.addresses()) > 4000
    assert await docker.try_out("stoa-apps", "10.87.31.254", "runsc", "image", "code", "[]") == "{}\n"
    assert recorded(record)[-1] == ["run", "--rm", "--name", "stoa-walls", "--runtime", "runsc", "--network", "stoa-apps", "--ip", "10.87.31.254", "--cap-drop", "ALL", "--security-opt",
                                    "no-new-privileges", "--pids-limit", "64", "--memory", "256m", "--read-only", "image", "python3", "-c", "code", "[]"]  # fmt: skip
    for change in ({"Options": {}}, {"Options": {"com.docker.network.bridge.enable_icc": "true"}}, {"Options": None}):
        docker, _ = fake(tmp_path, {"network inspect": {"stdout": json.dumps({**network, **change})}})
        assert (await docker.network("stoa-apps")).apart is False
    docker, record = fake(tmp_path, {"network inspect": {"stderr": "Error: No such network: stoa-apps\n", "code": 1}})
    assert await docker.network("stoa-apps") is None  # and it is not made here, where nothing would shut it off


def test_what_the_trial_says_of_an_address() -> None:
    """The code that runs in the container, here: one that is open, and one that refuses."""
    with socket.socket() as open_one, socket.socket() as closed:
        for s in (open_one, closed):
            s.bind(("127.0.0.1", 0))
        open_one.listen()
        ports = [open_one.getsockname()[1], closed.getsockname()[1]]
        closed.close()
        done = subprocess.run([sys.executable, "-c", walls.SCRIPT, json.dumps([["127.0.0.1", p] for p in ports])], capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(done.stdout) == {f"127.0.0.1:{ports[0]}": "open", f"127.0.0.1:{ports[1]}": "refused"}


def test_the_firewall_makes_the_networks_first_and_has_the_address_the_trial_looks_for() -> None:
    script = (Path(__file__).resolve().parents[2] / "ops" / "firewall.sh").read_text(encoding="utf-8")
    drops, mark, back = (script.index(t) for t in ('-d "$dst" -j DROP', f"-A WARDROOM-EGRESS -d {walls.MARK[0]} -p tcp --dport {walls.MARK[1]} -j REJECT", "-A WARDROOM-EGRESS -j RETURN"))
    assert drops < mark < back and script.index("\nmake_net stoa-apps") < script.index("\nfor net in")
    provision = (Path(__file__).resolve().parents[2] / "ops" / "provision.sh").read_text(encoding="utf-8")
    assert re.findall(r"^make_net (.*)$", script, re.M) == re.findall(r"^ensure_net (.*)$", provision, re.M)


# ---- the machine, and the addresses on it
async def test_only_so_many_run_at_a_time_and_unused_ones_make_way(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        await stoa.api("PUT", "/api/limits", json={**LIMITS, "max_running": 2})
        names = ["app-aaaaaaaaaa", "app-bbbbbbbbbb", "app-cccccccccc"]
        apps = stoa.app[STORE].apps
        for name in names[:2]:
            assert (await stoa.deploy(name, SERVICE))[1]["status"] == "running"
        body = (await stoa.deploy(names[2], SERVICE))[1]
        assert body["status"] == "failed" and "somebody is using each" in body["status_detail"] and apps[names[0]]["status"] == "running"
        assert (await stoa.api("POST", f"/api/apps/{names[2]}/start"))[0] == 503
        apps[names[0]]["used_at"] -= 400
        assert (await stoa.api("POST", f"/api/apps/{names[2]}/start"))[1]["status"] == "starting"
        assert [apps[n]["asleep"] for n in names] == [True, False, False]
        apps[names[1]]["used_at"] = apps[names[2]]["used_at"] = 1.0  # two at once, for two places
        await asyncio.gather(*(stoa.api("POST", f"/api/apps/{n}/start") for n in names))
        assert len([c for c in stoa.docker.containers.values() if c.running]) <= 2


async def test_an_app_keeps_its_address_and_nobody_else_gets_it(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        names = [f"app-{c * 10}" for c in "abc"]
        for name in names[:2]:
            await stoa.deploy(name, SERVICE)
        first = {n: stoa.docker.specs[f"stoa-app-{n}"].address for n in names[:2]}
        assert len(set(first.values())) == 2 and f"--ip {first[names[0]]}" in " ".join(run_args(stoa.docker.specs[f"stoa-app-{names[0]}"]))
        await stoa.api("POST", f"/api/apps/{names[0]}/stop")
        await stoa.api("DELETE", f"/api/apps/{names[1]}")
        await stoa.deploy(names[2], SERVICE)
        assert stoa.docker.specs[f"stoa-app-{names[2]}"].address not in first.values()  # neither of one that rests nor of one just deleted
        await stoa.api("POST", f"/api/apps/{names[0]}/start")
        assert stoa.docker.specs[f"stoa-app-{names[0]}"].address == first[names[0]]
    async with guarded(tmp_path, docker=stoa.docker) as stoa:
        await stoa.deploy("app-dddddddddd", SERVICE)
        assert len({a["address"] for a in stoa.app[STORE].apps.values()}) == 3


async def test_where_a_sandbox_is_is_asked_again_after_a_second(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        await stoa.deploy(APP, SERVICE)
        docker, asked = stoa.docker, []
        real = docker.inspect

        async def inspect(*names: str) -> Any:
            asked.extend(names)
            await asyncio.sleep(0.01)
            return await real(*names)
        docker.inspect = inspect
        resolver = DockerResolver(docker, sandbox_ttl=0.05)
        app, box = Target(f"stoa-app-{APP}", 3000, "stoa-apps"), Target(f"stoa-app-{APP}", 3000)
        await asyncio.gather(*(resolver.resolve(app) for _ in range(20)))
        assert len(asked) == 1  # once for all that wait
        await resolver.resolve(box)
        await asyncio.sleep(0.06)
        await resolver.resolve(app)
        assert len(asked) == 2
        await resolver.resolve(box)
        assert len(asked) == 3


# ---- what an app or a visitor can make Stoa hold
@contextlib.asynccontextmanager
async def hostile(tmp_path: Path, answer: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]], **more: Any) -> AsyncIterator[Harness]:
    """An app that is not a web server but whatever it likes."""
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            await answer(reader, writer)
        writer.close()
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    resolver = FakeResolver({f"stoa-app-{APP}": Upstream("127.0.0.1", server.sockets[0].getsockname()[1])})
    async with guarded(tmp_path, resolver=resolver, **more) as stoa:
        await stoa.deploy(APP, SERVICE)
        yield stoa
    server.close()


def peak() -> int:
    unit = 1 if sys.platform == "darwin" else 1024
    return __import__("resource").getrusage(__import__("resource").RUSAGE_SELF).ru_maxrss * unit


async def accept_socket(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bytes:
    head = await reader.readuntil(b"\r\n\r\n")
    key = re.search(rb"(?i)sec-websocket-key: (\S+)", head)[1]
    accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
    writer.write(b"HTTP/1.1 101 S\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
    return head


def dial(stoa: Harness, **more: Any) -> Any:
    return stoa.client.session.ws_connect(stoa.url("/ws"), headers={"Host": HOST, "Origin": f"https://{HOST}", "Cookie": COOKIE["Cookie"]}, max_msg_size=0, **more)


@pytest.mark.skipif(sys.platform == "win32", reason="measures memory as Unix counts it")
async def test_a_message_without_end_is_not_kept(tmp_path: Path) -> None:
    sent = [0]

    async def endless(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        assert b"xtensions" not in await accept_socket(reader, writer)  # what is short on the way could be long in memory
        writer.write(b"\x82\x7f" + (1 << 40).to_bytes(8, "big"))
        for _ in range(300):
            writer.write(b"\0" * 1_000_000)
            await writer.drain()
            sent[0] += 1
    async with hostile(tmp_path, endless) as stoa:
        before = peak()
        ws = await dial(stoa)
        assert (await asyncio.wait_for(ws.receive(), 20)).type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR)
        assert sent[0] < 50 and peak() - before < 60_000_000


async def test_messages_have_a_limit_both_ways_and_are_not_compressed(tmp_path: Path) -> None:
    got: list[int] = []

    async def app(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=0)
        await ws.prepare(request)
        async for message in ws:
            got.append(len(message.data))
            await ws.send_bytes(b"x" * int(message.data[:9]))
        return ws
    upstream = web.Application()
    upstream.router.add_get("/ws", app)
    server = TestServer(upstream)
    await server.start_server()
    resolver = FakeResolver({f"stoa-app-{APP}": Upstream("127.0.0.1", server.port)})
    async with guarded(tmp_path, resolver=resolver) as stoa:
        await stoa.deploy(APP, SERVICE)
        ws = await dial(stoa, compress=15)
        assert not ws.compress
        await ws.send_str("001000000")
        assert len((await ws.receive()).data) == 1_000_000
        await ws.send_str("002000000")
        assert (await ws.receive()).type is WSMsgType.CLOSE
        ws = await dial(stoa)
        with contextlib.suppress(ConnectionError):
            await ws.send_str("000000001" + "y" * 2_000_000)
        assert (await ws.receive()).type in (WSMsgType.CLOSE, WSMsgType.CLOSED) and max(got) < 100
    await server.close()


async def test_headers_without_end_are_not_kept(tmp_path: Path) -> None:
    sent = [0]

    async def endless(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\n")
        for n in range(20_000):
            writer.write(b"X-%d: " % n + b"a" * 4000 + b"\r\n")
            await writer.drain()
            sent[0] += 1
    async with hostile(tmp_path, endless) as stoa:
        assert (await asyncio.wait_for(stoa.get(HOST, headers=COOKIE), 20))[0] == 502 and sent[0] < 5000


async def test_only_so_much_is_open_for_a_visitor_and_an_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "MAX_OPEN", {**gate.MAX_OPEN, "visit": (6, 2), "app": (9, 3), "all": (100, 50)})

    async def hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if b"/ws" in (await reader.readuntil(b"\r\n\r\n"))[:20]:
            writer.close()
            return
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nx")
        await reader.read()
    async with hostile(tmp_path, hold) as stoa:
        async def get(token: str) -> Any:
            return await stoa.client.session.get(stoa.url("/"), headers={"Host": HOST, "Cookie": f"__Host-wardroom-app={token * 43}"})
        held = [await get("a") for _ in range(6)]
        refused = await get("a")
        assert [r.status for r in held] == [200] * 6 and refused.status == 503 and refused.headers.get("Connection") == "close"  # and holds no file
        held += [await get("b") for _ in range(3)]
        assert held[-1].status == 200 and (await get("b")).status == 503
        for r in held:
            r.close()
        for _ in range(100):  # the places are free again once the gate has noticed
            after = await get("a")
            if after.status == 200:
                break
            after.close()
            await asyncio.sleep(0.05)
        assert after.status == 200
        after.close()
        for _ in range(100):
            if not stoa.app[GATE]._open:
                break
            await asyncio.sleep(0.02)
        assert not stoa.app[GATE]._open  # nothing is counted for ever


def test_the_limits_go_by_the_files_there_are() -> None:
    assert gate.most_open(0) == gate.MAX_OPEN == gate.most_open(65_536) and gate.MAX_OPEN["app"][0] == 150
    for files in (300, 1024, 4096, 10_240):
        most = {kind: n for kind, (n, _) in gate.most_open(files).items()}
        assert 2 * most["all"] <= max(12, files - gate.RESERVE) and most["app"] * 3 <= most["all"] and most["owner"] * 2 <= most["all"] and max(most["visit"], most["visitor"]) * 3 <= most["all"]
    assert gate.most_open(1024)["app"][0] == 102


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such limit")
def test_as_many_files_as_the_system_allows() -> None:
    code = ("import resource, sys; hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]; top = 2000 if hard == resource.RLIM_INFINITY else min(hard, 2000);"
            "resource.setrlimit(resource.RLIMIT_NOFILE, (300, top)); from stoa.gate import open_files; print(open_files() == top, resource.getrlimit(resource.RLIMIT_NOFILE)[0] == top)")
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30, check=True)
    assert done.stdout.split() == ["True", "True"]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such limit")
async def test_one_app_does_not_use_up_the_files_of_all(tmp_path: Path) -> None:
    """Six hundred requests of one app stay open, against a Stoa of its own that may have 1024 files open. It refuses what it cannot serve
    rather than fail on the way; another app answers, and the engine's program can still be run."""
    flood = f"""
import asyncio, aiohttp, json, resource, sys
hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
resource.setrlimit(resource.RLIMIT_NOFILE, (2000 if hard == resource.RLIM_INFINITY else min(hard, 2000), hard))
async def main():
    said = {{}}
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0)) as c:
        async def one(i):
            try:
                r = await asyncio.wait_for(c.get(sys.argv[1], headers={{"Host": "{HOST}", "Cookie": "__Host-wardroom-app=" + chr(97 + i // 60) * 43}}), 30)
                said[str(r.status)] = said.get(str(r.status), 0) + 1
            except Exception as e:
                said[type(e).__name__] = said.get(type(e).__name__, 0) + 1
        await asyncio.gather(*(one(i) for i in range(600)))
        print(json.dumps(said), flush=True)
        await asyncio.sleep(60)
asyncio.run(main())
"""
    server = """
import asyncio, resource
async def serve(r, w):
    head = await r.readuntil(b"\\r\\n\\r\\n")
    w.write(b"HTTP/1.1 200 OK\\r\\nContent-Length: 9\\r\\n\\r\\n" + (b"all of it" if b"/short" in head[:20] else b"x"))
    await r.read()
async def main():
    s = await asyncio.start_server(serve, "127.0.0.1", 0, backlog=1000)
    print(s.sockets[0].getsockname()[1], flush=True)
    await s.serve_forever()
hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
resource.setrlimit(resource.RLIMIT_NOFILE, (min(hard, 4096) if hard != resource.RLIM_INFINITY else 4096, hard))
asyncio.run(main())
"""
    stoa = f"""
import asyncio, json, os, resource, subprocess, sys
from pathlib import Path
hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
most = 1024 if hard == resource.RLIM_INFINITY else min(1024, hard)
resource.setrlimit(resource.RLIMIT_NOFILE, (most, most))  # as on many systems, and it cannot be raised
sys.path[:0] = [{str(Path(__file__).resolve().parent)!r}, {str(Path(__file__).resolve().parents[1])!r}]
from test_guarded import APP, COOKIE, SERVICE, FakeResolver, Upstream, guarded
from stoa.gate import files_open
from stoa.server import GATE
async def main():
    port, other = int(sys.argv[1]), "app-bbbbbbbbbb"
    async with guarded(Path(sys.argv[2]), resolver=FakeResolver({{f"stoa-app-{{n}}": Upstream("127.0.0.1", port) for n in (APP, other)}})) as stoa:
        for name in (APP, other):
            await stoa.deploy(name, SERVICE)
        print(json.dumps({{"url": str(stoa.url("/")), "most": stoa.app[GATE].most, "files": most}}), flush=True)
        await asyncio.get_running_loop().run_in_executor(None, sys.stdin.readline)
        status, _, body = await asyncio.wait_for(stoa.get(f"{{other}}.apps.example.net", "/short", headers=COOKIE), 10)
        child = await asyncio.create_subprocess_exec(sys.executable, "-c", "print(1)", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        ran = (await child.communicate())[0].decode().strip()
        print(json.dumps({{"other": [status, body.decode()], "ran": ran, "open": files_open()}}), flush=True)
        os._exit(0)  # without waiting for what is open
asyncio.run(main())
"""
    processes: list[asyncio.subprocess.Process] = []

    async def start(code: str, *args: str, **kw: Any) -> asyncio.subprocess.Process:
        processes.append(await asyncio.create_subprocess_exec(sys.executable, "-c", code, *args, stdout=subprocess.PIPE, **kw))
        return processes[-1]

    async def line(process: asyncio.subprocess.Process) -> Any:
        return json.loads(await asyncio.wait_for(process.stdout.readline(), 60))
    try:
        app = await start(server)
        host = await start(stoa, str(await line(app)), str(tmp_path), stdin=subprocess.PIPE)
        there = await line(host)
        said = await line(await start(flood, there["url"]))
        host.stdin.write(b"go on\n")
        await host.stdin.drain()
        after = await line(host)
    finally:  # nothing is left to wait for what is open
        for process in processes:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    one_app = there["most"]["app"][0]
    assert one_app <= gate.most_open(there["files"])["app"][0], there                       # what is open already is not counted as free
    # no more than one app may have get through; nothing fails on the way to the app (502) or waits for nothing; the rest is told so
    assert 0 < said.pop("200") <= one_app and said.pop("503") > 0 and set(said) <= {"ClientOSError", "ServerDisconnectedError"}, said
    assert after["other"] == [200, "all of it"] and after["ran"] == "1" and after["open"] < there["files"], after


async def test_a_visitor_can_send_bytes_that_are_no_text(tmp_path: Path) -> None:
    seen: list[bytes] = []

    async def note(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
    async with hostile(tmp_path, note) as stoa:
        reader, writer = await asyncio.open_connection("127.0.0.1", stoa.client.server.port)
        writer.write(f"GET / HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\nCookie: {COOKIE['Cookie']}\r\nX-Odd: a".encode() + b"\xff\xfe\r\nX-Fine: b\r\n\r\n")
        assert b" 200 " in (await asyncio.wait_for(reader.read(), 5)).split(b"\r\n")[0]
        writer.close()
        assert b"X-Fine: b" in seen[0] and b"X-Odd" not in seen[0]


# ---- the two services and who else is on the machine
async def test_the_api_is_not_for_what_came_through_a_proxy(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        for name in ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP", "Via"):
            for path in ("/api/health", "/api/apps"):
                assert (await stoa.api("GET", path, headers={name: "x"}))[0] == 404
        assert (await stoa.api("GET", "/api/apps"))[0] == 200
    async with running(tmp_path / "local") as stoa:
        assert (await stoa.api("GET", "/api/apps", headers={"X-Forwarded-For": "x"}))[0] == 200


async def test_a_program_that_took_wardrooms_place_learns_nothing_and_lets_nobody_in(tmp_path: Path) -> None:
    heard: list[Any] = []

    async def impostor(request: web.Request) -> web.Response:
        heard.append((str(request.headers), await request.text()))
        said = b'{"ok": true, "visit": "' + b"w" * 43 + b'", "to": "/"}'
        return web.Response(body=said, headers={"X-Gate-Sign": gate.sign(b"a guess", "answer", request.headers["X-Gate-Nonce"], f"{request.path} 200", said)})
    other = web.Application()
    other.router.add_route("*", "/{tail:.*}", impostor)
    server = TestServer(other)
    await server.start_server()
    async with guarded(tmp_path, ask=None, core_url=f"http://127.0.0.1:{server.port}") as stoa:
        await stoa.deploy(APP, STATIC, {"index.html": "inside"})
        status, _, body = await stoa.get(HOST, headers=COOKIE)
        assert status == 503 and b"inside" not in body and len(heard) == 1
        key = stoa.config.gate_key_path.read_text()
        assert stoa.token != key and not [s for s in (stoa.token, key, "v" * 43) if s in str(heard)]
        assert (await stoa.client.session.get(stoa.url("/api/apps"), headers={"Host": ADMIN, "X-Stoa-Guarded": "1", "Authorization": f"Bearer {key}"})).status == 401
        if os.name == "posix":
            assert stoa.config.gate_key_path.stat().st_mode & 0o777 == 0o600
    await server.close()


async def test_usage_is_read_from_the_engine(tmp_path: Path) -> None:
    replies = {"stats": {"stdout": "stoa-app-a\t12.5MiB / 512MiB\t0.42%\nstoa-app-b\t1.2GB / 2GB\t--\nstoa-app-c\t-- / --\t--\n"},
               "inspect": {"stdout": json.dumps([{"Name": "/stoa-app-a", "SizeRw": 4096}])}}  # fmt: skip
    docker, _ = fake(tmp_path, replies)
    assert await docker.usage("stoa-app-a", "stoa-app-b", "stoa-app-c") == {"stoa-app-a": (13_107_200, 0.42, 4096), "stoa-app-b": (1_200_000_000, 0.0, 0)}
    assert await docker.usage() == {}


async def test_a_visitor_is_not_told_what_went_wrong_in_an_app(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        stoa.docker.crashing_releases.add(1)
        assert "something broke" in (await stoa.deploy(APP, SERVICE))[1]["status_detail"]
        failed = await stoa.get(HOST, headers=COOKIE)
        await stoa.api("POST", f"/api/apps/{APP}/start")
        await tick(stoa)
        crashed = await stoa.get(HOST, headers=COOKIE)
        assert "something broke" in (await stoa.api("GET", f"/api/apps/{APP}"))[1]["status_detail"]
        for status, _, body in (failed, crashed):
            assert status == 503 and b"This app" in body and b"broke" not in body and APP.encode() not in body


async def test_a_preview_is_served_the_way_it_was_made(tmp_path: Path) -> None:
    for first, second in ((running, guarded), (guarded, running)):
        home = tmp_path / first.__name__
        async with first(home) as stoa:
            made = (await stoa.api("POST", "/api/previews", json={"container": "wardroom-sbx-a", "port": 80}))[1]["id"]
            assert (await stoa.get(f"p-{made}.apps.example.net" if first is guarded else f"p-{made}.localhost", headers=COOKIE))[0] == 502
        async with second(home) as stoa:
            assert (await stoa.get(f"p-{made}.apps.example.net" if second is guarded else f"p-{made}.localhost", headers=COOKIE))[0] == 404
            assert (await stoa.api("POST", "/api/previews", json={"container": "wardroom-sbx-a", "port": 80}))[1]["id"] != made


async def test_without_an_address_nothing_is_served(tmp_path: Path) -> None:
    async with guarded(tmp_path, apps_url="", wardroom_url="") as stoa:
        assert (await stoa.api("GET", "/api/health"))[1]["apps_url"] == ""
        assert (await stoa.deploy(APP, STATIC))[0] == 503
        for host in (HOST, f"{APP}.localhost:7800", APP, f"{APP}.", "localhost", "stoa.localhost"):
            assert (await stoa.get(host, headers=COOKIE))[0] == 404


async def test_state_of_an_earlier_version_is_taken_over_and_kept(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("trip-planner", SERVICE)
        await stoa.deploy("site", STATIC, {"index.html": "as before"})
        preview = (await stoa.api("POST", "/api/previews", json={"container": "wardroom-sbx-a", "port": 80}))[1]
        before = (await stoa.api("GET", "/api/apps"))[1]
        docker = stoa.docker
    path = tmp_path / "state.json"
    old = json.loads(path.read_text())
    for record in [*old["apps"].values(), *old["previews"].values()]:  # what version 1 wrote
        for key in ("guarded", "asleep", "used_at", "address"):
            record.pop(key, None)
    del old["limits"], old["next_address"]
    old["version"] = 1
    path.write_text(json.dumps(old))
    async with running(tmp_path, docker=docker) as stoa:
        assert (await stoa.api("GET", "/api/apps"))[1] == before and before[1]["url"] == "http://trip-planner.localhost:7800/"
        assert (await stoa.get("site.localhost:7800"))[2] == b"as before"
        assert (await stoa.get(f"p-{preview['id']}.localhost:7800"))[0] == 502  # it is known, and its sandbox is not there
        await tick(stoa)
        assert (await stoa.api("POST", "/api/apps/trip-planner/restart"))[0] == 200
    assert json.loads(path.read_text())["version"] == 2 and json.loads((tmp_path / "state.v1.json").read_text()) == old


async def test_a_local_install_never_puts_an_app_to_sleep_or_measures_it(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("svc", SERVICE)
        stoa.app[STORE].apps["svc"]["used_at"] = 1.0
        await tick(stoa, 13)
        app = (await stoa.api("GET", "/api/apps/svc"))[1]
        assert app["status"] == "running" and "usage" not in app and "limits" not in app and stoa.docker.specs["stoa-app-svc"].memory_mb is None


def test_a_path_to_go_on_to_is_on_this_host() -> None:
    assert [here(p) for p in ("/a?b=//c", "//e", "/\\e", "https://e", "", "/a b", "/.wardroom/enter")] == ["/a?b=//c", "/", "/", "/", "/", "/", "/"]
