"""The API's token (access.py), and the ways sandboxed code used to reach the host."""
from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import tarfile
import time
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import api as api_module, config, tools  # noqa: E402
from wardroom.sandbox import SandboxError  # noqa: E402
from wardroom.sandbox_backends import check_image  # noqa: E402
from wardroom.stoa_client import Stoa  # noqa: E402

from helpers_lineage import crew  # noqa: E402
from test_long_mission import agent, call, make_app, ws  # noqa: E402

links = pytest.mark.skipif(sys.platform == "win32", reason="needs symbolic links")


def ask(app, method, path, headers=(), query="", body=None):
    async def go():
        sent = []
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path, "raw_path": path.encode(),
                 "query_string": query.encode(), "root_path": "", "scheme": "http", "server": ("localhost", 7700), "client": ("127.0.0.1", 1),
                 "headers": [(b"host", b"localhost:7700"), (b"content-type", b"application/json"), *headers]}
        inbound = [{"type": "http.request", "body": json.dumps(body or {}).encode(), "more_body": False}]

        async def receive():
            if inbound:
                return inbound.pop(0)
            await asyncio.sleep(3600)

        async def send(m):
            sent.append(m)
        await app(scope, receive, send)
        raw = b"".join(m.get("body", b"") for m in sent)
        return next(m["status"] for m in sent if m["type"] == "http.response.start"), raw
    return asyncio.run(go())


@pytest.fixture
def guarded(tmp_path, monkeypatch):
    monkeypatch.setattr(api_module, "AUTH_REQUIRED", True)
    cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off")
    return api_module.create_app(cfg)


def bearer(token):
    return [(b"authorization", f"Bearer {token}".encode())]


