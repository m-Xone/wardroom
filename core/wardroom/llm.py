"""Model providers.

LiveProvider talks to the Claude API. The request shape is built for long-lived agents:

* Frozen `tools` + `system` per agent, with explicit cache breakpoints on the system blocks (1-hour TTL: the crew
  shares one tools+constitution prefix, and agents routinely sleep longer than five minutes between wakes), plus
  top-level automatic caching that follows the growing transcript.
* Transcripts are append-only and replayed verbatim (thinking blocks included), which is what keeps both the
  prompt cache and preserved thinking valid across thousands of turns.
* Summaries of a long session are written by the API when Wardroom asks for one (compaction.py), and take the place of
  what they cover. Where the API does not know that, it summarises by itself at a threshold, as it did before.
* Server-side refusal fallbacks so a classifier false positive doesn't stall a mission.
* Optional features are negotiated: if the API rejects one for a model, it is dropped for that model and the
  request is retried, rather than failing the agent.

MockProvider is a deterministic scripted stand-in used for tests and for exercising the full pipeline offline.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Protocol

from . import models
from .config import Config

if TYPE_CHECKING:
    from .endpoint import Endpoint
    from .own_keys import Credential

DeltaFn = Callable[[int, str, str, "str | None"], None]   # (block index, kind, text, tool name)

SILENT = "[[silent]]"
LOGIN_COMMAND = "the launcher's login command (`.\\wardroom.ps1 login` on Windows, `./wardroom login` on macOS and Linux)"
SIGN_IN_HINT = (f"To fix: run {LOGIN_COMMAND} to sign in with OAuth (no API key needed), "
                "or save a token or API key in Settings.")


class LLMError(Exception):
    def __init__(self, kind: str, message: str, retryable: bool = False, retry_after: float | None = None):
        super().__init__(message)
        self.kind = kind            # auth | rate_limit | overloaded | connection | bad_request | other; of a person's own key also used_up | forbidden | moved
        self.retryable = retryable
        self.retry_after = retry_after


@dataclass
class LLMRequest:
    model: str
    effort: str
    system: list[str]               # stable text blocks, most-shared first
    tools: list[dict]
    messages: list[dict]
    max_tokens: int = 64000
    tail_ttl: str = "5m"            # cache TTL for the conversation tail: "5m" | "1h"
    compact: str = ""               # not a turn: ask for a summary of `messages`, following these instructions
    session: str = ""               # whose session it is; what only its own history cannot have is remembered for it alone
    kept: int = 0                   # how many messages after a leading summary are older than the summary itself
    credential: "Credential | None" = field(default=None, repr=False)      # a person's own (own_keys.py); None: the organization's
    hints: dict = field(default_factory=dict)   # structured context for MockProvider; ignored by LiveProvider


@dataclass
class LLMResult:
    content: list[dict]
    stop_reason: str
    usage: dict
    model: str
    stop_details: dict | None = None


class Provider(Protocol):
    mode: str

    async def complete(self, req: LLMRequest, on_delta: DeltaFn) -> LLMResult: ...
    def credentials(self) -> dict: ...
    def forget(self, user_id: str) -> None: ...          # this person's own key has changed
    def forget_sessions(self, agent_ids: list[str]) -> None: ...          # these agents are deleted


# ------------------------------------------------------------------------------------------------ live

ALL_FEATURES = {"ondemand", "handovers", "earlier_thinking", "compaction", "fallbacks", "binding", "mid_system", "ttl1h", "eager", "summaries"}

# What a 400 message says -> the optional feature to go without before retrying.
CULPRITS = [(re.compile(pattern), feature) for pattern, feature in (
    (r"bound to a different conversation", "earlier_thinking"),       # only where the API could not be told to drop it
    (r"input tag 'fallback'", "handovers"),     # the blocks that say where another model took over
    (r"fallback", "fallbacks"),
    (r"fallback", "handovers"),
    (r"compact", "ondemand"),        # summaries on request; without them, `compaction`: at the API's own threshold
    (r"compact", "compaction"),
    (r"context_management", "compaction"),
    (r"block_binding|thinking-binding", "binding"),
    (r"role '?system|\.role\b", "mid_system"),
    (r"eager_input_streaming", "eager"),
    (r"\bttl\b", "ttl1h"),
    (r"\bdisplay\b", "summaries"))]
# Only what the endpoint says of itself holds for everybody who uses the model. An error about something in `messages`, or one that
# is not plainly of this kind, may come from the state of a single session, and is remembered for that one.
OF_THE_ENDPOINT = re.compile(r"extra inputs are not permitted|unexpected value|not (?:a )?support|unsupported|does(?: not|n't) (?:support|know)|not available|unknown|unrecogni[sz]ed")
OF_THE_SESSION = re.compile(r"\bmessages(?:\.\d|\[|:)|compaction_")
FALLBACK_BETA = "server-side-fallback-2026-07-01"


def is_summary(block: object) -> bool:
    return isinstance(block, dict) and block.get("type") == "compaction"


def without_thinking(m: dict) -> dict:
    return m if m["role"] != "assistant" else {**m, "content": [b for b in m["content"] if b.get("type") not in ("thinking", "redacted_thinking")]}


def has_handover(messages: list[dict]) -> bool:
    return any(m["role"] == "assistant" and any(b.get("type") == "fallback" for b in m["content"]) for m in messages)


def as_named(messages: list[dict]) -> list[dict]:
    """`fallback` blocks were once stored under Python's name for one of their fields, which the API does not know."""
    def named(b: dict) -> dict:
        return {"from" if k == "from_" else k: v for k, v in b.items()} if b.get("type") == "fallback" and "from_" in b else b
    return [{**m, "content": [named(b) for b in m["content"]]} if has_handover([m]) else m for m in messages]


def without_handovers(messages: list[dict]) -> list[dict]:
    """For an endpoint that does not know `fallback` blocks. Thinking may not stand on both sides of one that is missing, so
    what stands before the last of them goes too."""
    last = max((i for i, m in enumerate(messages) if has_handover([m])), default=-1)
    out = [without_thinking(m) if i <= last else m for i, m in enumerate(messages)]
    out = [{**m, "content": [b for b in m["content"] if b.get("type") != "fallback"]} if m["role"] == "assistant" else m for m in out]
    return [m for m in out if m["content"]]


