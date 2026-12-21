"""LiveProvider against a local fake of the Messages API: request shape, stream parsing, block replay, negotiation."""
from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config, prompts, tools  # noqa: E402
from wardroom.llm import LiveProvider, LLMError, LLMRequest  # noqa: E402


def sse(*events: dict) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


STREAM = sse(
    {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                                          "content": [], "stop_reason": None, "stop_sequence": None,
                                          "usage": {"input_tokens": 12, "output_tokens": 1, "cache_read_input_tokens": 900,
                                                    "cache_creation_input_tokens": 40}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Plan the write."}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig-abc"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Writing "}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "the file."}},
    {"type": "content_block_stop", "index": 1},
    {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "fs_write", "input": {}}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"path": "a.txt",'}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": ' "content": "hi"}'}},
    {"type": "content_block_stop", "index": 2},
    {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 31}},
    {"type": "message_stop"},
)


def request_for(model: str = "claude-opus-5-5") -> LLMRequest:
    return LLMRequest(model=model, effort="high", system=prompts.system_blocks("engineer"), tools=tools.tool_list("crew"),
                      messages=[{"role": "user", "content": [{"type": "text", "text": "write a.txt"}]},
                                {"role": "system", "content": "Operator update: be terse."}],
                      tail_ttl="5m")


def isolate(monkeypatch, tmp_path, **env):
    """No ambient credentials: no env vars, and no `ant auth login` profile from the real home directory."""
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_CONFIG_DIR",
                 "ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_ORGANIZATION_ID", "ANTHROPIC_IDENTITY_TOKEN",
                 "ANTHROPIC_IDENTITY_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    empty = tmp_path / "empty-home"
    empty.mkdir(exist_ok=True)
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(empty))
    for name, value in env.items():
        monkeypatch.setenv(name, value)


def serve(handler, scenario, tmp_path, monkeypatch, env=None):
    async def main():
        app = web.Application()
        app.router.add_post("/v1/messages", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        isolate(monkeypatch, tmp_path, **({"ANTHROPIC_API_KEY": "test-key"} if env is None else env))
        monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{port}")
        try:
            await scenario(LiveProvider(replace(config.load(), home=tmp_path)))
        finally:
            await runner.cleanup()
    asyncio.run(main())


def test_request_shape_stream_and_replay(tmp_path, monkeypatch):
    seen: list[tuple[dict, dict]] = []

    async def handler(request: web.Request):
        seen.append((await request.json(), dict(request.headers)))
        return web.Response(body=STREAM, content_type="text/event-stream")

    async def scenario(provider: LiveProvider):
        deltas: list[tuple] = []
        res = await provider.complete(request_for(), lambda *a: deltas.append(a))
        assert res.stop_reason == "tool_use"
        assert [b["type"] for b in res.content] == ["thinking", "text", "tool_use"]
        assert res.content[0]["signature"] == "sig-abc" and res.content[0]["thinking"] == "Plan the write."
        assert res.content[1]["text"] == "Writing the file."
        assert res.content[2] == {"type": "tool_use", "id": "toolu_1", "name": "fs_write", "input": {"path": "a.txt", "content": "hi"}}
        assert res.usage["cache_read_input_tokens"] == 900 and res.usage["output_tokens"] == 31
        assert ("thinking" in {d[1] for d in deltas}) and ("text" in {d[1] for d in deltas})
        assert any(d[1] == "tool_input" and d[3] == "fs_write" for d in deltas)

        body, headers = seen[0]
        assert body["model"] == "claude-opus-5-5" and body["stream"] is True and body["max_tokens"] == 64000
        # Two cached system blocks (shared crew constitution, then the role), both on the 1-hour TTL.
        assert [b["cache_control"] for b in body["system"]] == [{"type": "ephemeral", "ttl": "1h"}] * 2
        assert body["system"][0]["text"] == prompts.CREW_COMMON
        assert body["cache_control"] == {"type": "ephemeral"}
        assert body["thinking"]["type"] == "adaptive" and body["thinking"]["display"] == "summarized"
        assert body["output_config"] == {"effort": "high"}
        assert body["fallbacks"] == "default"
        assert "context_management" not in body and "compaction" not in body          # asked for when it is time (test_compaction.py)
        custom = [t for t in body["tools"] if "type" not in t]
        assert custom and all(t["eager_input_streaming"] is True for t in custom)
        assert [t["type"] for t in body["tools"] if "type" in t] == ["web_search_20260209", "web_fetch_20260209"]
        assert body["messages"][1] == {"role": "system", "content": "Operator update: be terse."}
        betas = headers.get("anthropic-beta", "")
        for beta in ("compact-2026-09-04", "server-side-fallback-2026-07-01", "thinking-binding-controls-2026-08-01"):
            assert beta in betas

        # The assistant content must replay verbatim in the next request (this is what preserves thinking + cache).
        follow = request_for()
        follow.messages = follow.messages[:1] + [
            {"role": "assistant", "content": res.content},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}]}]
        await provider.complete(follow, lambda *a: None)
        assert seen[1][0]["messages"][1]["content"] == res.content
        # The static prefix is byte-identical between the two requests.
        assert json.dumps(seen[0][0]["tools"]) == json.dumps(seen[1][0]["tools"])
        assert json.dumps(seen[0][0]["system"]) == json.dumps(seen[1][0]["system"])

    serve(handler, scenario, tmp_path, monkeypatch)


