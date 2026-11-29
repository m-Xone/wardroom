"""Shared helpers for the model-endpoint tests (not a test module). Every value here is an obvious fake; nothing
in these tests reads a credential, a settings file or a variable that belongs to the machine they run on."""
from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config  # noqa: E402
from wardroom.api import create_app  # noqa: E402
from wardroom.app import App  # noqa: E402

from helpers_lineage import http  # noqa: E402
from test_live_provider import isolate, sse  # noqa: E402

OPUS, SONNET, HAIKU, FABLE = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"
FAKE_TOKEN = "fake-token-0000-not-a-real-credential"
FAKE_HEADER = "fake-header-value-1111"
FAKE_FILE_TOKEN = "fake-token-2222-from-the-fake-claude-file"
GATEWAY = "https://gateway.example.com"

# Variables this feature gives a meaning to, or that the SDK and the HTTP stack read. Cleared before each test so
# that what the machine happens to have set can neither leak into a test nor be asserted on.
AMBIENT = ("ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
           "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL", "ANTHROPIC_MODEL", "CLAUDE_CONFIG_DIR",
           "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "all_proxy", "no_proxy",
           "SSL_CERT_FILE", "E_PLAIN", "E_TOKEN", "E_KEPT", "E_FROM_FILE", "E_FILE_TOKEN")


def clean(monkeypatch, tmp_path: Path) -> Path:
    """No ambient credentials, no ambient endpoint variables, and a home directory that is an empty temporary
    folder (so the default place for Claude Code's settings is under it). Returns that home directory."""
    isolate(monkeypatch, tmp_path)
    for name in AMBIENT:
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "empty-home"


def make_cfg(tmp_path: Path, mode: str = "mock") -> config.Config:
    return replace(config.load(), home=tmp_path / "home", llm_mode=mode, docker="docker-not-installed-for-tests",
                   stoa_url="http://127.0.0.1:1")


def make_api(tmp_path: Path, monkeypatch, mode: str = "mock"):
    """The real ASGI app without the runtime, in a clean environment: (api, core App)."""
    clean(monkeypatch, tmp_path)
    api = create_app(make_cfg(tmp_path, mode))

    async def no_stoa():           # each request of a test runs in a loop of its own; a real client would outlive it
        return None

    api.state.core.stoa.health = no_stoa
    return api, api.state.core


def req(api, method: str, path: str, body: dict | None = None):
    return asyncio.run(http(api, method, path, body))


def patch(api, endpoint: dict, **other):
    """PATCH /api/settings {"endpoint": …}: (status, body)."""
    return req(api, "PATCH", "/api/settings", {"endpoint": endpoint, **other})


def endpoint_of(api) -> dict:
    status, out = req(api, "GET", "/api/settings")
    assert status == 200
    return out["endpoint"]


def env_row(api, name: str) -> dict | None:
    return next((row for row in endpoint_of(api)["env"] if row["name"] == name), None)


def claude_file(folder: Path, env: object = None, text: str | None = None, **more) -> Path:
    """A stand-in for Claude Code's settings.json, with fake values, in a temporary folder."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "settings.json"
    path.write_text(text if text is not None else json.dumps({"env": env, **more}), encoding="utf-8")
    return path


def files_holding(root: Path, needle: str, skip: tuple[str, ...] = ()) -> list[str]:
    """Every file under `root` whose bytes contain `needle` (the database and its journal included)."""
    found = []
    for path in root.rglob("*"):
        if path.is_file() and path.name not in skip and needle.encode() in path.read_bytes():
            found.append(str(path.relative_to(root)))
    return found


def text_stream(model: str, text: str = "Hello from the fake API.") -> bytes:
    """A complete streamed reply with one text block, as the Messages API would send it, naming `model`."""
    return sse(
        {"type": "message_start", "message": {"id": "msg_fake", "type": "message", "role": "assistant", "model": model,
                                              "content": [], "stop_reason": None, "stop_sequence": None,
                                              "usage": {"input_tokens": 1000, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 200}},
        {"type": "message_stop"})


class FakeAPI:
    """A local stand-in for the Messages API. Records (body, lower-cased headers) of every request it receives."""

    def __init__(self, reply_model: str = OPUS, status: int = 200):
        self.reply_model, self.status = reply_model, status
        self.seen: list[tuple[dict, dict]] = []
        self.url = ""
        self._runner: web.AppRunner | None = None

    async def _handle(self, request: web.Request):
        self.seen.append((await request.json(), {k.lower(): v for k, v in request.headers.items()}))
        if self.status != 200:
            return web.json_response({"type": "error", "error": {"type": "authentication_error", "message": "refused"}},
                                     status=self.status)
        return web.Response(body=text_stream(self.reply_model), content_type="text/event-stream")

    async def __aenter__(self) -> "FakeAPI":
        app = web.Application()
        app.router.add_post("/v1/messages", self._handle)
        app.router.add_post("/gw/v1/messages", self._handle)          # the same API behind a path prefix
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc) -> None:
        await self._runner.cleanup()

    @property
    def models(self) -> list[str]:
        return [body["model"] for body, _ in self.seen]


def started(tmp_path: Path, monkeypatch, scenario, mode: str = "live", clean_first: bool = True) -> None:
    """Run `scenario(app)` against a started App (runtime included) in a clean environment."""
    if clean_first:
        clean(monkeypatch, tmp_path)

    async def main():
        app = App(make_cfg(tmp_path, mode))
        await app.start()
        try:
            await scenario(app)
        finally:
            await app.stop()
    asyncio.run(main())
