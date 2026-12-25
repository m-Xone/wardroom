"""A process that only answers the web (WARDROOM_WORKER_URL). It can be started again without any agent noticing, and there can be several.

  reads        the pages in `HERE` are answered from a copy of the database of its own, which follows what the worker saves (following.py). The
               same handlers and the same views of what each person may see as in the worker (api.py, viewer.py). The keys of an encrypted
               install are fetched as the worker does it, and all dropped when a thread, a namespace or a person is gone: theirs may be destroyed
  the rest     goes to the worker as it came, and the worker decides who it is from and what they may do. The answer to a change is passed on once
               the change can be read here
  out of touch if the server was not heard for `STALE` seconds, everything goes to the worker: somebody may have been signed out since

Nothing here writes to the database: SQLite refuses it.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from concurrent.futures import Future, wait
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable

import aiohttp
from fastapi import FastAPI, Request
from multidict import CIMultiDict
from starlette.responses import JSONResponse
from yarl import URL

from . import api as api_module, postgres
from .config import Config
from .db import DB
from .decisions import Decisions
from .events import Events
from .following import Follower
from .sandbox import Sandboxes
from .sealing import read_seal
from .secretfile import only_one
from .sessions import SessionStore
from .store import Store
from .upgrade import DatabaseError

log = logging.getLogger("wardroom")
STALE = 3.0
SILENT = 45.0            # after which a live stream counts as dead. The worker says something every 15 s
KEYS_OF = {"threads", "namespaces", "users", "members"}          # what has keys of its own, or lets somebody have them
REACH = 5.0              # seconds a change is waited for here before its answer is passed on anyway
HERE = ("/api/threads", "/api/threads/{thread_id}", "/api/threads/{thread_id}/messages", "/api/threads/{thread_id}/todos", "/api/threads/{thread_id}/schedules",
        "/api/threads/{thread_id}/decisions", "/api/threads/{thread_id}/activity", "/api/threads/{thread_id}/usage/requests", "/api/activity", "/api/activity/turns",
        "/api/agents", "/api/agents/{agent_id}", "/api/agents/{agent_id}/transcript", "/api/agents/{agent_id}/traffic", "/api/agents/{agent_id}/lineage",
        "/api/feed", "/api/feed/{post_id}/thread", "/api/access", "/api/missions/{mission_id}", "/api/missions/{mission_id}/timeline",
        "/api/memory", "/api/memory/outline", "/api/memory/{memory_id}/history", "/api/lineage", "/api/lineage/{role}", "/api/namespaces", "/api/users",
        "/api/goals", "/api/goals/{goal_id}", "/api/requests", "/api/watch/findings/{finding_id}")
_HERE = re.compile("|".join("(?:" + re.sub(r"\{\w+\}", "[^/]+", p) + ")" for p in HERE))
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade"}         # of one connection, not of the request
NOT_BACK = HOP | {api_module.BATCH, "date", "server"}          # the last two are said here


class NotHere:
    """A part of the application that only the worker has."""

    def __init__(self, name: str):
        self._name = name

    def __getattr__(self, name: str) -> "NotHere":
        return NotHere(f"{self._name}.{name}")

    def __call__(self, *a: Any, **kw: Any) -> Any:
        raise RuntimeError(f"{self._name} is not in a process that only answers the web")

    def __bool__(self) -> bool:
        raise RuntimeError(f"{self._name} is not in a process that only answers the web")


class ReadSessions(SessionStore):
    """Whose session it is. That it was used, or is over, is for the worker to write down."""
    to_note = False              # after `check`: the worker has to hear of this request

    def check(self, session_id: str, touch: bool = True) -> Any:
        self.to_note = False
        return super().check(session_id, touch)

    def _used(self, id_hash: str, user_id: str, now: float, stamp: str) -> None:
        self.to_note = True

    def _over(self, id_hash: str) -> None:
        pass


class Reader:
    """Stands where `App` does (api.py)."""
    reads_only = True
    copy = None

    def __init__(self, cfg: Config):
        self.cfg, self.log, self.started = cfg, log, time.time()
        folder = cfg.home / "web" / str(cfg.port)
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._folder = ExitStack()
        if not self._folder.enter_context(only_one(folder / ".lock")):
            self._folder.close()
            raise DatabaseError(f"Another web process is using {folder}. Give each a WARDROOM_PORT or a WARDROOM_HOME of its own.")
        path = folder / "wardroom.db"
        for end in ("", "-wal", "-shm"):
            path.with_name(path.name + end).unlink(missing_ok=True)
        self.db = DB(path)
        self._loop: asyncio.AbstractEventLoop | None = None
        self.follower = Follower(path, postgres.Server(cfg.database_url, cfg.database_password_file, alone=False), self._changed, self._between)
        try:
            self._open()
        except BaseException:
            self._close()
            raise
        self.db.conn.execute("PRAGMA query_only=ON")
        self.sessions = ReadSessions(self.db.conn)
        self.events = Events(self.db)
        self.store = Store(self.db, None)
        self.store.shared = cfg.oidc is not None
        self.decisions = SimpleNamespace(obj=lambda row: Decisions.obj(self.decisions, row))
        self.sandboxes = SimpleNamespace(obj=Sandboxes.obj, egress=NotHere("egress"))
        self.hosting = SimpleNamespace(sessions=self.sessions)

    def __getattr__(self, name: str) -> NotHere:
        if name.startswith("_"):
            raise AttributeError(name)
        return NotHere(name)

    def fresh(self) -> bool:
        return time.monotonic() - self.follower.seen < STALE

    def _open(self) -> None:
        import psycopg
        try:
            self.follower.start()
        except psycopg.errors.UndefinedTable:
            raise DatabaseError("There is nothing in the database on the server yet. Start the worker first.") from None
        except psycopg.Error as e:
            raise DatabaseError(f"The database server cannot be used: {e}") from None
        seal = read_seal(self.db.conn, self.cfg.home, self.cfg.encryption)
        if seal:
            self.db.use(seal)

    def _changed(self, tables: set[str] | None, lost: set[str]) -> None:
        self.db.forget()
        if self.db.seal and (tables is None or lost & KEYS_OF):
            self.db.seal.ring.close()

    def _between(self, step: Callable[[], None]) -> None:
        """On the event loop, where nothing else happens meanwhile: a page that asks several things sees one state, as in the worker."""
        if self._loop is None:
            return step()
        done: Future = Future()

        def run() -> None:
            if done.set_running_or_notify_cancel():
                try:
                    done.set_result(step())
                except BaseException as e:
                    done.set_exception(e)
        self._loop.call_soon_threadsafe(run)
        while not wait([done], 0.5).done:
            if self.follower.stopping.is_set() and done.cancel():
                raise RuntimeError("stopping")
        done.result()

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()

    async def stop(self) -> None:
        await asyncio.to_thread(self.follower.stop)
        self._close()

    def _close(self) -> None:
        self.follower.stop()
        if self.db.seal:
            self.db.seal.ring.release()
        self.db.close()
        self._folder.close()


class Web:
    """The ASGI application: the pages of `HERE` and the web app's files from `inner`, everything else from the worker."""

    def __init__(self, inner: FastAPI, cfg: Config):
        self.inner, self.core, self.access = inner, inner.state.core, inner.state.access
        self.worker = URL(cfg.worker_url)
        self._session: aiohttp.ClientSession | None = None
        self._away = float("-inf")                   # when the worker last could not be reached

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self.inner(scope, receive, send)
            if self._session:
                await self._session.close()
        elif scope["type"] == "http":
            whose = self._whose(scope)
            if whose == "either" and time.monotonic() - self._away < 2:
                whose = "here"
            if whose == "here" or not await self._hand_on(scope, receive, send, whose == "either"):
                await self.inner(scope, receive, send)

    def _whose(self, scope: dict) -> str:
        """Who answers: 'here', the 'worker', or 'either': the worker should hear of it, and if it is away the page can still be read."""
        path = scope["path"]
        if not path.startswith(("/api", "/auth")) or path == "/api/health":
            return "here"
        if scope["method"] != "GET" or not _HERE.fullmatch(path) or not self.core.fresh():
            return "worker"
        if api_module.identify(Request(scope), self.access) is None:          # the worker says so
            return "worker"
        return "either" if self.core.sessions.to_note else "here"

    async def _until(self, batch: int) -> None:
        """Until this batch can be read here. Not while the copy is out of touch: then the worker answers what is asked next."""
        until = time.monotonic() + REACH
        while self.core.fresh():
            try:
                return await asyncio.wait_for(self.core.follower.reached(batch), 0.25)
            except asyncio.TimeoutError:
                if time.monotonic() > until:
                    log.warning("a change is not here %s s after it was saved", REACH)
                    return

    async def _hand_on(self, scope: dict, receive: Any, send: Any, either: bool) -> bool:
        """False: the worker cannot be reached, and `either` said that it can be answered here."""
        raw = (scope.get("raw_path") or scope["path"].encode()).decode("latin-1")
        try:
            url = URL(f"{self.worker.origin()}{raw}" + (f"?{scope['query_string'].decode('latin-1')}" if scope["query_string"] else ""), encoded=True)
            good = raw.startswith("/") and url.origin() == self.worker.origin()
        except ValueError:
            good = False
        if not good:
            await JSONResponse({"error": "bad request"}, 400)(scope, receive, send)
            return True
        has_body = scope["method"] not in ("GET", "HEAD", "OPTIONS") or any(k.lower() in (b"content-length", b"transfer-encoding") for k, _ in scope["headers"])
        read = asyncio.Event()                       # the whole request, so that the next thing to come is that the browser leaves
        if not has_body:
            read.set()
        asking = asyncio.create_task(self._ask(scope, url, _body(receive, read) if has_body else None, send))
        leaving = asyncio.create_task(_gone(receive, read))
        try:
            await asyncio.wait({asking, leaving}, return_when=asyncio.FIRST_COMPLETED)
            answered = asking.result() if asking.done() else True
        finally:
            for task in (asking, leaving):
                task.cancel()
            await asyncio.gather(asking, leaving, return_exceptions=True)
        if answered:
            return True
        self._away = time.monotonic()
        if either and self.core.fresh():
            return False
        words = ("Wardroom's agents are starting again. " + ("Try again in a moment." if scope["method"] == "GET" else
                 "What you did may not have been done: look before you do it again."))
        await JSONResponse({"error": words}, 503, {"Retry-After": "2", "Cache-Control": "no-store"})(scope, receive, send)
        return True

    async def _ask(self, scope: dict, url: URL, body: Any, send: Any) -> bool:
        """Whether the worker answered."""
        if self._session is None:
            self._session = aiohttp.ClientSession(auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
                                                  connector=aiohttp.TCPConnector(limit=0, keepalive_timeout=3))         # less than uvicorn's 5 s, or a change could meet a connection that is just being closed
        live = scope["path"] == "/api/events"
        sent = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in scope["headers"]]
        named = {n.strip().lower() for k, v in sent if k.lower() == "connection" for n in v.split(",")}
        headers = CIMultiDict((k, v) for k, v in sent if k.lower() not in HOP | named | {api_module.FOR_WEB})
        if live:
            headers[api_module.FOR_WEB] = "1"
        begun = False
        try:
            async with self._session.request(scope["method"], url, headers=headers, data=body, allow_redirects=False,
                                             timeout=aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=SILENT if live else None),
                                             skip_auto_headers=("User-Agent", "Accept", "Accept-Encoding", "Content-Type")) as answer:
                batch = answer.headers.get(api_module.BATCH, "")
                if batch.isdigit():
                    await self._until(int(batch))
                begun = True
                await send({"type": "http.response.start", "status": answer.status,
                            "headers": [(k, v) for k, v in answer.raw_headers if k.decode("latin-1").lower() not in NOT_BACK]})
                parts = self._events(answer) if live and answer.content_type == "text/event-stream" else answer.content.iter_any()
                try:
                    async for part in parts:
                        await send({"type": "http.response.body", "body": part, "more_body": True})
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                    if not live:
                        raise                # half an answer cannot be taken back: the connection ends, and the browser asks again
                await send({"type": "http.response.body", "body": b"", "more_body": False})          # a stream just ends, and the browser opens it again
                return True
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            if begun:
                raise
            log.warning("the worker cannot be reached: %s", e)
            return False

    async def _events(self, answer: aiohttp.ClientResponse) -> AsyncIterator[bytes]:
        """The live stream, in whole events. What rests on a batch is passed on once that can be read here."""
        rest = b""
        async for part in answer.content.iter_any():
            *whole, rest = (rest + part).split(b"\n\n")
            ready: list[bytes] = []
            for event in whole:
                if not event.startswith(b": batch "):
                    ready.append(event + b"\n\n")
                    continue
                if ready:
                    yield b"".join(ready)
                    ready = []
                await self._until(int(event[8:]))
            if ready:
                yield b"".join(ready)


async def _body(receive: Any, read: asyncio.Event) -> AsyncIterator[bytes]:
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise ConnectionResetError("the browser went away")
        if not message.get("more_body"):
            read.set()
        if message.get("body"):
            yield message["body"]
        if read.is_set():
            return


async def _gone(receive: Any, read: asyncio.Event) -> None:
    await read.wait()
    while (await receive())["type"] != "http.disconnect":
        pass


def create_web(cfg: Config) -> Web:
    if not cfg.oidc and not (cfg.home / "secrets" / "api_token").exists():
        raise DatabaseError(f"A web process of an install without sign-in needs the worker's {cfg.home / 'secrets' / 'api_token'}. Start the worker first.")
    core = Reader(cfg)
    try:
        return Web(api_module.create_app(cfg, core), cfg)
    except BaseException:
        core._close()
        raise