def test_every_route_needs_the_token(guarded):
    a = guarded.state.access
    open_routes = {("GET", "/api/health"), ("POST", "/api/login")}
    checked = 0
    routes = [r for top in guarded.routes for r in getattr(getattr(top, "original_router", None), "routes", [top])]
    for route in routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/") or "{rest" in path:
            continue
        for method in route.methods - {"HEAD"}:
            real = path.replace("{", "").replace("}", "")
            if (method, path) in open_routes:
                continue
            assert ask(guarded, method, real)[0] == 401, (method, path)
            assert ask(guarded, method, real, bearer("x" * 43))[0] == 401
            checked += 1
    assert checked > 50
    assert ask(guarded, "GET", "/api/health")[0] == 200 and ask(guarded, "GET", "/api/threads", bearer(a.token))[0] == 200
    if os.name == "posix":
        assert a.path.stat().st_mode & 0o777 == 0o600


def test_a_code_signs_in_once_and_expires(guarded):
    a = guarded.state.access
    code = json.loads(ask(guarded, "POST", "/api/login-code", bearer(a.token))[1])["code"]
    assert ask(guarded, "POST", "/api/login-code")[0] == 401
    status, raw = ask(guarded, "POST", "/api/login", body={"code": code})
    assert status == 200 and json.loads(raw)["token"] == a.token
    assert ask(guarded, "POST", "/api/login", body={"code": code})[0] == 403
    late = a.new_code()
    a._codes[late] = time.monotonic() - 1
    assert ask(guarded, "POST", "/api/login", body={"code": late})[0] == 403 and ask(guarded, "POST", "/api/login", body={})[0] == 403


def test_the_ticket_is_good_for_reading_streams_and_files_only(guarded):
    a = guarded.state.access
    q = f"ticket={a.ticket}"
    assert a.allows("GET", "/api/events", "", a.ticket) and a.allows("GET", "/api/threads/t/files/raw", "", a.ticket)
    assert not a.allows("GET", "/api/events", "", "") and not a.allows("POST", "/api/threads/t/files/raw", "", a.ticket)
    for method, path in (("GET", "/api/settings"), ("PATCH", "/api/settings"), ("GET", "/api/threads"), ("POST", "/api/login-code")):
        assert ask(guarded, method, path, query=q)[0] == 401
    assert ask(guarded, "GET", "/api/settings", bearer(a.ticket))[0] == 401


SWAP = """
import os, sys
w, out = sys.argv[1:]; f = os.path.join(w, 'f'); t = os.path.join(w, 't')
while True:
    open(t, 'w').write('ok'); os.replace(t, f)
    os.symlink(out, t); os.replace(t, f)
"""


@links
def test_swapping_a_file_for_a_link_reaches_nothing_outside(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    root, out = ws(app, c), tmp_path / "outside.txt"
    out.write_text("OUTSIDE")
    p = subprocess.Popen([sys.executable, "-c", SWAP, str(root), str(out)])

    async def go():
        a, end, reads = agent(app, c["director"]), time.time() + 4, 0
        while time.time() < end:
            for name, args in (("fs_read", {"path": "f"}), ("fs_search", {"pattern": "."}), ("fs_edit", {"path": "f", "old_text": "OUT", "new_text": "X"}),
                               ("fs_write", {"path": "f", "content": "CHANGED", "overwrite": True})):
                if name == "fs_search" and reads % 10:           # it starts a process, which takes longer than all the others
                    continue
                text, _ = await tools.execute(app, a, name, args)
                assert "OUTSIDE" not in text, name
                assert out.read_text() == "OUTSIDE", name
            reads += 1
        return reads
    try:
        assert asyncio.run(go()) > 50
    finally:
        p.kill()


@links
def test_a_link_left_in_the_workspace_is_not_followed_by_anything(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    out = tmp_path / "outside"
    out.mkdir()
    (out / "key").write_text("OUTSIDE")
    (ws(app, c, "key")).symlink_to(out / "key")
    (ws(app, c, "dir")).symlink_to(out)
    for name, args in (("fs_read", {"path": "key"}), ("fs_read", {"path": "dir/key"}), ("fs_search", {"pattern": "OUT"}), ("fs_list", {"depth": 4}),
                       ("fs_write", {"path": "dir/new", "content": "x"}), ("fs_write", {"path": "key", "content": "x", "overwrite": True})):
        assert "OUTSIDE" not in str(call(app, c["director"], name, **args)[0])
    assert (out / "key").read_text() == "OUTSIDE" and [p.name for p in out.iterdir()] == ["key"]


@links
def test_a_link_that_stays_inside_still_reads_and_permissions_survive_an_edit(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    (ws(app, c, "real.sh")).write_text("echo hi\n")
    (ws(app, c, "real.sh")).chmod(0o755)
    (ws(app, c, "alias.sh")).symlink_to("real.sh")
    assert "echo hi" in call(app, c["director"], "fs_read", path="alias.sh")[0]
    call(app, c["director"], "fs_edit", path="real.sh", old_text="hi", new_text="yo")
    assert (ws(app, c, "real.sh")).stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize("image", ["--env-file=/etc/passwd", "-v=/:/host", "--privileged", "", " python", "a b", "a\n--x", "x" * 300])
def test_an_image_cannot_be_an_option(image):
    with pytest.raises(SandboxError):
        check_image(image)


@pytest.mark.parametrize("image", ["python:3.13", "ghcr.io/owner/name:tag", "localhost:5000/a/b@sha256:" + "0" * 64, "wardroom-sandbox:latest"])
def test_ordinary_images_are_accepted(image):
    assert check_image(image) == image


@links
def test_a_deploy_packs_the_source_and_nothing_a_link_points_at(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    out = tmp_path / "outside.txt"
    out.write_text("OUTSIDE")
    site = ws(app, c, "site")
    (site / "sub").mkdir(parents=True)
    (site / "node_modules").mkdir()
    (site / "node_modules" / "x").write_text("no")
    (site / "index.html").write_text("<h1>hi")
    (site / "sub" / "a.txt").write_text("a")
    (site / "alias").symlink_to("index.html")
    (site / "bad").symlink_to(out)
    sent = []

    async def capture(method, path, **kw):
        if method == "PUT":                   # it asks first whether it is Stoa that it talks to
            sent.append(kw["data"].read())
        return {}
    stoa = Stoa(app.cfg)
    stoa._call = capture
    asyncio.run(stoa.deploy("demo", site.resolve(), {"kind": "static"}))
    with tarfile.open(fileobj=io.BytesIO(sent[0])) as tar:
        members = {m.name: m for m in tar.getmembers()}
        assert set(members) == {"./index.html", "./sub", "./sub/a.txt", "./alias", "./bad"}
        assert members["./bad"].issym() and tar.extractfile("./index.html").read() == b"<h1>hi"
    assert b"OUTSIDE" not in b"".join(sent)


def test_a_search_that_would_never_end_is_stopped_and_holds_nobody_up(tmp_path, monkeypatch):
    from wardroom import search
    app = make_app(tmp_path)
    c = crew(app)
    (ws(app, c) / "sub").mkdir()
    (ws(app, c) / "sub" / "a.txt").write_text("nothing\nfound é here\n", encoding="utf-8")
    (ws(app, c) / "bad.txt").write_text("a" * 60 + "!")
    assert call(app, c["worker"], "fs_list")[0].startswith("sub/\nsub/a.txt")
    assert "invalid regular expression" in call(app, c["worker"], "fs_search", pattern="(")[0]
    assert call(app, c["worker"], "fs_search", pattern="f.und é")[0] == "sub/a.txt:2: found é here"
    assert call(app, c["worker"], "fs_search", pattern="found", path="sub", glob="*.txt")[0] == "sub/a.txt:2: found é here"
    assert call(app, c["worker"], "fs_search", pattern="found", glob="*.py")[0] == "No matches."
    monkeypatch.setattr(search, "SECONDS", 1)

    async def both():
        began, late = time.monotonic(), 0.0
        task = asyncio.create_task(tools.execute(app, app.store.agent_row(c["worker"]), "fs_search", {"pattern": "(a+)+$"}))
        while not task.done():
            before = time.process_time()                     # of this process: what else the machine does is not counted
            await asyncio.sleep(0.01)
            late = max(late, time.process_time() - before)
        return await task, time.monotonic() - began, late
    (text, is_error), took, late = asyncio.run(both())
    assert is_error and "took too long" in text and took < 10 and late < 0.5
