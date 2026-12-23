"""A shared install with its app host: Wardroom as in test_shared.py, and a real Stoa beside it that talks to it, over HTTP one way
and by calling the service the other. Only containers are not real: every service app is one small server that repeats what it
was sent, and says the word that belongs to the host it was asked by."""
from __future__ import annotations

import asyncio
import html
import json
import re
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import aiohttp
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "core"), str(ROOT / "stoa"), str(ROOT / "stoa" / "tests")]

from helpers import FakeDocker, FakeResolver, Harness, running  # noqa: E402
from stoa.gate import sign  # noqa: E402
from stoa.proxy import Upstream  # noqa: E402
from wardroom import tools  # noqa: E402

APPS = "https://apps.example.net"
PUBLIC = "https://wardroom.example"
VISIT = "__Host-wardroom-app"
PAGE = {"Accept": "text/html", "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none"}
FRESH = 0.1


class AnyContainer(FakeResolver):
    """Every container is at the one server."""
    server: TestServer

    async def resolve(self, target):
        return Upstream("127.0.0.1", self.server.port)


class AppHost:
    def __init__(self, stoa: Harness, docker: FakeDocker):
        self.stoa, self.docker = stoa, docker
        self.words: dict[str, str] = {}             # label -> what the app there says
        self.answer: dict[str, str] | None = None   # headers that apps answer with
        self.seen: list[web.Request] = []
        self.api = None                             # Wardroom, once it is there
        self.away = False

    async def ask(self, path: str, body: dict) -> tuple[int, dict]:
        if self.away or self.api is None:
            raise aiohttp.ClientConnectionError("away")
        status, _, text = await self.signed_ask(path, body)
        return status, json.loads(text)

    async def signed_ask(self, path: str, body: dict, key: bytes | None = None, at: float = 0, **changes):
        """As the gate asks, and what Browser.ask answers."""
        from test_shared import Browser
        key = self.stoa.config.gate_key_path.read_text().encode() if key is None else key
        headers = {"host": "127.0.0.1:7700", "x-gate-nonce": "n1", "x-gate-time": str(int(at or time.time()))}
        headers["x-gate-sign"] = sign(key, "ask", "n1", f"{headers['x-gate-time']} {path}", json.dumps(body).encode())
        return await Browser(self.api).ask("POST", path, body, {**headers, **changes})

    async def upstream(self, request: web.Request) -> web.StreamResponse:
        self.seen.append(request)
        word = self.words.get(request.host.partition(".")[0], "")
        if request.path == "/ws":
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for m in ws:
                if m.type is WSMsgType.TEXT:
                    await ws.send_str(f"{word} {m.data}")
            return ws
        if request.path == "/stream":
            response = web.StreamResponse()
            await response.prepare(request)
            while True:
                await response.write(f"{word}\n".encode())
                await asyncio.sleep(0.02)
        response = web.json_response({"word": word, "path": request.raw_path, "headers": [[k, v] for k, v in request.headers.items()]})
        for k, v in (self.answer or {}).items():
            for one in v if isinstance(v, list) else [v]:
                response.headers.add(k, one)
        return response


@asynccontextmanager
async def app_host(home: Path, **config):
    docker, resolver = FakeDocker(), AnyContainer()
    holder: list[AppHost] = []

    async def ask(path, body):
        return await holder[0].ask(path, body)

    async def upstream(request):
        return await holder[0].upstream(request)
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", upstream)
    resolver.server = TestServer(app)
    await resolver.server.start_server()
    try:
        async with running(home, docker=docker, resolver=resolver, ask=ask, **{"guarded": True, "apps_url": APPS, "wardroom_url": PUBLIC, "gate_fresh": FRESH, "gate_stale": 0.6, **config}) as stoa:
            holder.append(AppHost(stoa, docker))
            yield holder[0]
    finally:
        await resolver.server.close()


def with_apps(cfg, host: AppHost):
    """The settings of a Wardroom that has this app host."""
    return replace(cfg, apps_url=APPS, stoa_url=str(host.stoa.client.make_url("/")).rstrip("/"), stoa_token_path=host.stoa.config.token_path)


def goes_on_to(text: str) -> str:
    """Where the page after the hand-over leads."""
    assert "location.replace(document.links[0].href)" in text and "code" not in text, text
    return html.unescape(re.search(r'<a href="([^"]*)">Go on</a>', text)[1])