def test_optional_features_are_negotiated(tmp_path, monkeypatch):
    bodies: list[dict] = []

    async def handler(request: web.Request):
        body = await request.json()
        bodies.append(body)
        if "fallbacks" in body:
            return web.json_response({"type": "error", "error": {"type": "invalid_request_error",
                                                                  "message": "fallbacks: not supported for this model"}}, status=400)
        if any(m["role"] == "system" for m in body["messages"]):
            return web.json_response({"type": "error", "error": {"type": "invalid_request_error",
                                                                  "message": "role 'system' is not supported on this model"}}, status=400)
        return web.Response(body=STREAM, content_type="text/event-stream")

    async def scenario(provider: LiveProvider):
        res = await provider.complete(request_for("claude-sonnet-5-5"), lambda *a: None)
        assert res.stop_reason == "tool_use" and len(bodies) == 3
        final = bodies[-1]
        assert "fallbacks" not in final
        assert final["messages"][1]["role"] == "user" and "<system-notice>" in final["messages"][1]["content"][0]["text"]
        assert "thinking" in final and final["thinking"]["block_binding"]      # unrelated features survive
        # The lesson is remembered per model: the next call goes straight through.
        await provider.complete(request_for("claude-sonnet-5-5"), lambda *a: None)
        assert len(bodies) == 4

    serve(handler, scenario, tmp_path, monkeypatch)


def test_errors_are_classified(tmp_path, monkeypatch):
    async def handler(request: web.Request):
        return web.json_response({"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}, status=401)

    async def scenario(provider: LiveProvider):
        try:
            await provider.complete(request_for(), lambda *a: None)
        except LLMError as e:
            assert e.kind == "auth" and not e.retryable
        else:
            raise AssertionError("expected LLMError")

    serve(handler, scenario, tmp_path, monkeypatch)


def test_credential_order_oauth_fallback_and_passthrough(tmp_path, monkeypatch):
    """Saved API key > saved OAuth token > the environment's OAuth. OAuth goes out as a bearer token with the
    OAuth beta flag; an API key goes out without it. Nothing configured is a clear, actionable auth error."""
    seen: list[dict] = []

    async def handler(request: web.Request):
        seen.append({k.lower(): v for k, v in request.headers.items()})
        return web.Response(body=STREAM, content_type="text/event-stream")

    async def scenario(provider: LiveProvider):
        cfg = provider.cfg
        cfg.api_key_path.parent.mkdir(parents=True, exist_ok=True)

        # 1. Nothing anywhere: no request is attempted, and the message says how to sign in.
        assert provider.credentials()["present"] is False and provider.credentials()["source"] == "none"
        try:
            await provider.complete(request_for(), lambda *a: None)
            raise AssertionError("expected LLMError")
        except LLMError as e:
            assert e.kind == "auth" and "wardroom.ps1 login" in str(e) and not seen

        # 2. OAuth from the environment (what `ant auth login` or ANTHROPIC_AUTH_TOKEN provides): bearer + beta flag.
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "env-oauth-token")
        info = provider.credentials()
        assert (info["present"], info["source"], info["kind"]) == (True, "env", "oauth")
        await provider.complete(request_for(), lambda *a: None)
        assert seen[-1]["authorization"] == "Bearer env-oauth-token" and "x-api-key" not in seen[-1]
        assert "oauth-2025-04-20" in seen[-1]["anthropic-beta"] and "compact-2026-09-04" in seen[-1]["anthropic-beta"]

        # 3. A token pasted into Settings outranks the environment.
        cfg.auth_token_path.write_text("pasted-oauth-token\n", encoding="utf-8")
        assert provider.credentials()["source"] == "token"
        await provider.complete(request_for(), lambda *a: None)
        assert seen[-1]["authorization"] == "Bearer pasted-oauth-token" and "x-api-key" not in seen[-1]
        assert "oauth-2025-04-20" in seen[-1]["anthropic-beta"]

        # 4. An API key is a passthrough: while saved, it wins.
        cfg.api_key_path.write_text("sk-passthrough", encoding="utf-8")
        assert (provider.credentials()["source"], provider.credentials()["kind"]) == ("file", "api_key")
        await provider.complete(request_for(), lambda *a: None)
        # (older SDKs send a key as x-api-key, current ones as a bearer value; either way it is the key, with no OAuth flag)
        sent = seen[-1].get("x-api-key") or seen[-1]["authorization"].removeprefix("Bearer ")
        assert sent == "sk-passthrough" and "oauth-2025-04-20" not in seen[-1]["anthropic-beta"]

        # 5. Removing it falls back to OAuth again, without a restart.
        cfg.api_key_path.unlink()
        await provider.complete(request_for(), lambda *a: None)
        assert seen[-1]["authorization"] == "Bearer pasted-oauth-token"
        for value in ("env-oauth-token", "pasted-oauth-token", "sk-passthrough"):
            assert value not in str(provider.credentials())          # status never echoes a secret

    serve(handler, scenario, tmp_path, monkeypatch, env={})


def test_rejected_oauth_token_points_at_sign_in(tmp_path, monkeypatch):
    async def handler(request: web.Request):
        return web.json_response({"type": "error", "error": {"type": "authentication_error", "message": "OAuth token has expired"}}, status=401)

    async def scenario(provider: LiveProvider):
        try:
            await provider.complete(request_for(), lambda *a: None)
            raise AssertionError("expected LLMError")
        except LLMError as e:
            assert e.kind == "auth" and not e.retryable and "wardroom.ps1 login" in str(e) and "stale-token" not in str(e)

    serve(handler, scenario, tmp_path, monkeypatch, env={"ANTHROPIC_AUTH_TOKEN": "stale-token"})