def after_handover(content: list[dict]) -> list[dict]:
    """An answer that another model took over halfway, as it may be sent back: without the first model's thinking, its tool
    calls (which are not to be carried out either) and a search of its that has no result."""
    last = max((i for i, b in enumerate(content) if b.get("type") == "fallback"), default=-1)
    answered = {b.get("tool_use_id") for b in content}
    return [b for i, b in enumerate(content) if i >= last or not (
        b.get("type") in ("thinking", "redacted_thinking", "connector_text", "tool_use") or (b.get("type") == "server_tool_use" and b.get("id") not in answered))]


def taken_over(messages: list[dict]) -> list[dict]:
    """`after_handover` for a whole session: answers were once stored with everything in them, and the tool calls of the first model
    carried out. Their results go as well. No message disappears, so that the roles still take turns."""
    if not has_handover(messages):
        return messages
    out, gone = [], set()
    for m in messages:
        if has_handover([m]):
            content = after_handover(m["content"])
            gone |= {b["id"] for b in m["content"] if b.get("type") == "tool_use"} - {b["id"] for b in content if b.get("type") == "tool_use"}
            m = {**m, "content": content}
        elif gone and m["role"] == "user" and isinstance(m["content"], list):
            content = [b for b in m["content"] if not (b.get("type") == "tool_result" and b.get("tool_use_id") in gone)]
            if len(content) < len(m["content"]):
                m = {**m, "content": content or [{"type": "text", "text": "[Tool calls that another model had made here, and their results, are left out.]"}]}
        out.append(m)
    return out


def quoted(text: str) -> str:
    """Text that goes out in the user's role and is not theirs: it must not be able to end what it stands in, or to pass for an
    item of the work queue."""
    return re.sub(r"<(/?)(item|summary_of_earlier_work|session_context|system-notice)\b", r"&lt;\1\2", text, flags=re.IGNORECASE)


def history(messages: list[dict], signed: bool, bound: bool = True, kept: int = 0) -> list[dict]:
    """The session as this endpoint can take it. A signed summary goes first, as it came, where `signed` summaries are
    understood; elsewhere its text does. The other way round, a summary the API wrote at its own threshold has no
    signature: it goes as text too, and nothing from before it is sent. Thinking from before a summary that is sent as text
    no longer matches what precedes it. The API drops it where it was told to (`bound`); elsewhere it is left out here."""
    def as_text(block: dict) -> dict:
        return {"role": "user", "content": [{"type": "text", "text": (
            "This is not a message from the user. It is the summary of your own earlier work in this session, put here by the system.\n"
            f"<summary_of_earlier_work>\n{quoted(str(block['content']))}\n</summary_of_earlier_work>")}]}
    if signed:
        at = max((i for i, m in enumerate(messages) if m["role"] == "assistant" and any(is_summary(b) and not b.get("signature") for b in m["content"])), default=None)
        if at is None:
            return messages
        blocks = messages[at]["content"]
        n = max((i for i, b in enumerate(blocks) if is_summary(b) and b.get("content")), default=None)
        if n is None:                        # it tried and wrote nothing
            return history([{**m, "content": [b for b in m["content"] if not is_summary(b)]} if i == at else m for i, m in enumerate(messages)], signed)
        rest = [{**messages[at], "content": blocks[n + 1:]}] if blocks[n + 1:] else []
        return [as_text(blocks[n]), *rest, *messages[at + 1:]]
    first = messages[0]["content"] if messages else None
    if not isinstance(first, list) or not first or not is_summary(first[0]) or not first[0].get("signature"):
        return messages
    rest = messages[1:]
    if not bound:
        rest = [m for m in (without_thinking(m) if i < kept else m for i, m in enumerate(rest)) if m["content"]]
    return [as_text(first[0]), *rest]


MAX_OWN_CLIENTS = 32            # people whose client is kept; the longest unused one is let go
# How the API's own messages begin when the account of a key cannot pay. Looked for nowhere else: an endpoint may repeat what it was sent.
USED_UP = ("your credit balance is too low", "you have reached your specified api usage limit", "you have reached your specified workspace api usage limit")
ERROR_TYPES = {"invalid_request_error", "authentication_error", "billing_error", "permission_error", "not_found_error", "request_too_large", "rate_limit_error",
               "timeout_error", "api_error", "overloaded_error"}


def quiet_libraries() -> None:
    """On a shared install what they would log is somebody's: the SDK, asked to (ANTHROPIC_LOG), writes whole conversations and the
    names of accounts. It looks at that once, when it is first imported, so that is now."""
    import anthropic  # noqa: F401
    for name in ("anthropic", "httpx", "httpx2", "httpcore", "httpcore2"):
        logging.getLogger(name).setLevel(logging.WARNING)


class OwnClient:
    """The connection that one person's key is used on."""

    def __init__(self, marker: tuple, client):
        self.marker, self.client = marker, client


