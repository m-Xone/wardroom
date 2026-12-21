"""An install that several people share, as far as it is Stoa's: what an app may use, when it stops, and what is kept of before.
Who gets in is tested together with Wardroom, which decides it: core/tests/test_hosting.py."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from helpers import SERVICE, STATIC, FakeDocker, Harness, running
from stoa.apps import size_of
from stoa.config import Config, ConfigError
from stoa.docker import RunSpec, run_args
from stoa.gate import here
from stoa.server import MONITOR, STORE
from stoa.state import Store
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


async def test_an_app_gets_its_share_and_no_more(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        assert await stoa.api("PUT", "/api/limits", json={"memory_mb": 300, "disk_mb": 100, "idle_minutes": 5}) == (200, {"memory_mb": 300, "disk_mb": 100, "idle_minutes": 5})
        status, app = await stoa.deploy(APP, SERVICE)
        assert (status, app["url"], app["limits"]["memory_mb"]) == (200, f"https://{HOST}/", 300)
        args = " ".join(run_args(stoa.docker.specs[f"stoa-app-{APP}"]))
        assert "--memory 300m --memory-swap 300m --cpus 1 --log-driver json-file --log-opt max-size=10m" in args and "2g" not in args
        for bad in ({}, {"memory_mb": 1, "disk_mb": 100, "idle_minutes": 5}, {"memory_mb": 300, "disk_mb": True, "idle_minutes": 5}, {"memory_mb": 300, "disk_mb": 100, "idle_minutes": -1}):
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
        await asyncio.sleep(0.05)
        assert len([c for c in stoa.docker.calls if c[0] == "run"]) == runs + 1 and not record["asleep"]
        await tick(stoa)
        assert record["status"] == "running" and time.time() - record["used_at"] < 5
        await stoa.api("PUT", "/api/limits", json={"memory_mb": 512, "disk_mb": 2048, "idle_minutes": 0})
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
        await stoa.api("PUT", "/api/limits", json={"memory_mb": 512, "disk_mb": 50, "idle_minutes": 0})
        assert (await stoa.deploy(APP, SERVICE))[0] == 200
        record, data = stoa.app[STORE].apps[APP], stoa.config.data_dir(APP)
        (data / "big").write_bytes(b"x" * 60_000_000)
        await tick(stoa)
        assert record["status"] == "running"  # it was only just started, and may be about to delete something
        stoa.app[MONITOR]._manager._launched[APP] -= 601
        await tick(stoa)
        assert record["status"] == "stopped" and "may use 50 MB" in record["status_detail"]
        shown = (await stoa.api("GET", f"/api/apps/{APP}"))[1]["usage"]
        assert 60_000_000 <= shown["disk_bytes"] < 62_000_000
        status, _, body = await stoa.get(HOST, headers=COOKIE)
        assert status == 503 and b"MB" not in body  # visitors are not told how it is run
        assert (await stoa.api("POST", f"/api/apps/{APP}/start"))[0] == 200
        stoa.docker.uses[f"stoa-app-{APP}"] = (1, 0.0, 50_000_000)  # written in the container itself, beside the volumes
        await tick(stoa)
        assert record["status"] == "stopped"  # twice as much is not waited for
        assert (await stoa.api("POST", f"/api/apps/{APP}/start"))[0] == 409
        assert (await stoa.deploy(APP, STATIC))[0] == 413


async def test_a_release_has_to_fit_and_older_ones_make_way(tmp_path: Path) -> None:
    async with guarded(tmp_path) as stoa:
        await stoa.api("PUT", "/api/limits", json={"memory_mb": 512, "disk_mb": 50, "idle_minutes": 0})
        half = {"index.html": b"\x00" * 20_000_000}
        for _ in range(3):
            assert (await stoa.deploy(APP, STATIC, half))[1]["status"] == "running"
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


async def test_services_need_a_network_and_a_host_where_the_gate_is_the_only_way(tmp_path: Path) -> None:
    async with guarded(tmp_path / "a", publish=True) as stoa:
        status, body = await stoa.deploy(APP, SERVICE)
        assert status == 501 and "need a Linux host" in body["error"] and stoa.docker.calls == []
        assert (await stoa.deploy(APP, STATIC))[0] == 200
        assert (await stoa.api("POST", "/api/previews", json={"container": "wardroom-sbx-a", "port": 1}))[0] == 501
    docker = FakeDocker()
    docker.connected.add("stoa-apps")
    async with guarded(tmp_path / "b", docker=docker) as stoa:
        status, body = await stoa.deploy(APP, SERVICE)
        assert (status, body["status"]) == (200, "failed") and "lets its containers reach each other" in body["status_detail"] and docker.containers == {}


async def test_the_network_is_looked_at_and_made(tmp_path: Path) -> None:
    asked = 'network inspect --format {{index .Options "com.docker.network.bridge.enable_icc"}} stoa-apps'
    for said, fine in (("false\n", True), ("true\n", False), ("<no value>\n", False), ("\n", False)):
        docker, _ = fake(tmp_path, {"network inspect": {"stdout": said}})
        assert await docker.isolated_network("stoa-apps") is fine
    docker, record = fake(tmp_path, {"network inspect": {"stderr": "Error: No such network: stoa-apps\n", "code": 1}, "network create": {"stderr": "unknown option\n", "code": 1}})
    record.unlink(missing_ok=True)
    assert await docker.isolated_network("stoa-apps") is False  # and never one that connects them, as for a single user
    assert [" ".join(c) for c in recorded(record)] == [asked, "network create --driver bridge -o com.docker.network.bridge.enable_icc=false stoa-apps"]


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
        for key in ("guarded", "asleep", "used_at"):
            record.pop(key, None)
    del old["limits"]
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
