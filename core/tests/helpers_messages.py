"""A stand-in for the Messages API that holds a request to the documented rules of on-demand compaction, preserved thinking,
mid-conversation system messages, the context window and the prompt cache (not a test module).

From https://platform.claude.com/docs/en/build-with-claude/ : compaction-on-demand, compaction-keep-recent-turns,
compaction-thinking-blocks, preserved-thinking/prefix-checks, mid-conversation-system-messages, prompt-caching,
refusals-and-fallback/server-side-fallback/responses and /troubleshooting.

It is a model of what is written there. Where the documentation leaves something open it takes the stricter reading, and the
real API may differ from it all the same.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

from aiohttp import web

from test_live_provider import sse

ON_DEMAND, THRESHOLD, BINDING = "compact-2026-09-04", "compact-2026-01-12", "thinking-binding-controls-2026-08-01"
FALLBACK = "server-side-fallback-2026-07-01"
THINKING = ("thinking", "redacted_thinking")


class Refused(Exception):
    def __init__(self, message: str, code: str | None = None, status: int = 400):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


def digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]


def blocks_of(m: dict) -> list[dict]:
    return [{"type": "text", "text": m["content"]}] if isinstance(m["content"], str) else m["content"]


def text_of(blocks: list[dict]) -> str:
    return "\n".join(str(b.get("text") or b.get("content") or "") for b in blocks)


class StrictAPI:
    """`reply(n, body)` gives the blocks of the nth answer: a string, or a list of blocks; it may raise Refused, or return
    (blocks, stop_reason). `base` tokens are the system prompt and the tools; a character of a message is `scale` tokens."""

    def __init__(self, reply: Callable[[int, dict], Any], *, window: int = 1_000_000, scale: float = 0.4, base: int = 5_000,
                 knows: tuple[str, ...] = (ON_DEMAND, THRESHOLD, FALLBACK), ignores_compaction: bool = False, rejects_unknown_betas: bool = True):
        self.reply, self.window, self.scale, self.base, self.knows = reply, window, scale, base, knows
        self.ignores_compaction, self.rejects_unknown_betas = ignores_compaction, rejects_unknown_betas
        self.summary: Callable[[int, dict], Any] = lambda n, body: f"Summary {n}: the work goes on."
        self.seen: list[dict] = []              # bodies that were answered
        self.refused: list[str] = []            # why the others were not
        self.dropped: list[str] = []            # thinking that no longer matched what came before it
        self.checked = 0                        # thinking blocks that did
        self.turns = self.summaries = 0
        self.clock = 0.0
        self.account = ""                       # whose credential the request in hand came with: every key is an account of its own
        self.accounts: list[str] = []           # ... and those of all that were answered
        self.answers: dict[str, Callable[[dict], tuple[int, str] | None]] = {}       # account -> what goes wrong for it
        self.foreign: list[str] = []            # thinking of another account, which is left out without an error
        self.foreign_summary = Refused("the block's signature is not valid", "compaction_signature_invalid")         # or None: it is taken
        self.usages: list[dict] = []
        self.cache: dict[str, tuple[float, int]] = {}       # what an entry ends at -> (when it runs out, how long it lives)
        self._signed: dict[str, dict] = {}
        self.url, self._runner = "", None

    # ------------------------------------------------------------------ the rules
    def _check(self, body: dict, betas: list[str]) -> None:
        unknown = [b for b in betas if b.startswith(("compact-", "server-side-")) and b not in self.knows]
        if unknown and self.rejects_unknown_betas:
            raise Refused(f"Unexpected value(s) `{unknown[0]}` for the `anthropic-beta` header")
        ask, messages = body.get("compaction"), body["messages"]
        if "fallbacks" in body and (FALLBACK not in betas or FALLBACK not in self.knows):
            raise Refused("fallbacks: Extra inputs are not permitted")
        marks = [b for part in (body.get("system") or [], body.get("tools") or [], *(blocks_of(m) for m in messages)) for b in part if b.get("cache_control")]
        if len(marks) + bool(body.get("cache_control")) > 4:
            raise Refused("A maximum of 4 blocks with cache_control may be provided")
        for i, m in enumerate(messages):
            self._message(i, m, betas)
        if ask is None and messages and messages[-1]["role"] == "assistant" and "server" not in str(blocks_of(messages[-1])[-1].get("type")):
            raise Refused("This model does not support assistant message prefill. The conversation must end with a user message.")
        if ask is not None and not self.ignores_compaction:
            if ON_DEMAND not in self.knows:
                raise Refused("compaction: Extra inputs are not permitted")
            if ON_DEMAND not in betas:
                raise Refused(f"The `compaction` parameter requires anthropic-beta: {ON_DEMAND}")
            if ask.get("type") != "summarize" or set(ask) - {"type", "instructions"}:
                raise Refused("compaction: invalid")
            if "instructions" in ask and not 0 < len(ask["instructions"].strip()) <= 16_384:
                raise Refused("compaction.instructions: must have 1 to 16384 characters")
            for field in ("context_management", "stop_sequences"):
                if field in body:
                    raise Refused(f"compaction: cannot be combined with `{field}`")
            if "format" in (body.get("output_config") or {}) or (body.get("tool_choice") or {}).get("type") in ("any", "tool"):
                raise Refused("compaction: cannot be combined with output controls")
            if not any(m["role"] in ("user", "assistant") and m["content"] for m in messages):
                raise Refused("nothing to summarize", "compaction_nothing_to_summarize")
        self._summaries(messages, betas, body)
        self._tool_calls(messages, ask is not None)
        for i, m in enumerate(messages):
            if m["role"] == "system":
                before = next((x for x in reversed(messages[:i]) if x["role"] != "system"), None)
                after = next((x for x in messages[i + 1:] if x["role"] != "system"), None)
                if before is None or before["role"] != "user" or (after is not None and after["role"] != "assistant"):
                    raise Refused(f"messages.{i}: role 'system' is not allowed at this position")

    def _message(self, i: int, m: dict, betas: list[str]) -> None:
        blocks, types = blocks_of(m), [b.get("type") for b in blocks_of(m)]
        if any(b.get("type") == "text" and not b.get("text", "").strip() for b in blocks):
            raise Refused(f"messages.{i}: text content blocks must be non-empty")
        if "tool_result" in types and "text" in types[:len(types) - types[::-1].index("tool_result")]:
            raise Refused(f"messages.{i}: `tool_result` blocks must come first")
        if "fallback" not in types:
            return
        n = types.index("fallback")
        if FALLBACK not in betas or FALLBACK not in self.knows:
            raise Refused(f"messages.{i}.content.{n}: Input tag 'fallback' found using 'type' does not match any of the expected tags: 'text'")
        if any(set(b) != {"type", "from", "to", "trigger"} for b in blocks if b["type"] == "fallback"):
            raise Refused(f"messages.{i}.content.{n}.fallback.from: Field required")
        last = len(types) - 1 - types[::-1].index("fallback")
        if any(t in ("thinking", "redacted_thinking", "connector_text", "tool_use") for t in types[:last]):
            raise Refused(f"messages.{i}: blocks of the declined model before a `fallback` block must be left out")

    def _summaries(self, messages: list[dict], betas: list[str], body: dict) -> None:
        found = [(i, n, b) for i, m in enumerate(messages) for n, b in enumerate(blocks_of(m)) if b.get("type") == "compaction"]
        signed = [f for f in found if f[2].get("signature")]
        if found and not signed:
            if THRESHOLD not in betas:
                raise Refused("messages: an unsigned `compaction` block needs context_management", "compaction_content_mismatch")
            return
        if signed and ON_DEMAND not in betas:
            raise Refused(f"messages.{signed[0][0]}.content.{signed[0][1]}: Input tag 'compaction' found using 'type' does not match any of the expected tags")
        if signed and "context_management" in body:
            raise Refused("context_management: cannot be used on a request that carries a signed compaction block")
        if len(found) > 1:
            raise Refused("messages: only one `compaction` block is allowed")
        for i, n, b in signed:
            if (i, n) != (0, 0):
                raise Refused("messages: the `compaction` block must come first", "compaction_block_misplaced")
            made = self._signed.get(b["signature"])
            if made is None:
                raise Refused("the block's signature is not valid", "compaction_signature_invalid")
            if made.get("account", "") != self.account and self.foreign_summary:
                raise self.foreign_summary
            extra = set(b) - {"type", "content", "signature", "cache_control"}
            if extra:
                raise Refused(f"messages.0.content.0.compaction.{sorted(extra)[0]}: Extra inputs are not permitted")
            if b["content"] != made["content"]:
                raise Refused("the block's content was changed", "compaction_content_mismatch")

    @staticmethod
    def _tool_calls(messages: list[dict], summarise: bool) -> None:
        open_calls: list[str] = []
        for i, m in enumerate(messages):
            blocks = blocks_of(m)
            if m["role"] == "user":
                given = [b["tool_use_id"] for b in blocks if b.get("type") == "tool_result"]
                if any(g not in open_calls for g in given):
                    raise Refused(f"messages.{i}: unexpected `tool_use_id` found in `tool_result` blocks")
                if set(open_calls) - set(given):
                    raise Refused(f"messages.{i}: `tool_use` ids were found without `tool_result` blocks immediately after")
                open_calls = []
            elif m["role"] == "assistant":
                if open_calls:
                    raise Refused(f"messages.{i}: `tool_use` ids were found without `tool_result` blocks immediately after")
                if not blocks:
                    raise Refused(f"messages.{i}: content must not be empty")
                open_calls = [b["id"] for b in blocks if b.get("type") == "tool_use"]
        if open_calls:
            raise Refused("compaction: the last assistant turn has a tool call without its result" if summarise else "messages: a tool call has no result")

    # ------------------------------------------------------------------ what a thinking block is bound to
    def _walk(self, body: dict) -> tuple[str, list[str], str | None, list[str]]:
        """Follow the conversation: (its state at the end, the state after every block, the last thinking, what does not hold).
        A signed summary stands for the state its messages ended in. A kept message in the same role as the last summarised
        one, or a system message, would have been part of that one: here it begins a message, so nothing after it matches."""
        state = digest("start", [b["text"] for b in body.get("system") or []], [{k: v for k, v in t.items() if k != "cache_control"} for t in body.get("tools") or []])
        role, last, after, broken, salt = None, None, [], [], ""
        for i, m in enumerate(body["messages"]):
            blocks = blocks_of(m)
            if i == 0 and blocks and blocks[0].get("type") == "compaction" and blocks[0].get("signature"):
                state, role, blocks = self._signed[blocks[0]["signature"]]["state"], None, blocks[1:]
                salt = m["content"][0]["signature"]          # the cache knows what was sent, not what it stands for
                after.append(digest(salt, state))
                if not blocks:
                    continue
            joined = m["role"] == role or (m["role"] == "system" and role is not None)
            if not joined:
                state = digest(state, "message", m["role"])
                role = m["role"]
            for n, b in enumerate(blocks):
                if b.get("type") in THINKING:
                    made = self._signed.get(b.get("signature"))
                    if made is None:
                        raise Refused(f"messages.{i}.content.{n}: Invalid `signature` in `thinking` block")
                    if made.get("account", "") != self.account:
                        self.foreign.append(b["signature"])
                    elif made["state"] != state or (last is not None and made["last"] != last):
                        broken.append(f"messages.{i}.content.{n}")
                    else:
                        last = b["signature"]
                        self.checked += 1
                else:
                    state = digest(state, m["role"], {k: v for k, v in b.items() if k != "cache_control"})
                after.append(digest(salt, state) if salt else state)
        return state, after, last, broken

    # ------------------------------------------------------------------ size, cache, price
    def size(self, body: dict) -> int:
        return self.base + int(self.scale * sum(len(json.dumps({k: v for k, v in b.items() if k != "signature"}, ensure_ascii=False))
                                                for m in body["messages"] for b in blocks_of(m)))

    def _cached(self, body: dict, after: list[str], total: int) -> dict:
        """What of the input came from the cache, and what was written to it. One entry for each request, at its end."""
        same = (self.account, body["model"], json.dumps(body.get("thinking"), sort_keys=True), json.dumps(body.get("output_config"), sort_keys=True))
        lives = 3600 if (body.get("cache_control") or {}).get("ttl") == "1h" else 300
        steps = [digest(same, a) for a in after]
        hit = next((s for s in reversed(steps[-20:]) if s in self.cache and self.cache[s][0] > self.clock), None)
        read = 0
        if hit:
            until, length, tokens = self.cache[hit][0], self.cache[hit][1], self.sizes[hit]
            self.cache[hit] = (self.clock + length, length)
            read = tokens
        self.cache[steps[-1]] = (self.clock + lives, lives)
        self.sizes[steps[-1]] = total
        written = max(0, total - read)
        return {"input_tokens": 0, "cache_read_input_tokens": read, "cache_creation_input_tokens": written,
                "cache_creation": {"ephemeral_1h_input_tokens": written if lives == 3600 else 0, "ephemeral_5m_input_tokens": written if lives == 300 else 0}}

    sizes: dict[str, int] = {}

    # ------------------------------------------------------------------ answering
    def answer(self, body: dict, betas: list[str]) -> bytes:
        self._check(body, betas)
        asked = body.get("compaction") is not None and not self.ignores_compaction
        state, after, last, broken = self._walk(body)
        if broken:
            if ((body.get("thinking") or {}).get("block_binding") or {}).get("prefix_mismatch_behavior") != "drop_block" or BINDING not in betas:
                raise Refused(f"{broken[0]}: Invalid `signature` in `thinking` block. The block is bound to a different conversation.")
            self.dropped += broken
        total = self.size(body)
        if total > self.window:
            raise Refused(f"prompt is too long: {total} tokens > {self.window} maximum")
        used = self._cached(body, after, total)
        if asked:
            self.summaries += 1
            made = self.summary(self.summaries, body)
            made, stop = made if isinstance(made, tuple) else (made, "compaction")
            if stop == "compaction" and total + 2000 > self.window:
                made, stop = None, "model_context_window_exceeded"
            content = []
            if stop == "compaction":
                signature = digest("summary", state, made, self.summaries)
                self._signed[signature] = {"state": state, "content": made, "account": self.account}
                content = [{"type": "compaction", "content": made, "signature": signature}]
            nothing = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
            usage = {**nothing, "iterations": [{"type": "compaction", **used, "output_tokens": 500}]}
        else:
            self.turns += 1
            made = self.reply(self.turns, body)
            made, stop = made if isinstance(made, tuple) else (made, None)
            content = [{"type": "text", "text": made}] if isinstance(made, str) else list(made)
            stop = stop or ("tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn")
            signature = digest("thinking", state, last, self.turns)
            self._signed[signature] = {"state": digest(state, "message", "assistant"), "last": last, "account": self.account}        # the answer is a message of its own
            thought = {"type": "thinking", "thinking": f"Thought {self.turns}.", "signature": signature}
            ahead = 1 + max((i for i, b in enumerate(content) if b["type"] == "fallback"), default=-1)
            if ahead:                     # the model that took over thinks after it, and is bound to what is sent back of what is before
                for b in content[:ahead]:
                    if b["type"] in ("fallback", "text"):
                        self._signed[signature]["state"] = digest(self._signed[signature]["state"], "assistant", b)
            content = [*content[:ahead], thought, *content[ahead:]]
            usage = {**used, "output_tokens": 100, "iterations": [{"type": "message", **used, "output_tokens": 100}]}
        self.seen.append(body)
        self.accounts.append(self.account)
        self.usages.append(usage)
        return self._stream(body["model"], content, stop, usage)

    @staticmethod
    def _stream(model: str, content: list[dict], stop: str, usage: dict) -> bytes:
        events: list[dict] = [{"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [],
                                                                    "stop_reason": None, "stop_sequence": None, "usage": {**usage, "output_tokens": 0}}}]
        for i, b in enumerate(content):
            start, deltas = dict(b), []
            if b["type"] == "thinking":
                start = {"type": "thinking", "thinking": "", "signature": ""}
                deltas = [{"type": "thinking_delta", "thinking": b["thinking"]}, {"type": "signature_delta", "signature": b["signature"]}]
            elif b["type"] == "text":
                start, deltas = {"type": "text", "text": ""}, [{"type": "text_delta", "text": b["text"]}]
            elif b["type"] == "tool_use":
                start, deltas = {**b, "input": {}}, [{"type": "input_json_delta", "partial_json": json.dumps(b["input"])}]
            events += [{"type": "content_block_start", "index": i, "content_block": start},         # a summary arrives whole
                       *({"type": "content_block_delta", "index": i, "delta": d} for d in deltas), {"type": "content_block_stop", "index": i}]
        events += [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                    "usage": {k: v for k, v in usage.items() if k != "cache_creation"}}, {"type": "message_stop"}]
        return sse(*events)

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.json()
        betas = [b.strip() for b in request.headers.get("anthropic-beta", "").split(",") if b.strip()]
        self.account = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ")
        wrong = self.answers.get(self.account, lambda body: None)(body)
        if wrong:
            self.refused.append(wrong[1])
            return web.json_response({"type": "error", "error": {"type": "an_error", "message": wrong[1]}}, status=wrong[0], headers={"x-should-retry": "false"})
        try:
            return web.Response(body=self.answer(body, betas), content_type="text/event-stream")
        except Refused as e:
            self.refused.append(e.message)
            kind = "overloaded_error" if e.status == 529 else "invalid_request_error"
            return web.json_response({"type": "error", "error": {"type": kind, "message": e.message, **({"details": {"error_code": e.code}} if e.code else {})}},
                                     status=e.status, headers={"x-should-retry": "false"})

    async def __aenter__(self) -> "StrictAPI":
        self.sizes = {}
        app = web.Application(client_max_size=64 << 20)
        app.router.add_post("/v1/messages", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._runner.cleanup()


def tool(n: int, name: str = "list_tasks", **args: Any) -> dict:
    return {"type": "tool_use", "id": f"toolu_{n}", "name": name, "input": args}