class Visitor:
    """Somebody's browser, for Wardroom and for apps: cookies are kept by host, as browsers keep these."""

    def __init__(self, host: AppHost, wardroom):
        self.host, self.wardroom = host, wardroom               # `wardroom`: a Browser of test_shared.py, signed in or not
        self.jar: dict[str, dict[str, str]] = {}
        self.went: list[str] = []

    def cookies(self, label: str) -> dict[str, str]:
        return self.jar.setdefault(f"{label}.apps.example.net", {})

    async def ask(self, label: str, path: str = "/", method: str = "GET", headers: dict | None = None, host: str | None = None, **kw):
        """One request to an app's host: (status, headers, text)."""
        at = host or f"{label}.apps.example.net"
        jar = self.jar.setdefault(at, {})
        sent = {"Host": at, **({"Cookie": "; ".join(f"{k}={v}" for k, v in jar.items())} if jar else {}), **(headers or {})}
        async with self.host.stoa.client.session.request(method, self.host.stoa.url(path), headers=sent, allow_redirects=False, **kw) as r:
            for raw in r.headers.getall("Set-Cookie", []):
                for c in SimpleCookie(raw).values():
                    assert not c.key.startswith("__Host-") or (c["secure"] and c["path"] == "/" and not c["domain"]), raw
                    if c["max-age"] == "0":
                        jar.pop(c.key, None)
                    else:
                        jar[c.key] = c.value
            return r.status, r.headers, (await r.read()).decode("utf-8", "replace")

    async def open(self, label: str, path: str = "/", headers: dict | None = None):
        """As clicking a link to it does, wherever that leads: (status, headers, text) of the last page."""
        url = f"https://{label}.apps.example.net{path}"
        for _ in range(8):
            self.went.append(url)
            parts = urlsplit(url)
            target = parts.path + (f"?{parts.query}" if parts.query else "")
            if parts.netloc == "wardroom.example":
                status, head, text = await self.wardroom.ask("GET", target, headers={"sec-fetch-dest": "document"})
            elif parts.netloc.endswith(".apps.example.net"):
                status, head, text = await self.ask("", target, headers={**PAGE, **(headers or {})}, host=parts.netloc)
            else:
                return 0, {}, url                    # the sign-in provider
            form = re.search(r'<form method="post" action="([^"]+/\.wardroom/enter)">(.*?)<noscript>', text) if status == 200 else None
            if form and parts.netloc == "enter.apps.example.net":            # the page there sends it by itself
                url = form[1]
                self.went.append(url)
                label = urlsplit(url).hostname.partition(".")[0]
                status, head, text = await self.post_code(label, dict(re.findall(r'name="(\w+)" value="([^"]*)"', form[2])))
                parts = urlsplit(url)
                if status == 200:                                              # and this one goes on by itself
                    url = f"https://{parts.netloc}{goes_on_to(text)}"
                    continue
            if status != 303:
                return status, head, text
            location = head.get("Location") or head.get("location")
            url = location if "://" in location else f"https://{parts.netloc}{location}"
        raise AssertionError(f"goes round in circles: {self.went}")

    async def post_code(self, label: str, fields: dict, **headers):
        """What the page on `enter.<apps>` does."""
        sent = {"Origin": "https://enter.apps.example.net", "Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document",
                "Content-Type": "application/x-www-form-urlencoded", **headers}
        return await self.ask(label, "/.wardroom/enter", "POST", sent, data=urlencode(fields))

    def socket(self, label: str, path: str = "/ws", **headers):
        at = f"{label}.apps.example.net"
        return self.host.stoa.client.session.ws_connect(self.host.stoa.url(path), headers={
            "Host": at, "Origin": f"https://{at}", "Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies(label).items()), **{k.replace("_", "-"): v for k, v in headers.items()}})


async def deploy(core, thread_id: str, name: str, word: str = "", kind: str = "static", **more):
    """As an agent does it: (answer, whether it was refused)."""
    folder = core.cfg.workspace(thread_id) / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "index.html").write_text(f"<h1>{word}</h1>", encoding="utf-8")
    lead = core.store.agent_row(core.store.thread_row(thread_id)["lead_agent_id"])
    args = {"name": name, "source_dir": name, "kind": kind, "description": f"about {word}", **({"start": "node s.js"} if kind == "service" else {}), **more}
    text, refused = await tools.execute(core, lead, "deploy_app", args)
    try:
        return json.loads(text), refused
    except ValueError:
        return text, refused


def label_of(app: dict) -> str:
    return urlsplit(app["url"]).hostname.partition(".")[0]
