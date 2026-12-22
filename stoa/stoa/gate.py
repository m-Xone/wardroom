"""Who may open an app on an install that several people share. Wardroom knows; this asks it, on every request.

Apps are on host names of their own, and their code is written by agents, so Wardroom's session must never reach them. What
an app's host gets instead is a *visit*: a random value in a cookie of that one host, which means something to Wardroom only
together with the app it was made for, and which ends with the session of the person it was made for.

    1  a browser without a visit is sent to Wardroom with `state`, the hash of a random value it keeps in a cookie here
    2  Wardroom sees its own session, and whether this person may open this app, and sends the browser on with a code
    3  not to the app's host, but to `enter.<apps>`, where no app is. The page there posts the code to `/.wardroom/enter` on
       the app's host. A script of the app could otherwise read the code in the address, if it saw to it that the request
       with the code failed (with more cookies than any server takes) or never arrived
    4  Stoa takes the code to Wardroom itself. A code works once, for ten seconds, for this app and this state

So a code that leaks (a log) is of no use without the cookie of the browser that began, and is used up when it arrives without
that. The visit itself is in no address. The cookies have the ``__Host-`` prefix: a browser takes them from this very host only,
so that another app cannot plant one. That holds for the exact name only, so that is what is looked for.

The two services know each other by a secret of their own (`gate-key`), which is never sent. Each signs what it says with it: a
program that sits on Wardroom's port while Wardroom is down learns nothing it could use, and can let nobody in.

A positive answer is used for `gate_fresh` seconds. Whatever is still open then (a WebSocket, a download, a stream) is asked
about again and again, and cut once the answer is no, or if Wardroom has not answered for `gate_stale` seconds.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlencode

import aiohttp
from aiohttp import web
from multidict import CIMultiDict

from . import pages
from .config import Config
from .static import html_response

log = logging.getLogger("stoa.gate")

#: Asks Wardroom: (path, body) -> (status, answer). Tests connect it to the service without a network.
Ask = Callable[[str, dict[str, str]], Awaitable[tuple[int, dict[str, Any]]]]

OWN_COOKIES = "__host-wardroom"  # every cookie of ours, on any host, begins like this (compared in lower case)
VISIT_COOKIE = "__Host-wardroom-app"
TRY_COOKIE = "__Host-wardroom-try-"  # and the start of the state, so that two tabs can be on their way at once
OWN_PATH = "/.wardroom"  # on every app's host; never reaches the app
VISIT_SECONDS = 86_400  # as long as a session of Wardroom's can last
TRY_SECONDS = 900  # signing in may come in between
MAX_TRIES = 8
MAX_ANSWERS = 10_000
_RANDOM = re.compile(r"[A-Za-z0-9_-]{43}")
_LABEL = re.compile(r"app-[a-z0-9]{10}|p-[a-z0-9]{6,8}")
ENTER = "enter"  # the host name that the code goes through
FRESH_SECONDS = 30  # how long something signed is good for
#: What can be open at a time: whose, then (requests, WebSockets among them). A visitor and an owner are counted over all apps. Each
#: WebSocket may hold a message in memory on both sides (`proxy.WS_MESSAGE`).
MAX_OPEN = {"visit": (100, 12), "visitor": (120, 40), "app": (150, 120), "owner": (300, 240), "all": (4000, 800)}
RESERVE = 256  # open files kept for asking Wardroom, running the engine's program, logs and connections that are between two requests


def open_files() -> int:
    """How many files and connections this process may have open, after raising that as far as the system lets it. 0: no limit known."""
    try:
        import resource
    except ImportError:  # Windows
        return 0
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    for wanted in (65_536, 10_240):  # some systems refuse more than they can do, though they name no limit
        wanted = wanted if hard == resource.RLIM_INFINITY else min(wanted, hard)
        if soft == resource.RLIM_INFINITY or wanted <= soft:
            break
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
            break
    soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    return 0 if soft == resource.RLIM_INFINITY else soft


def files_open() -> int | None:
    """How many files and connections this process has open now; None where the system does not say."""
    for folder in ("/proc/self/fd", "/dev/fd"):
        with contextlib.suppress(OSError):
            return len(os.listdir(folder))
    return None


def most_open(files: int) -> dict[str, tuple[int, int]]:
    """`MAX_OPEN`, as far as there are files for it. Each request takes two, and its connection may stay a while when it is done. No app has more
    than a third of what there is, and no owner more than half, however little it is."""
    everything = MAX_OPEN["all"][0]
    if files:
        everything = max(6, min(everything, (files - RESERVE) * 2 // 5))
    shares = {"all": everything, "owner": everything // 2, "app": everything // 3}
    return {kind: (min(most, shares.get(kind, everything // 3)), sockets) for kind, (most, sockets) in MAX_OPEN.items()}


def _key(name: str, kind: type) -> Any:
    """A key for `request[...]`. aiohttp has a type for them from 3.14 on, and warns about plain text. An install for one user may have an older one."""
    return web.RequestKey(name, kind) if hasattr(web, "RequestKey") else name


GUARDED = _key("guarded", bool)  # what is answered passes through `harden`
OURS = _key("ours", bool)  # the answer is the gate's own, and may set its cookies
SCHEME = _key("scheme", str)  # how the browser reached the proxy in front of this service


class GateAway(Exception):
    """Wardroom does not answer, so nobody can be let in."""


@dataclass(frozen=True)
class Visit:
    """Somebody who may open the app. The name and address are there only if the app is to be told them."""

    token: str
    who: str = ""  # a name for the visitor and one for the app's owner that say nothing, to count what each has open
    owner: str = ""
    name: str | None = None
    email: str | None = None
    verified: bool = False


@dataclass(frozen=True)
class _Answer:
    at: float
    visit: Visit | None


class Gate:
    def __init__(self, config: Config, key: bytes, used: Callable[[str], None], ask: Ask | None = None) -> None:
        self._config = config
        self._key = key
        self._used = used
        self._open: Counter[tuple[str, str, bool]] = Counter()
        self._files = open_files()
        # what is open already, such as the store and logs, is not there for visitors (the reserve is then kept on top of it)
        self.most = most_open(self._files and max(1, self._files - (files_open() or 0)))
        self._ask = ask or self._over_http
        self._client: aiohttp.ClientSession | None = None
        self._answers: OrderedDict[tuple[str, str], _Answer] = OrderedDict()
        self._asking: dict[tuple[str, str], asyncio.Task[Visit | None]] = {}

    async def close(self) -> None:
        for task in list(self._asking.values()):
            task.cancel()
        if self._client is not None:
            await self._client.close()

    async def _over_http(self, path: str, body: dict[str, str]) -> tuple[int, dict[str, Any]]:
        if self._client is None:
            self._client = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5), cookie_jar=aiohttp.DummyCookieJar())
        raw, nonce, at = json.dumps(body).encode(), secrets.token_hex(16), str(int(time.time()))
        headers = {"X-Gate-Nonce": nonce, "X-Gate-Time": at, "X-Gate-Sign": sign(self._key, "ask", nonce, f"{at} {path}", raw), "Content-Type": "application/json"}
        async with self._client.post(self._config.core_url + path, data=raw, headers=headers, allow_redirects=False) as response:
            said = await _read(response.content, 16_384)
            if not signed(self._key, "answer", nonce, f"{path} {response.status}", said, response.headers.get("X-Gate-Sign", "")):
                raise ValueError("this is not Wardroom")
            answer = json.loads(said)
            return response.status, answer if isinstance(answer, dict) else {}

    # -- asking ------------------------------------------------------------------------------------

    async def visit(self, label: str, token: str) -> Visit | None:
        """Whose visit this is, if they may open the app at this moment. `GateAway` if that cannot be found out. Wardroom is asked
        by the hash of the visit, which is all it has of it."""
        key = (label, hashlib.sha256(token.encode()).hexdigest())
        known = self._answers.get(key)
        if known is not None and time.monotonic() - known.at < self._config.gate_fresh:
            return known.visit
        asking = self._asking.get(key)
        if asking is None:  # one question for all requests that wait for the same answer
            asking = asyncio.create_task(self._find_out(key, label, token))
            self._asking[key] = asking
            asking.add_done_callback(lambda _: self._asking.pop(key, None))
        try:
            return await asyncio.shield(asking)
        except GateAway:
            # Wardroom may only be restarting. A no is never made up for, and a yes only for a moment.
            if known is not None and known.visit and time.monotonic() - known.at < self._config.gate_stale:
                return known.visit
            raise

    async def _find_out(self, key: tuple[str, str], label: str, token: str) -> Visit | None:
        at = time.monotonic()  # before asking: what changes while the answer is on its way is asked about in time
        try:
            status, answer = await self._ask("/api/gate/check", {"app": label, "visit": key[1]})
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
            log.warning("wardroom does not answer", extra={"error": type(exc).__name__})
            raise GateAway from None
        if status != 200:
            log.warning("wardroom refused to answer", extra={"status": status})
            raise GateAway
        visit = None
        if answer.get("ok") is True:
            told = answer.get("visitor") or {}
            visit = Visit(token, str(answer.get("who") or ""), str(answer.get("owner") or ""), told.get("name"), told.get("email"), told.get("email_verified") is True)
        self._answers[key] = _Answer(at, visit)
        self._answers.move_to_end(key)
        while len(self._answers) > MAX_ANSWERS:
            self._answers.popitem(last=False)
        return visit

    # -- letting in --------------------------------------------------------------------------------

    async def admit(self, request: web.Request, label: str) -> Visit | web.Response:
        """The visit a request belongs to, or what to answer instead. Nothing here says whether there is such an app: a
        browser without a visit is sent to Wardroom in any case, and that says the same to whoever may not open it."""
        request[OURS] = True
        if request.path == OWN_PATH or request.path.startswith(OWN_PATH + "/"):
            return await self._enter(request, label)
        if "Service-Worker" in request.headers:
            # One would go on answering in this browser after its person may not open the app any more.
            return _plain(403, "Service workers are not available to apps on this install.")
        if _from_elsewhere(request, self._config.url_for(label).rstrip("/")):
            return _plain(403, "This app only answers requests from its own pages.")
        token = _own_cookie(request, VISIT_COOKIE)
        try:
            visit = await self.visit(label, token) if token else None
        except GateAway:
            page = pages.unavailable_page("Wardroom is not answering", "Without it, it cannot be checked who may open this app. This page tries again by itself.", refresh=4)
            return html_response(page, 503, {"Retry-After": "4"})
        if visit is None:
            return self._begin(request, label) if _is_navigation(request) else _plain(401, "Open the app again: you are not signed in to it any more.")
        request[OURS] = False
        self._used(label)
        return visit

    def _begin(self, request: web.Request, label: str) -> web.Response:
        nonce = secrets.token_urlsafe(32)
        state = _state(nonce)
        to = request.raw_path if len(request.raw_path) <= 512 else "/"
        query = urlencode({"app": label, "state": state, "to": here(to)})
        response = _redirect(f"{self._config.wardroom_url}/auth/app?{query}")
        left = {name for name, _ in _cookies(request) if re.fullmatch(re.escape(TRY_COOKIE) + r"[A-Za-z0-9_-]{16}", name)}
        for name in sorted(left) if len(left) >= MAX_TRIES else []:  # given up; many would make a request too large to accept
            _set(response, name, "", 0)
        _set(response, TRY_COOKIE + state[:16], nonce, TRY_SECONDS)
        return response

    def pass_on(self, request: web.Request) -> web.Response:
        """On `enter.<apps>`: the page that posts the code to the app's host."""
        request[OURS] = True
        app, code, state = (request.query.getall(key, []) for key in ("app", "code", "state"))
        fine = len(app) == len(code) == len(state) == 1 and _LABEL.fullmatch(app[0]) and _RANDOM.fullmatch(code[0]) and _RANDOM.fullmatch(state[0])
        if request.path != "/" or request.method != "GET" or not fine or not _is_navigation(request):
            return html_response(pages.not_found_page("this address"), 404)
        nonce = secrets.token_urlsafe(16)
        page = pages.enter_page(self._config.url_for(app[0]) + OWN_PATH[1:] + "/enter", {"code": code[0], "state": state[0]}, nonce)
        policy = f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; form-action {self._config.url_for(app[0])}; frame-ancestors 'none'; base-uri 'none'"
        # `strict-origin`: the app's host has to see where the form came from, and nothing more.
        return html_response(page, 200, {"Content-Security-Policy": policy, "Referrer-Policy": "strict-origin", "Cross-Origin-Opener-Policy": "same-origin"})

    async def _enter(self, request: web.Request, label: str) -> web.Response:
        if request.path != OWN_PATH + "/enter" or request.method != "POST":
            return html_response(pages.file_not_found_page(), 404)
        if request.headers.getall("Origin", []) != [self._config.url_for(ENTER).rstrip("/")]:
            return _plain(403, "This only comes from the page before it.")
        form = parse_qs((await _read(request.content, 1024)).decode("latin-1"))
        codes, states = form.get("code", []), form.get("state", [])
        fine = len(codes) == len(states) == 1 and _RANDOM.fullmatch(codes[0]) and _RANDOM.fullmatch(states[0])
        name = TRY_COOKIE + states[0][:16] if fine else ""
        nonce = _own_cookie(request, name) if fine else ""
        if not nonce or not secrets.compare_digest(_state(nonce), states[0]):
            if fine:  # whoever brought it here is not who it was for
                with contextlib.suppress(aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
                    await self._ask("/api/gate/redeem", {"app": label, "code": codes[0], "state": ""})
            return html_response(pages.try_again_page("This browser did not begin opening the app, or it took too long."), 403)
        try:
            status, answer = await self._ask("/api/gate/redeem", {"app": label, "code": codes[0], "state": states[0]})
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
            status, answer = 503, {}
        token = str(answer.get("visit") or "")
        if status != 200 or not _RANDOM.fullmatch(token):
            said = "Wardroom is not answering." if status >= 500 else "The way in was used already, or it took too long."
            response: web.Response = html_response(pages.try_again_page(said), 503 if status >= 500 else 403)
        else:
            # Not a redirect: to a browser that would still be the form being sent, which may only lead to this app. The app's first
            # page may well send somebody elsewhere, to sign in for one.
            mark = secrets.token_urlsafe(16)
            policy = f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{mark}'; form-action 'none'; base-uri 'none'"
            response = html_response(pages.go_on_page(here(str(answer.get("to") or "/")), mark), 200, {"Content-Security-Policy": policy, "Referrer-Policy": "no-referrer"})
            _set(response, VISIT_COOKIE, token, VISIT_SECONDS)
        _set(response, name, "", 0)
        return response

    # -- while it lasts ----------------------------------------------------------------------------

    async def attend(self, request: web.Request, label: str, visit: Visit, serving: Awaitable[web.StreamResponse]) -> web.StreamResponse:
        """Wait for `serving` to be done with the request, and cut the connection if the visit ends first."""
        socket = request.headers.get("Upgrade", "").lower() == "websocket"
        whose = [("visit", visit.token), ("visitor", visit.who), ("app", label), ("owner", visit.owner), ("all", "all")]
        whose = [(kind, who) for kind, who in whose if who]
        if self._files and (files_open() or 0) + RESERVE // 2 > self._files:  # however it came to be: refused here rather than failing on the way
            log.warning("too many files are open", extra={"app": label})
            return self._too_much(request, serving)
        for kind, who in whose:
            most, sockets = self.most[kind]
            if self._open[kind, who, False] + self._open[kind, who, True] >= most or (socket and self._open[kind, who, True] >= sockets):
                log.warning("too much is open", extra={"app": label, "whose": kind})
                return self._too_much(request, serving)
        for kind, who in whose:
            self._open[kind, who, socket] += 1
        work = asyncio.ensure_future(serving)
        watch = asyncio.ensure_future(self._over(request, label, visit))
        try:
            await asyncio.wait({work, watch}, return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                return work.result()
            log.info("connection ended with the visit", extra={"app": label})
            if request.transport is not None:
                request.transport.abort()  # first: a polite end would wait for the browser's answer
            return _plain(401, "You may not open this app any more.")  # reaches nobody
        finally:
            for task in (work, watch):
                task.cancel()
            await asyncio.gather(work, watch, return_exceptions=True)
            for kind, who in whose:
                self._open[kind, who, socket] -= 1
                if not self._open[kind, who, socket]:
                    del self._open[kind, who, socket]

    def _too_much(self, request: web.Request, serving: Awaitable[web.StreamResponse]) -> web.Response:
        if asyncio.iscoroutine(serving):
            serving.close()
        request[OURS] = True
        refused = _plain(503, "Too much is open at the same time. Close other pages of this app, or try again in a moment.")
        refused.force_close()  # or each refused visitor would still hold a file for a while
        return refused

    async def _over(self, request: web.Request, label: str, visit: Visit) -> None:
        """Returns once the visit has ended, or the browser has gone."""
        while True:
            await asyncio.sleep(self._config.gate_fresh)
            if request.transport is None or request.transport.is_closing():
                return
            try:
                if await self.visit(label, visit.token) is None:
                    return
            except GateAway:
                return
            self._used(label)


# ---------------------------------------------------------------------- requests


def _from_elsewhere(request: web.Request, origin: str) -> bool:
    """Whether another site's page made the request. Apps are one site to a browser, so it sends this app's cookie along with what
    another app's page asks for: forms, frames, scripts and WebSockets, whose answers that page could read. All that may
    come from elsewhere is somebody following a link."""
    origins = request.headers.getall("Origin", [])
    if any(value.lower() != origin for value in origins):
        return True
    if request.headers.get("Sec-Fetch-Site", "none") in ("none", "same-origin"):
        return False
    return not (request.method in ("GET", "HEAD") and request.headers.get("Sec-Fetch-Mode") == "navigate" and request.headers.get("Sec-Fetch-Dest") == "document")


def _is_navigation(request: web.Request) -> bool:
    """A person opening a page, whom it makes sense to send elsewhere, and not a page asking for something."""
    if request.method != "GET":
        return False
    if "Sec-Fetch-Dest" in request.headers:
        return request.headers["Sec-Fetch-Dest"] == "document"
    return "text/html" in request.headers.get("Accept", "")


def _cookies(request: web.Request) -> list[tuple[str, str]]:
    """Name and value exactly as the browser means them. Only a space or a tab may be around one: `str.strip` also takes away what
    looks like a space and is part of the name, and a page of another app may set a cookie of such a name for all apps."""
    parts = [part.strip(" \t").partition("=") for raw in request.headers.getall("Cookie", []) for part in raw.split(";")]
    return [(name, value) for name, equals, value in parts if equals]


def _own_cookie(request: web.Request, name: str) -> str:
    """One of ours, or ""."""
    found = [value for key, value in _cookies(request) if key == name]
    return found[0] if len(found) == 1 and _RANDOM.fullmatch(found[0]) else ""


def without_own_cookies(headers: CIMultiDict[str]) -> None:
    """Take ours out of the request before it goes to the app, and whatever an app could take for one of them."""
    kept = [part.strip() for raw in headers.popall("Cookie", []) for part in raw.split(";")]
    kept = [part for part in kept if part and OWN_COOKIES not in part.lower()]
    if kept:
        headers["Cookie"] = "; ".join(kept)


def here(path: str) -> str:
    """`path` if a browser cannot take it for another site, else "/"."""
    if not re.fullmatch(r"/[!-~]*", path) or path.startswith("//") or "\\" in path or path.startswith(OWN_PATH):
        return "/"
    return path


async def _read(stream: aiohttp.StreamReader, limit: int) -> bytes:
    """All of it, or as much as there may be."""
    read = b""
    while len(read) < limit and (more := await stream.read(limit - len(read))):
        read += more
    return read


def _state(nonce: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(nonce.encode()).digest()).decode().rstrip("=")


# ---------------------------------------------------------------------- answers


def _set(response: web.Response, name: str, value: str, max_age: int) -> None:
    # The one that remembers an attempt has to come with a form from `enter.<apps>`, which can be another site to a browser (at
    # localhost, or if the apps' domain is a public suffix). It lets nobody in by itself.
    response.set_cookie(name, value, max_age=max_age, path="/", secure=True, httponly=True, samesite="None" if name.startswith(TRY_COOKIE) else "Lax")


def sign(key: bytes, what: str, nonce: str, about: str, body: bytes) -> str:
    return hmac.new(key, f"{what}\n{nonce}\n{about}\n".encode() + body, "sha256").hexdigest()


def signed(key: bytes, what: str, nonce: str, about: str, body: bytes, signature: str) -> bool:
    return bool(key) and hmac.compare_digest(sign(key, what, nonce, about, body).encode(), signature.encode("utf-8", "surrogateescape"))


def in_time(at: str) -> bool:
    """Whether something signed is from just now. Both services read the clock of the same machine. If that jumps while something is on its
    way, it is refused once, and what comes next has the new time; a yes about a visitor lasts longer than that (`gate_stale`)."""
    return at.isascii() and at.isdigit() and len(at) < 12 and abs(time.time() - int(at)) <= FRESH_SECONDS


def _redirect(location: str) -> web.Response:
    return web.Response(status=303, headers={"Location": location, "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _plain(status: int, text: str) -> web.Response:
    return web.Response(status=status, text=text + "\n", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


#: What an app may not say, because it would be about more than the app: other apps' cookies, or where its host is.
_DROPPED = ("Clear-Site-Data", "Alt-Svc", "Service-Worker-Allowed", "Expires", "Pragma")


def harden(headers: CIMultiDict[str], ours: bool) -> None:
    """The headers of an answer from an app's host, before they are sent."""
    if not ours:
        cookies = [_host_only(value) for value in headers.popall("Set-Cookie", [])]
        for cookie in cookies:
            if cookie:
                headers.add("Set-Cookie", cookie)
        for name in _DROPPED:
            headers.popall(name, None)
        # Nothing may come from a cache without asking here first: whoever uses this browser next may be somebody else.
        stated = ",".join(headers.popall("Cache-Control", [])).lower()
        headers["Cache-Control"] = "no-store" if "no-store" in stated else "private, no-cache"
    # No other app may frame this one, load parts of it, or hold on to its window.
    headers.add("Content-Security-Policy", "frame-ancestors 'self'")
    headers["X-Frame-Options"] = "SAMEORIGIN"
    headers["Cross-Origin-Resource-Policy"] = "same-origin"
    headers["Cross-Origin-Opener-Policy"] = "same-origin" if ours else "same-origin-allow-popups"
    headers["Origin-Agent-Cluster"] = "?1"
    headers.setdefault("Referrer-Policy", "same-origin")


def _host_only(cookie: str) -> str:
    """A cookie an app sets, kept to the app's own host: with a Domain it would reach every other app. "" if it is one of ours."""
    parts = [part.strip() for part in cookie.split(";")]
    if OWN_COOKIES in parts[0].lower():
        return ""
    return "; ".join(part for part in parts if part.partition("=")[0].strip().lower() != "domain")
