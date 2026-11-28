from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from helpers import ADMIN, SERVICE, STATIC, FakeDocker, manifest_header, running, tarball
from stoa.config import Config, ConfigError, load_or_create_token
from stoa.server import split_host


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("localhost", ("localhost", "localhost")),
        ("LOCALHOST:7800", ("localhost", "localhost:7800")),
        ("Trip-Planner.Localhost:7800", ("trip-planner.localhost", "trip-planner.localhost:7800")),
        ("stoa.localhost.", ("stoa.localhost", "stoa.localhost")),
        ("127.0.0.1:7800", ("127.0.0.1", "127.0.0.1:7800")),
    ],
)
def test_split_host(header: str, expected: tuple[str, str]) -> None:
    assert split_host(header) == expected


@pytest.mark.parametrize("header", ["", "local host", "localhost:port", "localhost:999999", "[::1]:7800", "a/b", "x:1:2", "evil.com\r\nX: y", "user@localhost"])
def test_split_host_rejects_malformed(header: str) -> None:
    assert split_host(header) is None


def test_token_is_created_once_with_private_permissions(tmp_path: Path) -> None:
    config = Config(home=tmp_path / "home")
    token = load_or_create_token(config)
    assert len(token) >= 43 and config.token_path.read_text() == token
    assert load_or_create_token(config) == token
    if os.name == "posix":
        assert stat.S_IMODE(config.token_path.stat().st_mode) == 0o600
    config.token_path.write_text("shared-with-core\n")
    assert load_or_create_token(config) == "shared-with-core"
    config.token_path.write_text("")
    with pytest.raises(ConfigError):
        load_or_create_token(config)


def test_config_from_env(tmp_path: Path) -> None:
    config = Config.from_env({"STOA_HOME": str(tmp_path), "STOA_PORT": "7900", "STOA_MAX_UPLOAD_MB": "8", "STOA_RUNTIME": "runc"})
    assert (config.port, config.public_port, config.max_upload_bytes, config.runtime) == (7900, 7900, 8 * 1024 * 1024, "runc")
    assert config.url_for("demo") == "http://demo.localhost:7900/"
    assert Config.from_env({"STOA_HOME": str(tmp_path), "STOA_PUBLIC_PORT": "80"}).url_for("demo") == "http://demo.localhost/"
    for bad in ({"STOA_PORT": "http"}, {"STOA_PORT": "0"}, {"STOA_IMAGE": "--privileged"}, {"STOA_NETWORK": "a b"}):
        with pytest.raises(ConfigError):
            Config.from_env({"STOA_HOME": str(tmp_path), **bad})


async def test_health_is_public_and_everything_else_needs_the_token(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        status, _, body = await stoa.get(ADMIN, "/api/health")
        assert status == 200 and b'"ok": true' in body and b'"runtime": "runsc"' in body
        assert (await stoa.get(ADMIN, "/api/health"))[1]["Server"] == "stoa"  # no version banner
        for method, path in [("GET", "/api/apps"), ("GET", "/api/apps/x"), ("PUT", "/api/apps/demo/releases"),
                             ("POST", "/api/apps/demo/start"), ("DELETE", "/api/apps/demo"), ("POST", "/api/previews"),
                             ("POST", "/api/health"), ("GET", "/api/nope")]:  # fmt: skip
            for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {stoa.token}"},
                            {"Authorization": stoa.token}, {"Authorization": f"Bearer {stoa.token}x"}):  # fmt: skip
                async with stoa.client.request(method, path, headers={"Host": ADMIN, **headers}) as response:
                    assert response.status == 401, (method, path, headers)
                    assert response.headers["WWW-Authenticate"] == "Bearer"
                    assert "error" in await response.json()
        assert await stoa.api("GET", "/api/apps") == (200, [])