def _said(e: BaseException | None) -> tuple[int | None, str | None, str]:
    """(status, type, message) of an error that the API answered with. The type only if it is one there is."""
    body = getattr(e, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    error = error if isinstance(error, dict) else {}
    kind = error.get("type")
    return getattr(e, "status_code", None), kind if isinstance(kind, str) and kind in ERROR_TYPES else None, str(error.get("message") or "")


def in_our_words(e: LLMError, model: str) -> str:
    """What went wrong with a person's own key, for everybody in the thread and the log. Nothing of what the endpoint said is in it:
    that may have the key in it, whole, in part or in another spelling, and the names of the account."""
    status, kind, _ = _said(e.__cause__)
    code = f" ({', '.join(str(x) for x in (status, kind) if x)})" if status or kind else ""
    return {"auth": "The API refused this key", "used_up": "The account of this key cannot pay for more", "rate_limit": "The API limits how fast this key may be used",
            "forbidden": f"The account of the API key that is used here may not do this, for example use the model {model}", "overloaded": "The model API has a problem",
            "connection": "The model endpoint could not be reached", "moved": "This key may not be used any more, or not where model calls go now",
            "bad_request": f"The API rejected the request for {model}", "too_long": f"The session no longer fits the model {model}",
            "unsupported": "The model endpoint does not write summaries on request"}.get(e.kind, "The model call failed") + code


def signed_by(messages: list[dict]) -> str | None:
    """The signature of the summary that a session begins with, if it has one."""
    first = messages[0]["content"] if messages else None
    return first[0].get("signature") if isinstance(first, list) and first and is_summary(first[0]) else None


class TurnedDown:
    """What the API did not take with one credential. What one session's own history is the reason for says nothing about others, and
    what one person's account may not have says nothing about other people's."""

    def __init__(self) -> None:
        self.models: dict[str, set[str]] = {}                      # model -> features
        self.sessions: dict[tuple[str, str], set[str]] = {}        # the same for single sessions: (session, model) -> features
        self.as_text: set[str] = set()                             # signatures of summaries that it does not take

    def drop(self, feature: str, model_id: str, session: str, everybody: bool) -> None:
        if everybody:
            self.models.setdefault(model_id, set()).add(feature)
        elif session:
            self.sessions.setdefault((session, model_id), set()).add(feature)


class LiveProvider:
    mode = "live"

    def __init__(self, cfg: Config, endpoint: "Endpoint | None" = None):
        self.cfg = cfg
        self.endpoint = endpoint        # the user's custom base URL, model names, headers and variables (endpoint.py)
        self._client = None
        self._client_key: tuple | None = None
        self._dropped: dict[str, set[str]] = {}
        self._down = TurnedDown()       # by the API, for the organization's credential
        self._own: OrderedDict[str, OwnClient] = OrderedDict()        # user -> theirs
        self._own_down: dict[str, tuple[tuple, TurnedDown]] = {}      # user -> the same for their key; kept when a client is let go

    # -- credentials -----------------------------------------------------------------------------
    # Resolution order (first match wins). Nothing here ever returns, logs or copies a secret.
    #   1. an API key saved in Settings            (explicit passthrough)
    #   2. an OAuth bearer token saved in Settings (static: Wardroom cannot refresh it)
    #   3. whatever the SDK finds in this environment: ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN, then the
    #      OAuth profile written by `ant auth login`, which the SDK refreshes by itself. This is the normal
    #      way to run without an API key.
    @staticmethod
    def _read(path: Path) -> str | None:
        try:
            value = path.read_text(encoding="utf-8").strip()
            return value or None
        except OSError:
            return None

    def credentials(self) -> dict:
        """Describe the credential the next model call will use, and where it is sent when that is not Anthropic's
        own API: with a custom base URL, the credential and every conversation go to that address."""
        info = self._credential()
        host = self.endpoint.sent_to() if self.endpoint and info["present"] else None
        if host:
            info["detail"] = f"{info['detail'].rstrip('.')}. This credential and every conversation are sent to {host}."
        return info

    def _env_origin(self, name: str) -> str:
        """Where a credential variable comes from: the service's own environment, or one of the user's layers."""
        source = self.endpoint.source_of(name) if self.endpoint else None
        return {"settings": f"{name} set in Settings (environment variables)",
                "claude": f"{name} from Claude Code's settings"}.get(source, f"{name} in the service environment")

    def _credential(self) -> dict:
        if self._read(self.cfg.api_key_path):
            return {"present": True, "source": "file", "kind": "api_key", "detail": "API key saved in Wardroom"}
        if self._read(self.cfg.auth_token_path):
            return {"present": True, "source": "token", "kind": "oauth",
                    "detail": f"OAuth token saved in Wardroom. It is not refreshed: when it expires, sign in with {LOGIN_COMMAND} instead."}
        if os.environ.get("ANTHROPIC_API_KEY"):
            return {"present": True, "source": "env", "kind": "api_key", "detail": self._env_origin("ANTHROPIC_API_KEY")}
        try:
            from anthropic.lib.credentials import CredentialsFile, StaticToken, default_credentials
            found = default_credentials()
        except Exception as e:       # a profile exists but is broken: say so rather than pretending nothing is there
            return {"present": False, "source": "profile", "kind": "oauth",
                    "detail": f"An OAuth sign-in was found but cannot be used ({e}). Run {LOGIN_COMMAND} again."}
        if found is None:
            return {"present": False, "source": "none", "kind": "none",
                    "detail": f"Not signed in. Run {LOGIN_COMMAND} (OAuth), or save a token or API key here."}
        if isinstance(found.provider, StaticToken):
            return {"present": True, "source": "env", "kind": "oauth", "detail": self._env_origin("ANTHROPIC_AUTH_TOKEN")}
        if isinstance(found.provider, CredentialsFile):
            return {"present": True, "source": "profile", "kind": "oauth",
                    "detail": "Signed in with `ant auth login` (OAuth; refreshed automatically)"}
        return {"present": True, "source": "federation", "kind": "oauth", "detail": "Workload identity federation"}

    def _get_client(self):
        import anthropic

        key, token = self._read(self.cfg.api_key_path), self._read(self.cfg.auth_token_path)
        if not key and not token and not os.environ.get("ANTHROPIC_API_KEY"):
            # Left to itself the SDK sends ANTHROPIC_AUTH_TOKEN as a bare bearer token, without the OAuth beta
            # flag; treat it like a pasted token so it goes through the same provider path.
            token = os.environ.get("ANTHROPIC_AUTH_TOKEN") or None
        # The client is rebuilt when the credential changes or when the user's endpoint settings do: the base URL
        # and headers are constructor arguments, and the SDK and its HTTP stack read the environment (a proxy, a CA
        # bundle, a credential variable) when a client is made. The endpoint is known by a counter, never by value.
        version = self.endpoint.version if self.endpoint else 0
        marker = (f"key:{key}" if key else f"token:{token}" if token else "<ambient>", version)
        if self._client is None or marker != self._client_key:
            options = self.endpoint.client_options() if self.endpoint else {}       # base_url, default_headers
            try:
                if key:
                    self._client = anthropic.AsyncAnthropic(api_key=key, max_retries=4, **options)
                elif token:
                    # As a credentials provider (not `auth_token=`), so the SDK adds the OAuth beta header the
                    # API requires for bearer tokens.
                    from anthropic.lib.credentials import StaticToken
                    self._client = anthropic.AsyncAnthropic(credentials=StaticToken(token), max_retries=4, **options)
                else:
                    self._client = anthropic.AsyncAnthropic(max_retries=4, **options)
            except Exception as e:
                raise LLMError("auth", f"Claude credentials could not be loaded ({e}). {SIGN_IN_HINT}") from e
            self._client_key = marker
        return self._client

    def _own_client(self, c: "Credential") -> OwnClient:
        import anthropic

        # Asked again for every request: between the start of a call and one more try its owner may have removed it, or an
        # administrator changed where it would go.
        marker = self._marker(c)
        if not c.valid():
            if c.id in self._own and self._own[c.id].marker[0] == c.version:
                self.forget(c.id)
            raise LLMError("moved", "This key was removed or replaced.")
        if self.endpoint and not self.endpoint.may_send(c.goes_to):
            raise LLMError("moved", "Where model calls go has changed since this key was saved.")
        kept = self._own.pop(c.id, None)
        if kept is None or kept.marker != marker:
            try:
                client = anthropic.AsyncAnthropic(api_key=c.secret, max_retries=4, **(self.endpoint.client_options() if self.endpoint else {}))
                client._client.follow_redirects = False         # to wherever the endpoint says, which nobody agreed to

                async def still_valid(_) -> None:               # the SDK tries again by itself, with waits in between
                    if not c.valid():
                        raise LLMError("moved", "This key was removed or replaced.")
                hooks = client._client.event_hooks
                client._client.event_hooks = {**hooks, "request": [*hooks["request"], still_valid]}
            except Exception as e:                 # a proxy address that cannot be used, for one: not the key's fault
                raise LLMError("connection", f"The model endpoint's settings cannot be used ({type(e).__name__})", retryable=True) from None
            client.auth_token = None               # some versions of the SDK add the service's own from the environment
            kept = OwnClient(marker, client)
        self._own[c.id] = kept
        while len(self._own) > MAX_OWN_CLIENTS:
            self._own.popitem(last=False)          # not closed: a call may still be using it
        return kept

    def _marker(self, c: "Credential") -> tuple:
        return c.version, self.endpoint.version if self.endpoint else 0

    def _turned_down(self, c: "Credential") -> TurnedDown:
        if self._own_down.get(c.id, ((), None))[0] != self._marker(c):
            self._own_down[c.id] = (self._marker(c), TurnedDown())
        return self._own_down[c.id][1]

    def forget(self, user_id: str) -> None:
        self._own.pop(user_id, None)
        self._own_down.pop(user_id, None)

    def forget_sessions(self, agent_ids: list[str]) -> None:
        for down in (self._down, *(d for _, d in self._own_down.values())):
            for key in [k for k in down.sessions if k[0] in agent_ids]:
                del down.sessions[key]

    # -- request shaping -------------------------------------------------------------------------
    def _features(self, model_id: str, down: TurnedDown, session: str = "") -> set[str]:
        m = models.get(model_id)
        feats = set(ALL_FEATURES)
        if not m.fallbacks:
            feats.discard("fallbacks")
        if not m.compaction:
            feats -= {"compaction", "ondemand"}
        if not m.mid_system:
            feats.discard("mid_system")
        return feats - down.models.get(model_id, set()) - down.sessions.get((session, model_id), set())

    def _down_for(self, payer: str) -> TurnedDown:
        """`_turned_down` for whoever only knows whose credential it is (own_keys.whose), and not the key."""
        kept = self._own_down.get(payer) if payer else None
        return self._down if not payer else kept[1] if kept and kept[0][1] == (self.endpoint.version if self.endpoint else 0) else TurnedDown()

    def compacts(self, model_id: str, session: str = "", payer: str = "") -> bool:
        """Whether a summary can be asked for."""
        return "ondemand" in self._features(model_id, self._down_for(payer), session)

    def cannot_compact(self, model_id: str, session: str, payer: str = "") -> None:
        """It was asked for a summary and answered as if it had been a turn. One session may be a special case; two are not."""
        down = self._down_for(payer)
        others = [s for (s, m), dropped in down.sessions.items() if m == model_id and s != session and "ondemand" in dropped]
        down.drop("ondemand", model_id, session, bool(others))

    def cache_ttl(self, model_id: str, wanted: str, session: str = "", payer: str = "") -> str:
        return wanted if "ttl1h" in self._features(model_id, self._down_for(payer), session) else "5m"

    def account(self, version: str = "") -> str:
        """Something that is another one whenever the prompt cache may be another: it belongs to the account of the credential, and to where
        the calls go. `version`: of a person's own key; '' for the organization's credential, which is told by where it is and when that
        was last written. No secret goes into it."""
        def written(path: Path) -> str:
            try:
                return str(path.stat().st_mtime_ns)
            except OSError:
                return ""
        cfg = self.cfg
        whose = [version] if version else [self._credential()["source"], *(written(p) for p in (cfg.api_key_path, cfg.auth_token_path, cfg.env_path))]
        return hashlib.sha256(json.dumps([self.endpoint.destination() if self.endpoint else "", *whose]).encode()).hexdigest()[:12]

    @staticmethod
    def _messages(messages: list[dict], mid_system: bool) -> list[dict]:
        def out_of_place(i: int) -> bool:          # a system message is only taken at the end, or before an answer
            return next((m["role"] for m in messages[i:] if m["role"] != "system"), "") == "user"
        out = []
        for i, m in enumerate(messages):
            if m["role"] == "system" and (not mid_system or out_of_place(i)):
                out.append({"role": "user", "content": [
                    {"type": "text", "text": f"<system-notice>\n{m['content']}\n</system-notice>"}]})
            else:
                out.append(m)
        return out

    def _kwargs(self, req: LLMRequest, feats: set[str], as_text: bool = False) -> dict:
        long_ttl = {"type": "ephemeral", "ttl": "1h"} if "ttl1h" in feats else {"type": "ephemeral"}
        system = [{"type": "text", "text": text, "cache_control": long_ttl} for text in req.system if text]
        tools = []
        for t in req.tools:
            if "type" not in t and "eager" in feats:      # user-defined tool: stream large inputs as generated
                t = {**t, "eager_input_streaming": True}
            tools.append(t)
        thinking: dict = {"type": "adaptive"}
        betas: list[str] = []
        if "summaries" in feats:
            thinking["display"] = "summarized"
        if "binding" in feats:
            # Histories here are append-only, so a mismatch can only follow a model switch or a bug;
            # degrade (drop the unreadable block) instead of failing the agent.
            thinking["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
            betas.append("thinking-binding-controls-2026-08-01")
        sent = req.messages
        if "ondemand" not in feats or as_text:
            sent = history(sent, False, "binding" in feats, req.kept)
        if "ondemand" in feats:
            sent = history(sent, True)
        sent = taken_over(sent)
        sent = as_named(sent) if "handovers" in feats else without_handovers(sent)
        if "earlier_thinking" not in feats:
            sent = [m for m in map(without_thinking, sent) if m["content"]]
        kw: dict = dict(
            # The name this model goes by at the user's endpoint, if they set one. Only this string changes: features,
            # prices and everything stored keep the catalogue id in `req.model`.
            model=self.endpoint.wire_model(req.model) if self.endpoint else req.model,
            max_tokens=req.max_tokens,
            system=system,
            tools=tools,
            messages=self._messages(sent, "mid_system" in feats),
            thinking=thinking,
            output_config={"effort": req.effort},
            cache_control=long_ttl if req.tail_ttl == "1h" else {"type": "ephemeral"},
        )
        if "ondemand" in feats:             # on every request, so that a gateway that refuses it says so early and not at the first summary
            betas.append("compact-2026-09-04")
            if req.compact:
                kw["compaction"] = {"type": "summarize", "instructions": req.compact}
        elif "compaction" in feats:
            betas.append("compact-2026-01-12")
            kw["context_management"] = {"edits": [{"type": "compact_20260112"}]}
        if "fallbacks" in feats and not req.compact:      # a summary that is declined does not fall back
            betas.append(FALLBACK_BETA)
            kw["fallbacks"] = "default"
        elif has_handover(sent):            # which are only accepted with it, whether or not this request may fall back
            betas.append(FALLBACK_BETA)
        if betas:
            kw["betas"] = betas
        return kw

    @staticmethod
    def _dump_block(block) -> dict:
        # exclude_unset keeps exactly what the API sent, so the block replays byte-for-byte next turn.
        d = block.model_dump(mode="json", exclude_unset=True, by_alias=True)       # `from`, not the `from_` it is in Python
        d.setdefault("type", block.type)
        if block.type in ("tool_use", "server_tool_use"):
            d["id"], d["name"] = block.id, block.name
            d["input"] = block.input if isinstance(block.input, dict) else {}
        return d

    async def _stream(self, client, kw: dict, on_delta: DeltaFn) -> LLMResult:
        async with client.beta.messages.stream(**kw) as stream:
            async for event in stream:
                if event.type == "content_block_start":
                    block = event.content_block
                    if block.type in ("tool_use", "server_tool_use"):
                        on_delta(event.index, "tool_input", "", block.name)
                elif event.type == "content_block_delta":
                    d = event.delta
                    if d.type == "text_delta":
                        on_delta(event.index, "text", d.text, None)
                    elif d.type == "thinking_delta":
                        on_delta(event.index, "thinking", d.thinking, None)
                    elif d.type == "input_json_delta":
                        on_delta(event.index, "tool_input", d.partial_json, None)
            final = await stream.get_final_message()
        details = getattr(final, "stop_details", None)
        return LLMResult(
            content=after_handover([self._dump_block(b) for b in final.content]),
            stop_reason=final.stop_reason or "end_turn",
            usage=final.usage.model_dump(mode="json", exclude_none=True),
            model=final.model,
            stop_details=details.model_dump(mode="json", exclude_none=True) if details else None,
        )

    async def complete(self, req: LLMRequest, on_delta: DeltaFn) -> LLMResult:
        if req.credential is None:
            return await self._complete(req, on_delta)
        # What goes wrong with a person's key is shown to everybody in their threads and written to the log, so it is said in words
        # of our own; and the original error, which is logged with whatever refers to it, is let go.
        try:
            return await self._complete(req, on_delta)
        except LLMError as e:
            failure = LLMError(e.kind, in_our_words(e, req.model), e.retryable, e.retry_after)
        except Exception as e:
            failure = LLMError("other", f"The model call failed ({type(e).__name__})")
        raise failure

    async def _complete(self, req: LLMRequest, on_delta: DeltaFn) -> LLMResult:
        import anthropic

        own = req.credential
        # Error text ends up on the agent and in its thread, so it names the kind of credential and says that a
        # custom endpoint is in use, but not the address or anything else the user set for it (that is in Settings).
        creds = {"present": True, "detail": "a person's own API key"} if own else self._credential()
        if not creds["present"]:
            raise LLMError("auth", f"No usable Claude credentials. {creds['detail']}")
        custom = (". Model calls are going to a custom endpoint: check the base URL, model names and variables under "
                  "Settings, Model endpoint and environment.") if self.endpoint and self.endpoint.sent_to() else ""
        down = self._turned_down(own) if own else self._down
        feats = self._features(req.model, down, req.session)
        json_retries = 0
        while True:
            if req.compact and "ondemand" not in feats:
                raise LLMError("unsupported", "This endpoint does not write summaries on request.")
            try:
                return await self._stream(self._own_client(own).client if own else self._get_client(), self._kwargs(req, feats, signed_by(req.messages) in down.as_text), on_delta)
            except anthropic.BadRequestError as e:
                text = str(e).lower()
                if own and (_said(e)[1] == "billing_error" or _said(e)[2].lower().startswith(USED_UP)):
                    raise LLMError("used_up", str(e)) from e
                if "prompt is too long" in text:
                    raise LLMError("too_long", f"The session no longer fits the model: {e}") from e
                said = f"status {e.status_code}, with a person's own key" if own else str(e)[:300]
                everybody = bool(OF_THE_ENDPOINT.search(text)) and not OF_THE_SESSION.search(text)
                signature = signed_by(req.messages)
                if signature and signature not in down.as_text and "compact" in text and not everybody:
                    # It may have been written with another account, before the thread changed hands. What it says can be sent all the same.
                    down.as_text.add(signature)
                    logging.getLogger("wardroom.llm").warning("the API did not accept a summary written earlier; it is sent as text from now on: %s", said)
                    continue
                culprit = next((f for pattern, f in CULPRITS if pattern.search(text) and f in feats), None)
                if culprit is None:
                    raise LLMError("bad_request", f"The API rejected the request: {e}") from e
                feats.discard(culprit)
                down.drop(culprit, req.model, req.session, everybody)
                # Worth knowing: going without `ttl1h` or `ondemand` changes cost and behaviour for every later call.
                logging.getLogger("wardroom.llm").warning("API rejected optional feature %r for %s; continuing without it%s: %s",
                                                        culprit, req.model, "" if everybody else " in this session", said)
            except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
                if own and e.status_code == 403:         # about this request, which somebody else in the thread may have chosen the model of
                    raise LLMError("forbidden", str(e), retryable=True) from e
                raise LLMError("auth", f"The Claude API refused the credential in use ({creds['detail']}): {e}. "
                                       f"{SIGN_IN_HINT.rstrip('.') if custom else SIGN_IN_HINT}{custom}") from e
            except anthropic.NotFoundError as e:
                raise LLMError("bad_request", f"Unknown model or endpoint ({req.model}): {e}{custom}") from e
            except anthropic.RateLimitError as e:
                retry_after = None
                try:
                    retry_after = float(e.response.headers.get("retry-after", ""))
                except (ValueError, AttributeError):
                    pass
                raise LLMError("rate_limit", f"Rate limited: {e}", retryable=True, retry_after=retry_after) from e
            except anthropic.APIStatusError as e:
                if e.status_code >= 500:
                    raise LLMError("overloaded", f"Claude API error {e.status_code}: {e}", retryable=True) from e
                if own and 300 <= e.status_code < 400:
                    raise LLMError("connection", "The model endpoint wants to send the call elsewhere", retryable=True) from e
                if own and e.status_code == 402:
                    raise LLMError("used_up", str(e)) from e
                raise LLMError("too_long" if e.status_code == 413 else "other", f"Claude API error {e.status_code}: {e}") from e
            except anthropic.APIConnectionError as e:
                if isinstance(e.__cause__, LLMError):        # `still_valid`
                    raise e.__cause__ from None
                raise LLMError("connection", f"Could not reach the Claude API: {e}{custom}", retryable=True) from e
            except anthropic.AnthropicError as e:
                # Includes the SDK's CredentialsError: an expired or revoked OAuth sign-in fails here, at refresh.
                text = str(e).lower()
                if isinstance(e, getattr(anthropic, "CredentialsError", ())) or any(
                        w in text for w in ("api_key", "credential", "invalid_grant", "auth login", "authentication")):
                    raise LLMError("auth", f"Claude credentials failed ({creds['detail']}): {e}. {SIGN_IN_HINT}") from e
                raise LLMError("other", str(e)) from e
            except TypeError as e:
                if "authentication" not in str(e).lower():
                    raise
                raise LLMError("auth", f"No usable Claude credentials: {e}. {SIGN_IN_HINT}") from e
            except ValueError as e:
                # Eager input streaming: tool-input JSON the SDK could not parse at all. Re-issue the turn.
                json_retries += 1
                if json_retries > 2:
                    raise LLMError("other", f"Model produced unparseable tool input repeatedly: {e}") from e


# ------------------------------------------------------------------------------------------------ mock

WORK_WORDS = ("build", "research", "analy", "write", "create", "design", "investigate", "deploy", "plan ", "compare")


class MockProvider:
    """Scripted behaviour per role. Exercises queues, tools, reviews and reporting without the network."""
    mode = "mock"

    def __init__(self, delay: float | None = None):
        # WARDROOM_MOCK_DELAY (seconds per streamed chunk) slows the script down enough to watch it in the UI.
        self.delay = float(os.environ.get("WARDROOM_MOCK_DELAY", "0.015")) if delay is None else delay

    def credentials(self) -> dict:
        return {"present": True, "source": "mock", "kind": "none", "detail": "Scripted offline model; no credentials are used"}

    def forget(self, user_id: str) -> None:
        pass

    def forget_sessions(self, agent_ids: list[str]) -> None:
        pass

    async def complete(self, req: LLMRequest, on_delta: DeltaFn) -> LLMResult:
        if req.compact:
            return self._summary(req)
        h = req.hints
        role = h.get("role", "lead")
        if role == "lead":
            text, calls = self._lead(h)
        elif role == "director":
            text, calls = self._director(h)
        else:
            text, calls = self._worker(h)

        content: list[dict] = []
        index = 0
        await asyncio.sleep(self.delay * 25)          # "thinking"
        if text:
            for i in range(0, len(text), 12):
                on_delta(index, "text", text[i:i + 12], None)
                await asyncio.sleep(self.delay)
            content.append({"type": "text", "text": text})
            index += 1
        for name, args in calls:
            on_delta(index, "tool_input", "", name)
            await asyncio.sleep(self.delay)
            content.append({"type": "tool_use", "id": "toolu_mock_" + secrets.token_hex(6), "name": name, "input": args})
            index += 1
        prompt_chars = sum(len(str(m.get("content", ""))) for m in req.messages)
        usage = {"input_tokens": 40, "output_tokens": max(len(text) // 4, 1) + 20 * len(calls),
                 "cache_read_input_tokens": prompt_chars // 4, "cache_creation_input_tokens": 60}
        return LLMResult(content, "tool_use" if calls else "end_turn", usage, req.model)

    def compacts(self, model_id: str, session: str = "", payer: str = "") -> bool:
        return True

    @staticmethod
    def _summary(req: LLMRequest) -> LLMResult:
        size = sum(len(str(m.get("content", ""))) for m in req.messages) // 4
        block = {"type": "compaction", "content": f"(mock model) Summary of {len(req.messages)} messages.", "signature": "mock_" + secrets.token_hex(6)}
        return LLMResult([block], "compaction", {"input_tokens": 0, "output_tokens": 0, "iterations": [
            {"type": "compaction", "input_tokens": 40, "output_tokens": 300, "cache_read_input_tokens": size, "cache_creation_input_tokens": 0}]}, req.model)

    @staticmethod
    def _done(h: dict) -> set[str]:
        return {r["name"] for r in h.get("tool_results", [])}

    def _lineage(self, h: dict):
        """Legacy and succession, scripted alike for every role: asked to hand over, bequeath with a testament;
        asked for a legacy, keep the first inherited lesson and add one for the role and one for the thread."""
        who = h.get("agent") or {}
        name, tag = who.get("name", "Agent"), str(who.get("id", ""))[-6:]
        items = h.get("inbox", [])
        if any(i["kind"] == "succession" for i in items):
            return "", [("bequeath", {"lessons": [], "testament": (
                f"Handover from {name} (scripted). This seat is doing what its brief says, for the user of this thread. "
                "Decided so far: follow the plan on the task board. Still open: whatever the board shows as not done. "
                "Commitments: none beyond the brief. Traps: none found. Where things are: the thread workspace, under "
                "the mission's folder.")})]
        for item in items:
            if item["kind"] == "legacy":
                inherited = (item.get("data") or {}).get("lesson_ids") or []
                lessons = [{"action": "keep", "id": inherited[0], "why": "It held up in this session."}] if inherited else []
                lessons += [
                    {"action": "add", "scope": "family", "title": f"Run it before you report it ({name}, {tag})",
                     "content": "State only results you produced in this session; say which command or source showed each one.",
                     "why": "The reviewers asked for evidence."},
                    {"action": "add", "scope": "thread", "title": f"Outputs live in the mission folder ({name}, {tag})",
                     "content": "This thread keeps every mission's files under missions/<mission id>/ in the workspace."}]
                return "", [("bequeath", {"lessons": lessons})]
        return None

    @staticmethod
    def _order_filed(h: dict) -> str:
        """What the scripted lead tells the user after `submit_work_order`, true to what the tool actually did: a
        crew with a director, one specialist working alone, or nothing at all because the order was refused."""
        result = next(r for r in h.get("tool_results", []) if r["name"] == "submit_work_order")
        if result.get("is_error"):
            return f"I could not put that on the work queue: {str(result.get('content'))[:300]}"
        try:
            order = json.loads(result.get("content") or "{}")
        except ValueError:
            order = {}
        if isinstance(order, dict) and order.get("mode") == "solo":
            return ("That's one well-defined job, so I've put it on the work queue as a solo order: one specialist does "
                    "it, with no director, and reports straight back to me. I'll tell you when it lands.")
        return "That's real work, so I've put it on the work queue as a mission. A director will staff a crew; I'll report back when it lands."

    def _lead(self, h: dict):
        done = self._done(h)
        if any(i["kind"] == "succession" for i in h.get("inbox", [])):      # asked to hand the seat over: before anything else
            return (SILENT, []) if "bequeath" in done else self._lineage(h)
        if "find_agents" in done and "request_work" not in done:           # "ask another crew: ...", second step: put it to the first thread found
            try:
                found = json.loads(next(r["content"] for r in h["tool_results"] if r["name"] == "find_agents"))
            except ValueError:
                return "There is no other thread to ask.", []
            return "", [("request_work", {"to": found[0]["thread_id"], "title": "Help from another crew", "done_when": "A short result is written.",
                                          "brief": "Do the part of this work that belongs with your crew."})]
        if done:
            joined = [i for i in h.get("inbox", []) if i["kind"] in ("work_request", "request_reminder")]
            if joined and "answer_request" not in done:                    # it came while the lead was at something else
                return "", [c for i in joined for c in self._lead_item(i, h)[1]]
            if "submit_work_order" in done:
                return self._order_filed(h), []
            if "answer_request" in done or "goal_plan" in done:
                return SILENT, []
            if "goal_finish" in done:
                return "The goal is reached. Every part is done.", []
            if "request_work" in done:
                return "I've asked another crew for that. I'll tell you when their result is in.", []
            if "memory_save" in done:
                return "Noted. I'll remember that across threads.", []
            if "update_settings" in done:
                return "Done. Settings updated.", []
            if "schedule_wakeup" in done:
                return "Scheduled. I'll come back to this.", []
            if "ask_user" in done or "bequeath" in done:
                return SILENT, []
            return "Done.", []
        # Everything that came in, one after the other.
        said, calls = [], list((self._lineage(h) or ("", []))[1])
        for item in h.get("inbox", []):
            text, more = self._lead_item(item, h)
            calls += more
            if text and text != SILENT:
                said.append(text)
        return ("" if calls else "\n\n".join(said) or SILENT), calls

    def _lead_item(self, item: dict, h: dict):
        if item["kind"] == "goal":
            return "", [("goal_plan", {"parts": [
                {"key": "api", "title": "Build the service", "brief": "Build and test the service.", "done_when": "It answers requests."},
                {"key": "web", "title": "Build the web page", "brief": "Build and test the page.", "done_when": "The page loads."},
                {"key": "launch", "title": "Put them together", "brief": "Connect the page to the service and test it.", "done_when": "It works end to end.",
                 "depends_on": ["api", "web"], "thread": "here"}]})]
        kind, body = item["kind"], item.get("body", "")
        low = body.lower()
        if kind == "goal_ready":
            return "", [("goal_finish", {"report": "All parts were built and fit together."})]
        if kind == "mission_report":
            return "The mission finished. Summary:\n\n" + body[:2000], []
        if kind in ("work_request", "request_reminder"):
            return "", [("answer_request", {"request_id": (item.get("data") or {}).get("request_id"), "accept": True, "mode": "solo", "role": "engineer"})]
        if kind == "request_result":
            return "The other crew has finished. Their result:\n\n" + body[:2000], []
        if kind == "wakeup":
            return f"Scheduled follow-up: {body}", []
        if kind != "user_message":
            return SILENT, []
        if low.startswith("ask another crew"):
            return "", [("find_agents", {})]
        if low.startswith("quick:"):          # a single well-defined job: one specialist, no director
            work = body.split(":", 1)[1].strip() or body
            return "", [("submit_work_order", {"title": work[:70], "brief": work, "mode": "solo", "role": "engineer"})]
        if low.startswith("remember "):
            return "", [("memory_save", {"kind": "memory", "scope": "global", "title": body[9:70], "content": body[9:]})]
        if "switch to" in low or low.startswith("use "):
            for alias in ("fable", "sonnet", "haiku", "opus"):
                if alias in low:
                    return "", [("update_settings", {"model": alias})]
        if "terse" in low or "more verbose" in low or "detailed" in low:
            return "", [("update_settings", {"verbosity": "terse" if "terse" in low else "detailed"})]
        if low.startswith("in answer to your question"):
            return "Thanks, that settles it: " + body.split("\n\n", 1)[-1], []
        if "ask me" in low:
            return "", [("ask_user", {"question": "Which database should the prototype use? The schema work waits on this.",
                                      "options": [{"label": "SQLite", "description": "One file, nothing to run. Recommended for a prototype."},
                                                  {"label": "Postgres", "description": "Closer to production, needs a server."},
                                                  {"label": "No database", "description": "Keep everything in memory for now."}]})]
        if "remind me" in low:
            return "", [("schedule_wakeup", {"delay_seconds": 5, "note": body})]
        if any(w in low for w in WORK_WORDS):
            return "", [("submit_work_order", {"title": body[:70], "brief": body})]
        return f"(mock model) You said: {body}", []

    def _director(self, h: dict):
        done = self._done(h)
        if "bequeath" in done:
            return "Legacy recorded.", []
        if self._lineage(h):                  # asked for a legacy (often alongside the result of complete_mission) or to hand over
            return self._lineage(h)
        if "plan_tasks" in done:
            return "Plan filed: research, then a prototype, then a reviewed report.", []
        if "complete_mission" in done:
            return "Mission closed.", []
        kinds = {i["kind"] for i in h.get("inbox", [])}
        # An heir that inherits a mission nobody has planned yet starts where a director would have.
        unplanned = "inheritance" in kinds and not ((h.get("mission") or {}).get("counts") or {}).get("tasks")
        if "mission_kickoff" in kinds or unplanned:
            return "", [("plan_tasks", {"tasks": [
                {"key": "research", "title": "Research the problem space", "role": "researcher",
                 "description": "Survey what is known and write findings to the workspace.", "reviewers": ["fact_checker"]},
                {"key": "build", "title": "Build and run a prototype", "role": "engineer",
                 "description": "Run a small experiment in a sandbox and record the output.", "depends_on": ["research"]},
                {"key": "report", "title": "Write the final report", "role": "writer",
                 "description": "Synthesise the research and the prototype into a report.",
                 "depends_on": ["research", "build"], "reviewers": ["reviewer"]},
            ]})]
        if h.get("open_tasks", 1) == 0 and not done:
            mission = h.get("mission") or {}
            board = h.get("board") or []
            # "iterate" in the brief: one follow-up, given to the engineer who built the prototype (continuity).
            if "iterate" in (mission.get("brief") or "").lower() and not any(t["key"] == "polish" for t in board):
                builder = next((t["assignee"] for t in board if t["key"] == "build" and t["assignee"]), None)
                if builder:
                    return "", [("plan_tasks", {"tasks": [
                        {"key": "polish", "title": "Polish the prototype", "role": "engineer", "depends_on": ["build"],
                         "description": "Tidy up the prototype you built and run it once more.", "assign_to": builder}]})]
            return "", [("complete_mission", {"report": (
                f"## {mission.get('title', 'Mission')}: complete\n\nAll planned tasks finished and passed review. "
                "Research notes, the prototype output and the final report are in the thread workspace.")})]
        return SILENT, []

    def _worker(self, h: dict):
        """A specialist, a reviewer or an inspector. A legacy request is answered alongside whatever work arrived
        with it, so that work delivered in the same breath (a further task, a second review round) is not lost."""
        results = self._done(h)
        done = results - {"bequeath"}         # what the last round did of the work itself
        task = h.get("task") or {}
        kinds = {i["kind"] for i in h.get("inbox", [])}
        lineage = None if "bequeath" in results else self._lineage(h)
        if lineage and "succession" in kinds:         # asked to hand the seat over: that comes before anything else
            return lineage
        work = self._work(h, done, task, kinds)
        if lineage:                                   # asked for a legacy, often alongside the result of the hand-off
            return "", lineage[1] + (work[1] if work else [])
        if work:
            return work
        return ("Legacy recorded." if "bequeath" in results else "Handed off."), []

    def _work(self, h: dict, done: set[str], task: dict, kinds: set[str]):
        """What the role's script does next for its task; None when there is nothing to do for it right now."""
        role = h.get("role")
        folder = f"missions/{task.get('mission_id', 'mission')}"
        if "complete_task" in done or "submit_review" in done:
            return None
        if "inheritance" in kinds and task.get("status") != "running":
            return "Standing by: the task I inherited is not mine to finish right now.", []
        if not done and not (kinds - {"legacy", "succession"}):
            return None                               # woken for a legacy alone, or between rounds of it
        if task.get("kind") == "acceptance":
            if task.get("status") != "running":
                return None
            # The inspector accepts, unless the brief says "strict": then the first check sends the mission back once.
            mission = h.get("mission") or {}
            first = int((mission.get("acceptance") or {}).get("round") or 1) == 1
            if "strict" in (mission.get("brief") or "").lower() and first:
                return "", [("submit_review", {"verdict": "revise", "findings": (
                    "The report says the prototype was verified but cites no run. Cite the command and its output, or run it.")})]
            return "", [("submit_review", {"verdict": "approve", "findings": (
                "Opened the artifacts the report names and checked its claims against the brief; the mission did what was asked.")})]
        if task.get("kind") == "review":
            if task.get("status") != "running":
                return None
            verdict = "revise" if role == "reviewer" and h.get("reviewed_attempt", 1) == 1 else "approve"
            findings = "Tighten the conclusion and cite the prototype output explicitly." if verdict == "revise" \
                else "Checked against the brief and the evidence; no blocking issues."
            return "", [("submit_review", {"verdict": verdict, "findings": findings})]
        if "review_feedback" in kinds:
            return "", [("complete_task", {"result": "Revised per review feedback; conclusion tightened and evidence cited."})]
        if not done and ("task_assignment" in kinds or "inheritance" in kinds):     # an heir starts the task as its script would
            if role == "researcher":
                return "", [("send_message", {"to": "director", "body": f"Starting on {task.get('key')}: surveying sources."}),
                            ("fs_write", {"path": f"{folder}/research.md", "content": "# Research notes\n\n- Finding one\n- Finding two\n"})]
            if role == "engineer":
                return "", [("sandbox_exec", {"command": "python3 -c \"print('prototype result:', 6 * 7)\""})]
            if role == "writer":
                return "", [("fs_write", {"path": f"{folder}/report.md", "content": "# Report\n\nSynthesis of research and prototype.\n"})]
        outputs = " | ".join(r["content"][:200] for r in h.get("tool_results", []))
        return "", [("complete_task", {"result": f"{task.get('title', 'Task')} finished. Evidence: {outputs or 'n/a'}"})]


def make_provider(cfg: Config, endpoint: "Endpoint | None" = None) -> Provider:
    return MockProvider() if cfg.llm_mode == "mock" else LiveProvider(cfg, endpoint)
