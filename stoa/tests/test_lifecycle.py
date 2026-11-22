from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from helpers import SERVICE, STATIC, FakeDocker, manifest_header, running, tarball
from stoa.server import MONITOR
from stoa.state import Store

CONTAINER = "stoa-app-svc"


async def test_static_deploy_returns_the_contract_app_object(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        manifest = {"kind": "static", "spa": True, "description": "A site", "thread_id": "th_1", "note": "first cut"}
        status, app = await stoa.deploy("trip-planner", manifest)
        assert status == 200
        assert set(app) == {"name", "kind", "url", "status", "status_detail", "release", "releases", "manifest",
                            "created_at", "updated_at"}  # fmt: skip
        assert (app["name"], app["kind"], app["status"], app["status_detail"], app["release"]) == (
            "trip-planner", "static", "running", "", 1)  # fmt: skip
        assert app["url"] == "http://trip-planner.localhost:7800/"
        assert app["releases"] == [{"n": 1, "created_at": app["created_at"], "note": "first cut"}]
        assert app["manifest"] == {"kind": "static", "start": None, "install": None, "port": None, "env": {},
                                   "spa": True, "description": "A site", "thread_id": "th_1"}  # fmt: skip
        assert app["created_at"].endswith("Z") and "T" in app["created_at"]
        assert await stoa.api("GET", "/api/apps/trip-planner") == (200, app)
        assert await stoa.api("GET", "/api/apps") == (200, [app])
        assert stoa.docker.calls == []  # static apps never touch docker


async def test_deploy_validation_failures_change_nothing(tmp_path: Path) -> None:
    async with running(tmp_path, max_upload_bytes=2048) as stoa:
        good = {"X-Stoa-Manifest": manifest_header(STATIC)}
        cases = [
            ("/api/apps/Bad_Name/releases", good, tarball({"a": "b"}), 400),
            ("/api/apps/stoa/releases", good, tarball({"a": "b"}), 400),
            ("/api/apps/p-preview/releases", good, tarball({"a": "b"}), 400),
            ("/api/apps/demo/releases", {}, tarball({"a": "b"}), 400),
            ("/api/apps/demo/releases", {"X-Stoa-Manifest": manifest_header({"kind": "static", "x": 1})}, tarball({"a": "b"}), 400),
            ("/api/apps/demo/releases", good, b"this is not a tarball", 400),
            ("/api/apps/demo/releases", good, b"", 400),
            ("/api/apps/demo/releases", good, b"\x1f\x8b" + bytes(4096), 413),
        ]
        for path, headers, body, expected in cases:
            status, payload = await stoa.api("PUT", path, data=body, headers=headers)
            assert status == expected and payload["error"], (path, headers)
        assert await stoa.api("GET", "/api/apps") == (200, [])
        assert not any(stoa.config.apps_dir.iterdir()) and not any(stoa.config.tmp_dir.iterdir())


async def test_upload_cap_is_enforced_while_streaming_without_content_length(tmp_path: Path) -> None:
    async def chunks():
        for _ in range(64):
            yield bytes(1024)

    async with running(tmp_path, max_upload_bytes=16 * 1024) as stoa:
        headers = {**stoa.auth(), "X-Stoa-Manifest": manifest_header(STATIC), "Content-Type": "application/gzip"}
        async with stoa.client.put("/api/apps/demo/releases", data=chunks(), headers=headers) as response:
            assert response.status == 413
        assert not any(stoa.config.tmp_dir.iterdir())

        async def small():
            yield tarball({"index.html": "streamed"})

        async with stoa.client.put("/api/apps/demo/releases", data=small(), headers=headers) as response:
            assert response.status == 200  # chunked upload, as wardroom-core sends it
        assert (await stoa.get("demo.localhost:7800"))[2] == b"streamed"


async def test_releases_rollback_and_prune(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        for n in range(1, 8):
            status, app = await stoa.deploy("site", {"kind": "static", "note": f"r{n}"}, {"index.html": f"v{n}"})
            assert (status, app["release"]) == (200, n)
        assert [r["n"] for r in app["releases"]] == [7, 6, 5, 4, 3]  # newest first, last five kept
        releases = stoa.config.app_dir("site") / "releases"
        assert sorted(p.name for p in releases.iterdir()) == ["3", "4", "5", "6", "7"]

        status, app = await stoa.api("POST", "/api/apps/site/rollback")  # default: the previous release
        assert (status, app["release"], [r["n"] for r in app["releases"]]) == (200, 6, [7, 6, 5, 4, 3])
        assert (await stoa.get("site.localhost:7800"))[2] == b"v6"
        assert (await stoa.api("POST", "/api/apps/site/rollback", json={"release": 3}))[1]["release"] == 3
        assert (await stoa.get("site.localhost:7800"))[2] == b"v3"
        assert (await stoa.api("POST", "/api/apps/site/rollback"))[0] == 409  # nothing older than 3
        assert (await stoa.api("POST", "/api/apps/site/rollback", json={"release": 3}))[0] == 409  # already live
        assert (await stoa.api("POST", "/api/apps/site/rollback", json={"release": 1}))[0] == 404  # pruned
        assert (await stoa.api("POST", "/api/apps/site/rollback", json={"release": 7}))[1]["release"] == 7

        await stoa.api("POST", "/api/apps/site/rollback", json={"release": 3})
        for n in (8, 9, 10):  # the live release survives pruning even when it is old; numbers are never reused
            status, app = await stoa.deploy("site", STATIC, {"index.html": f"v{n}"})
        assert [r["n"] for r in app["releases"]] == [10, 9, 8, 7, 6]
        persisted = Store.load(stoa.config.state_path).apps["site"]
        assert persisted["release"] == 10 and persisted["next_release"] == 11


async def test_service_deploy_runs_a_container_from_the_release(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        manifest = {**SERVICE, "install": "npm ci", "env": {"NODE_ENV": "production"}}
        status, app = await stoa.deploy("svc", manifest, {"server.js": "//"})
        assert (status, app["kind"], app["status"], app["release"]) == (200, "service", "running", 1)
        spec = stoa.docker.specs[CONTAINER]
        assert spec.release_dir == stoa.config.release_dir("svc", 1) and (spec.release_dir / "server.js").exists()
        assert spec.data_dir == stoa.config.data_dir("svc") and spec.data_dir.is_dir()
        assert (spec.port, spec.start, spec.install, dict(spec.env)) == (3000, "node server.js", "npm ci", {"NODE_ENV": "production"})
        assert (spec.image, spec.runtime, spec.network) == ("wardroom-sandbox:latest", "runsc", "stoa-apps")
        assert stoa.docker.calls == [("rm", CONTAINER), ("run", CONTAINER)]

        (spec.data_dir / "db.sqlite").write_text("persistent")
        status, app = await stoa.deploy("svc", SERVICE)  # redeploy: old container removed, new one from release 2
        assert (app["release"], stoa.docker.release_of("svc")) == (2, 2)
        assert stoa.docker.calls[-2:] == [("rm", CONTAINER), ("run", CONTAINER)]
        assert (stoa.config.data_dir("svc") / "db.sqlite").read_text() == "persistent"
        assert await stoa.api("GET", "/api/apps/svc/logs?tail=5") == (200, {"text": stoa.docker.log_text})


async def test_failed_deploy_rolls_back_to_the_previous_release(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("svc", SERVICE)
        for broken in ("silent", "crashing"):
            getattr(stoa.docker, f"{broken}_releases").add(2 if broken == "silent" else 3)
            status, app = await stoa.deploy("svc", {**SERVICE, "start": "node broken.js"})
            assert status == 200 and app["status"] == "failed", broken
            assert "failed to start and was discarded; release 1 is live again" in app["status_detail"]
            assert "Error: something broke" in app["status_detail"]  # tail of the container logs
            assert (app["release"], [r["n"] for r in app["releases"]]) == (1, [1])
            assert app["manifest"]["start"] == "node server.js"
            assert stoa.docker.release_of("svc") == 1  # the previous release is running again
        _, current = await stoa.api("GET", "/api/apps/svc")
        assert (current["status"], current["status_detail"], current["release"]) == ("starting", "", 1)
        status, app = await stoa.deploy("svc", SERVICE)  # a good release afterwards gets a fresh number
        assert (app["status"], app["release"], [r["n"] for r in app["releases"]]) == ("running", 4, [4, 1])
        releases = stoa.config.app_dir("svc") / "releases"
        assert "2" not in {p.name for p in releases.iterdir()} and "3" not in {p.name for p in releases.iterdir()}


async def test_first_deploy_that_never_comes_up_is_kept_as_failed(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.silent_releases.add(1)
    async with running(tmp_path, docker=docker) as stoa:
        status, app = await stoa.deploy("svc", SERVICE)
        assert (status, app["status"], app["release"]) == (200, "failed", 1)
        assert "did not accept connections on port 3000" in app["status_detail"]
        assert docker.containers[CONTAINER].running is False  # stopped, kept for its logs
        await stoa.app[MONITOR].tick()
        assert (await stoa.api("GET", "/api/apps/svc"))[1]["status"] == "failed"  # sticky until acted upon
        status, _, body = await stoa.get("svc.localhost:7800")
        assert status == 503 and b"failed to start" in body and b"did not accept connections" in body
        docker.silent_releases.clear()
        assert (await stoa.api("POST", "/api/apps/svc/start"))[1]["status"] == "starting"
        await stoa.app[MONITOR].tick()
        assert (await stoa.api("GET", "/api/apps/svc"))[1]["status"] == "running"


async def test_failed_rollback_returns_to_the_release_that_was_live(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("svc", SERVICE)
        await stoa.deploy("svc", SERVICE)
        stoa.docker.crashing_releases.add(1)
        status, app = await stoa.api("POST", "/api/apps/svc/rollback")
        assert (status, app["status"], app["release"]) == (200, "failed", 2)
        assert "release 1 failed to start; release 2 is live again" in app["status_detail"]
        assert stoa.docker.release_of("svc") == 2 and [r["n"] for r in app["releases"]] == [2, 1]


async def test_stop_start_restart_and_delete(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("svc", SERVICE)
        (stoa.config.data_dir("svc") / "keep.txt").write_text("data")
        assert (await stoa.api("POST", "/api/apps/svc/stop"))[1]["status"] == "stopped"
        assert stoa.docker.containers[CONTAINER].running is False
        status, _, body = await stoa.get("svc.localhost:7800")
        assert status == 503 and b"svc is stopped" in body
        await stoa.app[MONITOR].tick()
        assert (await stoa.api("GET", "/api/apps/svc"))[1]["status"] == "stopped"  # the monitor respects a user stop

        assert (await stoa.api("POST", "/api/apps/svc/start"))[1]["status"] == "starting"
        assert stoa.docker.containers[CONTAINER].running is True
        runs = stoa.docker.calls.count(("run", CONTAINER))
        await stoa.api("POST", "/api/apps/svc/start")  # already running: nothing to do
        assert stoa.docker.calls.count(("run", CONTAINER)) == runs
        await stoa.api("POST", "/api/apps/svc/restart")
        assert stoa.docker.calls.count(("run", CONTAINER)) == runs + 1

        assert await stoa.api("DELETE", "/api/apps/svc") == (200, {"ok": True})
        assert CONTAINER not in stoa.docker.containers and not stoa.config.app_dir("svc").exists()
        assert (await stoa.api("GET", "/api/apps/svc"))[0] == 404
        assert (await stoa.api("DELETE", "/api/apps/svc"))[0] == 404
        assert (await stoa.get("svc.localhost:7800"))[0] == 404
        assert "svc" not in json.loads(stoa.config.state_path.read_text())["apps"]


async def test_monitor_maps_container_state_to_status(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        monitor = stoa.app[MONITOR]
        await stoa.deploy("svc", SERVICE)

        async def status() -> tuple[str, str]:
            await monitor.tick()
            app = (await stoa.api("GET", "/api/apps/svc"))[1]
            return app["status"], app["status_detail"]

        assert await status() == ("running", "")
        stoa.docker.silent_releases.add(1)  # container up, port closed
        assert await status() == ("starting", "")
        stoa.docker.containers[CONTAINER] = replace(stoa.docker.containers[CONTAINER], restart_count=5)
        state, detail = await status()  # restarting over and over without ever listening
        assert state == "crashed" and "keeps exiting" in detail and "Error: something broke" in detail
        stoa.docker.containers[CONTAINER] = replace(stoa.docker.containers[CONTAINER], status="exited", running=False, exit_code=137)
        state, detail = await status()
        assert state == "crashed" and "exit code 137" in detail
        status_code, _, body = await stoa.get("svc.localhost:7800")
        assert status_code == 503 and b"svc has crashed" in body and b"exit code 137" in body
        del stoa.docker.containers[CONTAINER]
        assert (await status())[1] == "the container does not exist"
        stoa.docker.available = False
        assert await status() == ("crashed", "Docker is unavailable")
        stoa.docker.available = True
        stoa.docker.silent_releases.clear()
        assert (await status())[0] == "running"  # docker came back: the container was recreated
        assert stoa.docker.release_of("svc") == 1


async def test_startup_reconciles_containers_with_state(tmp_path: Path) -> None:
    docker = FakeDocker()
    async with running(tmp_path, docker=docker) as stoa:
        await stoa.deploy("svc", SERVICE)
        await stoa.deploy("svc", SERVICE)
        await stoa.deploy("stopped", SERVICE)
        await stoa.api("POST", "/api/apps/stopped/stop")
        await stoa.deploy("gone", SERVICE)
    # While Stoa is down: one container vanishes, one is left behind by a deleted app, one is stale.
    del docker.containers["stoa-app-gone"]
    docker.containers["stoa-app-orphan"] = replace(docker.containers[CONTAINER], name="stoa-app-orphan")
    docker.containers[CONTAINER] = replace(docker.containers[CONTAINER], labels={"stoa.app": "svc", "stoa.release": "1"})
    docker.calls.clear()
    async with running(tmp_path, docker=docker) as stoa:
        await stoa.app[MONITOR].tick()
        assert ("rm", "stoa-app-orphan") in docker.calls and "stoa-app-orphan" not in docker.containers
        assert docker.release_of("gone") == 1 and docker.release_of("svc") == 2
        assert ("run", "stoa-app-stopped") not in docker.calls and docker.containers["stoa-app-stopped"].running is False
        await stoa.app[MONITOR].tick()
        statuses = {app["name"]: app["status"] for app in (await stoa.api("GET", "/api/apps"))[1]}
        assert statuses == {"gone": "running", "stopped": "stopped", "svc": "running"}


async def test_switching_kind_removes_the_old_container(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("svc", SERVICE)
        status, app = await stoa.deploy("svc", STATIC, {"index.html": "now static"})
        assert (app["kind"], app["status"]) == ("static", "running") and CONTAINER not in stoa.docker.containers
        assert (await stoa.get("svc.localhost:7800"))[2] == b"now static"
        assert (await stoa.api("GET", "/api/apps/svc/logs"))[1] == {"text": ""}


async def test_concurrent_deploys_of_one_app_are_serialised(tmp_path: Path) -> None:
    import asyncio

    async with running(tmp_path) as stoa:
        results = await asyncio.gather(*(stoa.deploy("site", STATIC, {"index.html": f"v{i}"}) for i in range(6)))
        assert sorted(app["release"] for _, app in results) == [1, 2, 3, 4, 5, 6]
        final = (await stoa.api("GET", "/api/apps/site"))[1]
        assert final["release"] == 6 and [r["n"] for r in final["releases"]] == [6, 5, 4, 3, 2]


async def test_large_manifest_header_is_accepted(tmp_path: Path) -> None:
    """The manifest rides in a header; the server's header limits must fit the largest valid one."""
    async with running(tmp_path) as stoa:
        env = {f"BIG_{i}": "v" * 7000 for i in range(4)}
        assert len(manifest_header({**SERVICE, "env": env})) > 32_000
        status, app = await stoa.deploy("svc", {**SERVICE, "env": env})
        assert status == 200 and app["manifest"]["env"] == env
        assert dict(stoa.docker.specs[CONTAINER].env) == env