async def test_api_errors_are_json(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        assert await stoa.api("GET", "/api/nope") == (404, {"error": "not found"})
        assert (await stoa.api("GET", "/api/apps/missing"))[0] == 404
        status, body = await stoa.api("PATCH", "/api/apps/missing")
        assert status == 405 and "error" in body
        assert (await stoa.api("POST", "/api/apps/missing/rollback"))[0] == 404
        await stoa.deploy("demo", STATIC)
        assert (await stoa.api("POST", "/api/apps/demo/rollback", data=b"{not json"))[0] == 400
        assert (await stoa.api("POST", "/api/apps/demo/rollback", json={"release": "1"}))[0] == 400
        assert (await stoa.api("GET", "/api/apps/demo/logs?tail=abc"))[0] == 400


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1:7800", "stoa.localhost:7800", "LOCALHOST:7800"])
async def test_admin_hosts_serve_the_api_and_index(tmp_path: Path, host: str) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("demo", {"kind": "static", "description": "<script>alert(1)</script>"})
        async with stoa.client.get("/api/apps", headers=stoa.auth(host)) as response:
            assert response.status == 200 and [app["name"] for app in await response.json()] == ["demo"]
        status, headers, body = await stoa.get(host, "/")
        assert status == 200 and headers["Content-Type"].startswith("text/html")
        assert headers["X-Content-Type-Options"] == "nosniff" and "default-src 'none'" in headers["Content-Security-Policy"]
        assert b'href="http://demo.localhost:7800/"' in body
        assert b"<script>" not in body and b"&lt;script&gt;alert(1)&lt;/script&gt;" in body
        assert (await stoa.get(host, "/anything-else"))[0] == 404


async def test_api_is_unreachable_through_app_preview_and_unknown_hosts(tmp_path: Path) -> None:
    """Even with a valid token, /api only exists on the admin hosts."""
    async with running(tmp_path) as stoa:
        await stoa.deploy("demo", STATIC, {"index.html": "app page", "api/apps": "static file named like the api"})
        await stoa.deploy("svc", SERVICE)
        for host in ("demo.localhost:7800", "svc.localhost:7800", "p-abc123.localhost:7800", "evil.example.com",
                     "localhost.evil.example.com", "localhost.localhost", "127.0.0.2", "stoa.localhost.evil.com",
                     "nope.localhost:7800", "a.demo.localhost"):  # fmt: skip
            async with stoa.client.get("/api/apps", headers=stoa.auth(host)) as response:
                text = await response.text()
                assert not text.startswith("["), host  # never the admin API's answer
                assert not response.headers["Content-Type"].startswith("application/json"), host
                if host.startswith("demo."):
                    assert (response.status, text) == (200, "static file named like the api")
                elif host.startswith("svc."):
                    assert response.status in (502, 503)  # proxied to the (unreachable) app, not handled by Stoa
                else:
                    assert response.status == 404, host
            status, _, body = await stoa.get(host, "/api/health")
            assert status != 200 and b'"ok"' not in body, host
        # Deploying through an app host must not work either.
        headers = {**stoa.auth("demo.localhost:7800"), "X-Stoa-Manifest": manifest_header(STATIC)}
        async with stoa.client.put("/api/apps/hijack/releases", data=tarball({"index.html": "x"}), headers=headers) as response:
            assert response.status == 405
        assert (await stoa.api("GET", "/api/apps/hijack"))[0] == 404


async def test_app_content_is_never_served_on_the_admin_origin(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("demo", STATIC, {"index.html": "app page", "secret.html": "app file"})
        for host in ("localhost:7800", "127.0.0.1:7800", "stoa.localhost:7800"):
            status, _, body = await stoa.get(host, "/secret.html")
            assert status == 404 and b"app file" not in body
            assert b"app page" not in (await stoa.get(host, "/"))[2]


async def test_malformed_or_duplicate_host_is_a_400(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        assert (await stoa.get("bad host!", "/api/health"))[0] == 400
        assert (await stoa.get("[::1]:7800", "/"))[0] == 400


async def test_docker_unavailable_is_reported_and_static_still_works(tmp_path: Path) -> None:
    async with running(tmp_path, docker=FakeDocker(available=False)) as stoa:
        status, health = await stoa.api("GET", "/api/health")
        assert status == 200 and set(health) == {"ok", "docker", "runtime", "isolation"}
        assert (health["ok"], health["docker"], health["runtime"]) == (True, False, None)
        assert "No container engine" in health["isolation"]
        status, body = await stoa.deploy("svc", SERVICE)
        assert status == 503 and "Docker is not available" in body["error"]
        assert (await stoa.api("GET", "/api/apps/svc"))[0] == 404
        status, body = await stoa.deploy("site", STATIC, {"index.html": "still here"})
        assert (status, body["status"]) == (200, "running")
        assert (await stoa.get("site.localhost:7800"))[2] == b"still here"


async def test_missing_runtime_refuses_service_deploys(tmp_path: Path) -> None:
    # A runtime configured by name is never substituted (only the default, "auto", falls back: see test_platforms).
    async with running(tmp_path, docker=FakeDocker(runtimes=("runc",)), runtime="runsc") as stoa:
        status, health = await stoa.api("GET", "/api/health")
        assert status == 200 and (health["ok"], health["docker"], health["runtime"]) == (True, True, None)
        assert "'runsc' is not registered" in health["isolation"]
        status, body = await stoa.deploy("svc", SERVICE)
        assert status == 503 and "'runsc' is not registered" in body["error"]
        assert stoa.docker.calls == []
