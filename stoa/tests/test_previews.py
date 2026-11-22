from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from helpers import SERVICE, FakeResolver, running
from stoa.proxy import Upstream
from stoa.server import MONITOR, STORE
from stoa.state import Store

SANDBOX = "wardroom-sbx-th_1-main"


async def test_register_is_idempotent_and_persisted(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        status, first = await stoa.api("POST", "/api/previews", json={"container": SANDBOX, "port": 3000, "label": "dev"})
        assert status == 200 and set(first) == {"id", "url"}
        assert re.fullmatch(r"[a-z0-9]{6,8}", first["id"])
        assert first["url"] == f"http://p-{first['id']}.localhost:7800/"
        assert await stoa.api("POST", "/api/previews", json={"container": SANDBOX, "port": 3000}) == (200, first)
        other = (await stoa.api("POST", "/api/previews", json={"container": SANDBOX, "port": 5173}))[1]
        assert other["id"] != first["id"]
        saved = Store.load(stoa.config.state_path).previews
        assert saved[first["id"]]["container"] == SANDBOX and saved[first["id"]]["label"] == "dev"
    async with running(tmp_path) as stoa:  # survives a restart
        assert await stoa.api("POST", "/api/previews", json={"container": SANDBOX, "port": 3000}) == (200, first)
        assert await stoa.api("DELETE", f"/api/previews/{first['id']}") == (200, {"ok": True})
        assert await stoa.api("DELETE", f"/api/previews/{first['id']}") == (200, {"ok": True})  # already gone: fine
        assert (await stoa.get(f"p-{first['id']}.localhost:7800"))[0] == 404


@pytest.mark.parametrize(
    "body",
    [
        {"port": 3000},
        {"container": SANDBOX},
        {"container": "stoa-app-other", "port": 3000},  # only agent sandboxes may be previewed
        {"container": "wardroom-core", "port": 7700},
        {"container": "wardroom-sbx-", "port": 3000},
        {"container": "wardroom-sbx-x --privileged", "port": 3000},
        {"container": "wardroom-sbx-x/../y", "port": 3000},
        {"container": "wardroom-sbx-x\n", "port": 3000},
        {"container": "10.0.0.1", "port": 3000},
        {"container": SANDBOX, "port": "3000"},
        {"container": SANDBOX, "port": 0},
        {"container": SANDBOX, "port": 65536},
        {"container": SANDBOX, "port": True},
        {"container": SANDBOX, "port": 3000, "label": 5},
        {"container": SANDBOX, "port": 3000, "label": "x" * 201},
    ],
)
async def test_register_validates_its_input(tmp_path: Path, body: dict[str, object]) -> None:
    async with running(tmp_path) as stoa:
        status, payload = await stoa.api("POST", "/api/previews", json=body)
        assert status == 400 and payload["error"]
        assert (await stoa.api("POST", "/api/previews", data=b"[1, 2]"))[0] == 400
        assert stoa.app[STORE].previews == {}


async def test_preview_host_proxies_to_the_sandbox_port(tmp_path: Path) -> None:
    async def hello(request: web.Request) -> web.Response:
        return web.json_response({"host": request.headers["Host"], "path": request.raw_path})

    sandbox = web.Application()
    sandbox.router.add_get("/{tail:.*}", hello)
    server = TestServer(sandbox)
    await server.start_server()
    try:
        resolver = FakeResolver({SANDBOX: Upstream("127.0.0.1", server.port)})
        async with running(tmp_path, resolver=resolver) as stoa:
            preview = (await stoa.api("POST", "/api/previews", json={"container": SANDBOX, "port": 5173}))[1]
            host = f"p-{preview['id']}.localhost:7800"
            status, _, body = await stoa.get(host, "/src/main.ts?t=1")
            assert status == 200 and json.loads(body) == {"host": host, "path": "/src/main.ts?t=1"}
            # A preview host is not an admin host: the API does not exist there.
            async with stoa.client.get("/api/apps", headers=stoa.auth(host)) as response:
                assert (await response.json()) == {"host": host, "path": "/api/apps"}
            assert (await stoa.get("p-zzzzzz.localhost:7800"))[0] == 404  # unknown id
            assert (await stoa.get(f"p-{preview['id']}.evil.example"))[0] == 404
    finally:
        await server.close()


async def test_unreachable_preview_is_a_friendly_502_and_gets_collected(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("svc", SERVICE)  # gives the fake docker a container to clone
        sandbox = replace(stoa.docker.containers["stoa-app-svc"], name=SANDBOX)
        stoa.docker.containers[SANDBOX] = sandbox
        kept = (await stoa.api("POST", "/api/previews", json={"container": SANDBOX, "port": 3000}))[1]
        gone = (await stoa.api("POST", "/api/previews", json={"container": "wardroom-sbx-gone", "port": 3000}))[1]
        fresh = (await stoa.api("POST", "/api/previews", json={"container": "wardroom-sbx-new", "port": 3000}))[1]
        status, headers, body = await stoa.get(f"p-{gone['id']}.localhost:7800")
        assert status == 502 and b"Preview is not reachable" in body and headers["Content-Type"].startswith("text/html")

        previews = stoa.app[STORE].previews
        previews[kept["id"]]["created_at"] = previews[gone["id"]]["created_at"] = "2020-01-01T00:00:00.000Z"
        for _ in range(6):  # collection runs every few ticks
            await stoa.app[MONITOR].tick()
        assert set(previews) == {kept["id"], fresh["id"]}  # existing container kept; too-new route kept
        assert set(Store.load(stoa.config.state_path).previews) == {kept["id"], fresh["id"]}
        assert (await stoa.get(f"p-{gone['id']}.localhost:7800"))[0] == 404
