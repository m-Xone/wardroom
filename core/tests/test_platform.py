"""Platform behaviour of the core: the Windows event loop, data-directory defaults, Stoa's errors reaching agents.

Run from the repo root:  python -m pytest core/tests -q
"""
from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import time
import urllib.request
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import __main__ as entry  # noqa: E402
from wardroom import config  # noqa: E402
from wardroom.api import create_app  # noqa: E402
from wardroom.stoa_client import Stoa, StoaError  # noqa: E402


def mock_config(tmp_path: Path, **overrides) -> config.Config:
    values = {"home": tmp_path / "home", "llm_mode": "mock", "docker": "docker-not-installed-for-tests",
              "stoa_url": "http://127.0.0.1:1", **overrides}
    return replace(config.load(), **values)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def get_json(url: str) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # never through a system proxy
    with opener.open(url, timeout=20) as response:
        return json.loads(response.read())


# ------------------------------------------------------------------ the event loop on Windows

@pytest.mark.skipif(sys.platform != "win32", reason="the Proactor event loop exists only on Windows")
def test_windows_service_loop_can_spawn_subprocesses(tmp_path: Path) -> None:
    """The real app, served the way `python -m wardroom` serves it on Windows, starts a process from a request."""
    import uvicorn
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def spawn(_request):
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "print(6 * 7)", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, _ = await process.communicate()
        return JSONResponse({"loop": type(asyncio.get_running_loop()).__name__, "code": process.returncode,
                             "out": out.decode().strip()})

    port = free_port()
    app = create_app(mock_config(tmp_path, port=port))
    app.router.routes.insert(0, Route("/spawn-check", spawn))      # ahead of the web app's catch-all
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False,
                                           timeout_graceful_shutdown=3))
    thread = threading.Thread(target=entry.run_on_proactor, args=(server,), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "the server did not start"
            time.sleep(0.05)
        assert get_json(f"http://127.0.0.1:{port}/api/health")["ok"] is True      # the app's own lifespan is running
        assert get_json(f"http://127.0.0.1:{port}/spawn-check") == {"loop": "ProactorEventLoop", "code": 0, "out": "42"}
    finally:
        server.should_exit = True
        thread.join(timeout=30)
    assert not thread.is_alive()


def test_serve_chooses_the_loop_explicitly_on_windows_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    calls: list[tuple] = []
    monkeypatch.setattr(entry, "run_on_proactor", lambda server: calls.append(("proactor", server.config.port)))
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: calls.append(("uvicorn.run", options["port"])))
    cfg = mock_config(tmp_path, port=7791)
    for platform, expected in (("win32", "proactor"), ("linux", "uvicorn.run"), ("darwin", "uvicorn.run")):
        calls.clear()
        monkeypatch.setattr(sys, "platform", platform)
        entry.serve(object(), cfg)
        assert calls == [(expected, 7791)]


# ------------------------------------------------------------------ data directories

def test_default_data_directories_per_platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, local = tmp_path / "u", tmp_path / "local"
    assert config.default_home("wardroom", platform="linux", env={}, home=home) == home / ".local" / "share" / "wardroom"
    assert config.default_home("stoa", platform="linux", env={}, home=home) == home / ".local" / "share" / "stoa"
    assert config.default_home("wardroom", platform="darwin", env={}, home=home) == home / "Library" / "Application Support" / "Wardroom"
    assert config.default_home("stoa", platform="darwin", env={}, home=home) == home / "Library" / "Application Support" / "Stoa"
    assert config.default_home("wardroom", platform="win32", env={"LOCALAPPDATA": str(local)}, home=home) == local / "Wardroom"
    assert config.default_home("stoa", platform="win32", env={}, home=home) == home / "AppData" / "Local" / "Stoa"
    # The variables always win, and the token is looked for in Stoa's directory.
    monkeypatch.setenv("WARDROOM_HOME", str(tmp_path / "w"))
    monkeypatch.setenv("STOA_HOME", str(tmp_path / "s"))
    cfg = config.load()
    assert cfg.home == (tmp_path / "w").resolve() and cfg.stoa_token_path == tmp_path / "s" / "token"
    monkeypatch.delenv("WARDROOM_HOME")
    monkeypatch.delenv("STOA_HOME")
    cfg = config.load()
    assert cfg.home == config.default_home("wardroom").resolve()
    assert cfg.stoa_token_path == config.default_home("stoa") / "token"


# ------------------------------------------------------------------ Stoa's refusals reach the agent verbatim

def test_stoa_error_text_and_status_pass_through_unchanged(tmp_path: Path) -> None:
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    message = ("Previews of sandbox ports need a Linux host and are not available on this one. "
               "Deploy the app instead; deployed apps work on every host.")

    from wardroom.signing import sign
    (tmp_path / "token").write_text("stoa-token")

    async def refuse(request: web.Request) -> web.Response:                         # signed as Stoa signs, so that it is believed
        body = json.dumps({"error": message}).encode()
        signature = sign(b"stoa-token", "answer", request.headers["X-Stoa-Nonce"], f"{request.raw_path} 501", body)
        return web.Response(body=body, status=501, content_type="application/json", headers={"X-Stoa-Sign": signature})

    async def scenario() -> None:
        stoa_app = web.Application()
        stoa_app.router.add_post("/api/previews", refuse)
        server = TestServer(stoa_app)
        await server.start_server()
        client = Stoa(mock_config(tmp_path, stoa_url=f"http://127.0.0.1:{server.port}", stoa_token_path=tmp_path / "token"))
        try:
            with pytest.raises(StoaError) as raised:
                await client.create_preview("wardroom-sbx-th_1-main", 3000, "main:3000")
            # tools.py hands str(error) to the agent and api.py returns it with this status: nothing is reworded.
            assert str(raised.value) == message and raised.value.status == 501
        finally:
            await client.close()
            await server.close()

    asyncio.run(scenario())
