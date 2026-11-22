from __future__ import annotations

import os
from pathlib import Path

import pytest

from helpers import STATIC, running

HOST = "site.localhost:7800"
FILES: dict[str, bytes | str] = {
    "index.html": "<h1>home</h1>",
    "about/index.html": "<h1>about</h1>",
    "assets/app.js": "console.log('hi')",
    "assets/style.css": "body{}",
    "assets/logo.svg": "<svg xmlns='http://www.w3.org/2000/svg'/>",
    "assets/data.json": "{}",
    "assets/mod.wasm": b"\0asm",
    "assets/blob.unknownext": b"\x00\x01",
    "notes.txt": "0123456789",
    ".env": "SECRET=1",
    ".git/config": "[core]",
    ".well-known/security.txt": "Contact: nobody",
}


async def test_serves_files_with_types_and_safety_headers(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        assert (await stoa.deploy("site", STATIC, FILES))[0] == 200
        expected = {
            "/": ("text/html; charset=utf-8", b"<h1>home</h1>"),
            "/index.html": ("text/html; charset=utf-8", b"<h1>home</h1>"),
            "/about/": ("text/html; charset=utf-8", b"<h1>about</h1>"),
            "/assets/app.js": ("text/javascript; charset=utf-8", b"console.log('hi')"),
            "/assets/style.css": ("text/css; charset=utf-8", b"body{}"),
            "/assets/logo.svg": ("image/svg+xml; charset=utf-8", None),
            "/assets/data.json": ("application/json; charset=utf-8", b"{}"),
            "/assets/mod.wasm": ("application/wasm", b"\0asm"),
            "/assets/blob.unknownext": ("application/octet-stream", b"\x00\x01"),
            "/.well-known/security.txt": ("text/plain; charset=utf-8", b"Contact: nobody"),
        }
        for path, (content_type, body) in expected.items():
            status, headers, data = await stoa.get(HOST, path)
            assert status == 200, path
            assert headers["Content-Type"] == content_type, path
            assert headers["X-Content-Type-Options"] == "nosniff", path
            assert "ETag" in headers and "Last-Modified" in headers, path
            assert body is None or data == body, path


async def test_directory_redirect_and_missing_files(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("site", STATIC, FILES)
        status, headers, _ = await stoa.get(HOST, "/about?x=1")
        assert status == 301 and headers["Location"] == "/about/?x=1"
        status, headers, _ = await stoa.get(HOST, "//about")
        assert status == 301 and headers["Location"] == "/about/"  # never a scheme-relative redirect
        for path in ("/missing", "/assets/", "/assets/missing.js", "/index.html/extra"):
            status, headers, body = await stoa.get(HOST, path)
            assert status == 404 and headers["Content-Type"].startswith("text/html"), path
        async with stoa.client.post("/", headers={"Host": HOST}, data=b"x") as response:
            assert response.status == 405 and response.headers["Allow"] == "GET, HEAD"
        async with stoa.client.head("/notes.txt", headers={"Host": HOST}) as response:
            assert response.status == 200 and response.headers["Content-Length"] == "10"
            assert await response.read() == b""


async def test_conditional_get_and_ranges(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("site", STATIC, FILES)
        status, headers, _ = await stoa.get(HOST, "/notes.txt")
        etag, modified = headers["ETag"], headers["Last-Modified"]
        status, headers, body = await stoa.get(HOST, "/notes.txt", headers={"If-None-Match": etag})
        assert (status, body) == (304, b"")
        status, _, body = await stoa.get(HOST, "/notes.txt", headers={"If-Modified-Since": modified})
        assert (status, body) == (304, b"")
        status, _, body = await stoa.get(HOST, "/notes.txt", headers={"If-None-Match": '"something-else"'})
        assert (status, body) == (200, b"0123456789")
        status, headers, body = await stoa.get(HOST, "/notes.txt", headers={"Range": "bytes=2-5"})
        assert (status, body, headers["Content-Range"]) == (206, b"2345", "bytes 2-5/10")
        assert (await stoa.get(HOST, "/notes.txt", headers={"Range": "bytes=50-60"}))[0] == 416


async def test_spa_fallback_only_when_enabled(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("site", STATIC, FILES)
        assert (await stoa.get(HOST, "/some/route"))[0] == 404
        await stoa.deploy("site", {"kind": "static", "spa": True}, FILES)
        status, headers, body = await stoa.get(HOST, "/some/route")
        assert (status, body) == (200, b"<h1>home</h1>") and headers["Content-Type"].startswith("text/html")
        status, _, body = await stoa.get(HOST, "/user/jane.doe", headers={"Accept": "text/html,*/*"})
        assert (status, body) == (200, b"<h1>home</h1>")
        assert (await stoa.get(HOST, "/assets/missing.js", headers={"Accept": "*/*"}))[0] == 404
        assert (await stoa.get(HOST, "/assets/app.js"))[2] == b"console.log('hi')"  # real files still win
        assert (await stoa.get(HOST, "/.env"))[0] == 404  # the fallback does not unhide dotfiles


@pytest.mark.parametrize(
    "path",
    ["/../state.json", "/..%2f..%2f..%2fstate.json", "/%2e%2e/%2e%2e/token", "/assets/../../../../token",
     "/assets/..%5c..%5ctoken", "/%00", "/notes.txt%00.html", "/.env", "/.git/config", "/assets/%2e%2e/%2e%2e/%2e%2e/token",
     "/..\\..\\token", "/....//....//token"],
)  # fmt: skip
async def test_path_confinement(tmp_path: Path, path: str) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("site", STATIC, FILES)
        assert stoa.config.token_path.exists() and stoa.config.state_path.exists()
        status, _, body = await stoa.get(HOST, path)
        assert status in (400, 404), path
        assert stoa.token.encode() not in body and b"SECRET" not in body and b'"apps"' not in body


async def test_symlinks_out_of_the_release_are_never_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("host secret")
    async with running(tmp_path / "home") as stoa:
        await stoa.deploy("site", STATIC, FILES)
        release = stoa.config.release_dir("site", 1)
        try:  # planted after extraction, as a compromised process with access to the directory might
            os.symlink(outside, release / "leak.txt")
            os.symlink(tmp_path, release / "leakdir", target_is_directory=True)
            os.symlink(release / "notes.txt", release / "inside.txt")
        except (OSError, NotImplementedError):
            pytest.skip("symlinks are not available on this platform")
        for path in ("/leak.txt", "/leakdir/outside.txt", "/leakdir/"):
            status, _, body = await stoa.get(HOST, path)
            assert status == 404 and b"host secret" not in body, path
        assert (await stoa.get(HOST, "/inside.txt"))[2] == b"0123456789"  # links that stay inside are fine


async def test_new_release_is_served_immediately_and_stop_takes_it_offline(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:
        await stoa.deploy("site", STATIC, {"index.html": "v1"})
        assert (await stoa.get(HOST))[2] == b"v1"
        await stoa.deploy("site", STATIC, {"index.html": "v2"})
        status, headers, body = await stoa.get(HOST)
        assert body == b"v2" and headers["Cache-Control"] == "no-cache"
        assert (await stoa.api("POST", "/api/apps/site/stop"))[1]["status"] == "stopped"
        status, _, body = await stoa.get(HOST)
        assert status == 503 and b"site is stopped" in body and b"v2" not in body
        assert (await stoa.api("POST", "/api/apps/site/start"))[1]["status"] == "running"
        assert (await stoa.get(HOST))[2] == b"v2"
