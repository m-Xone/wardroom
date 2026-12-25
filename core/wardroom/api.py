"""HTTP API + live event stream + static web app. Contract: docs/API.md."""
from __future__ import annotations

import asyncio
import mimetypes
import os
import stat
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from typing import Any

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, models, prompts
from . import agent_view
from .access import Access
from .app import App
from .attention import attention
from .crews import request_list
from .goals import goal_obj
from .config import Config
from .crypto import CryptoError, KMSUnavailable
from .db import APP_LIMITS, EVERYONE, SHARED_LIMITS, day_start, dumps
from .memory_outline import memory_outline
from .namespaces import listing
from .supervised import notices
from .orchestrator import OrchestrationError
from .events import EPHEMERAL
from .own_keys import ORGANIZATION
from .sandbox import SandboxError, confine
from .secretfile import write_private
from .routes import ADMIN, HOST, MEMBER, PUBLIC, RECORDS, STEWARD, USER, Routes, known
from .safefs import Tree
from .signing import sign
from .stoa_client import StoaError
from .store import Conflict, NotFound, transcript_item
from .timeline import mission_timeline
from .usage import fleet
from .viewer import LOCAL_USER, Viewer, Viewers, audiences
from . import watch_api

# The web app is files of its own and nothing else. Styles are also set on elements, by its own code.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
MAX_TEXT = 400_000
STREAM_CHECK = 5               # seconds between looks at whether a live stream's reader is still signed in
BATCH = "x-wardroom-batch"     # the number of the last batch (saving.py) that an answer rests on
FOR_WEB = "x-wardroom-web"   # asked by a web process: its live stream says which batch an event rests on
STREAM_BATCH = 500             # events of a live stream sent in one write at most
AUTH_REQUIRED = True           # always, outside the test-suite: no setting and no variable turns it off


def _host_only(value: str) -> str:
    value = value.strip().lower()
    if "://" in value:
        value = value.split("://", 1)[1]
    value = value.split("/", 1)[0]
    if value.startswith("["):
        return value.split("]", 1)[0] + "]"
    return value.rsplit(":", 1)[0] if ":" in value else value


def identify(request: Request, access: Access) -> dict | None:
    """The signed-in user this request comes from. An install without sign-in has one, whoever holds its token."""
    if hasattr(access, "sign_in"):               # a shared install: the session cookie and nothing else (shared.py)
        return access.user(request)
    allowed = not AUTH_REQUIRED or access.allows(request.method, request.url.path, request.headers.get("authorization", ""),
                                                 request.query_params.get("ticket", ""))
    return LOCAL_USER if allowed else None


def create_app(cfg: Config, core: Any = None) -> FastAPI:
    """`core`: what stands for the application in a process without agents (web.py)."""
    core = core or App(cfg)
    if cfg.oidc:
        from . import shared
        from .sessions import SessionStore
        from .signin import SignIn
        core.hosting.sessions = core.sessions if core.reads_only else SessionStore(core.db.conn, joined=core.db.private_namespace)
        access: Any = shared.SharedAccess(cfg.public_url, SignIn(cfg.oidc, core.hosting.sessions))
    else:
        access = Access(cfg.home / "secrets" / "api_token")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await core.start()
        try:
            yield
        finally:
            await core.stop()
            viewers.close()

    api = FastAPI(title="Wardroom", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    api.state.core = core
    api.state.access = access
    viewers = Viewers(core)
    r = APIRouter(prefix="/api")
    routes = Routes(r, viewers, core.stoa.gate_key)
    api.state.routes = routes

    # ---------------------------------------------------------------- guards & errors
    @api.middleware("http")
    async def local_only(request: Request, call_next):
        # The service is bound to loopback. Two cheap checks keep other web
        # pages in the user's browser from driving it: the Host must be local (DNS rebinding), and a
        # state-changing request that carries an Origin must come from a local origin (cross-site requests).
        ours = request.url.path.startswith(("/api", "/auth/"))
        if cfg.oidc and ours:
            refused = access.refusal(request)
            if refused:
                return JSONResponse({"error": refused}, 403)
            if request.url.path.startswith("/api"):
                request.state.user = identify(request, access)
                if not request.state.user and (request.method, request.url.path) not in access.OPEN and not request.url.path.startswith("/api/gate/"):
                    return JSONResponse({"error": "Not signed in."}, 401)
        elif ours:
            if _host_only(request.headers.get("host", "")) not in LOCAL_HOSTS:
                return JSONResponse({"error": "forbidden host"}, 403)
            origin = request.headers.get("origin")
            if request.method not in ("GET", "HEAD", "OPTIONS") and origin and _host_only(origin) not in LOCAL_HOSTS:
                return JSONResponse({"error": "cross-origin request refused"}, 403)
            # Being on this machine is not enough: containers can reach its loopback too (access.py).
            request.state.user = identify(request, access)
            if not request.state.user and (request.method, request.url.path) not in Access.OPEN and not request.url.path.startswith("/api/gate/"):
                return JSONResponse({"error": "Not signed in. Open Wardroom from its launcher."}, 401, {"WWW-Authenticate": "Bearer"})
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    if core.copy:
        @api.middleware("http")
        async def saved_before_it_is_said(request: Request, call_next):
            """What somebody is told was done has to be there also if this worker's machine is not (saving.py)."""
            response = await call_next(request)
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                await core.copy.saved()
                response.headers[BATCH] = str(core.copy.saver.batch)          # for a web process, which waits until it can read it
            return response

    if cfg.oidc:
        shared.mount(api, core, access)

    @routes.post("/login", PUBLIC)
    async def login(body: dict = Body(...)):
        """Exchange a single-use code, made by the launcher, for what the web app sends from then on."""
        if cfg.oidc:
            raise NotFound("this install has its own sign-in")
        granted = access.redeem(str(body.get("code") or ""))
        return JSONResponse(granted or {"error": "That sign-in link has been used or has expired."}, 200 if granted else 403,
                            {"Cache-Control": "no-store"})

    @routes.post("/login-code", ADMIN)
    async def login_code():
        if cfg.oidc:
            raise NotFound("this install has its own sign-in")
        return JSONResponse({"code": access.new_code()}, 200, {"Cache-Control": "no-store"})

    def fail(status: int):
        async def handler(_: Request, exc: Exception):
            return JSONResponse({"error": str(exc)}, status)
        return handler

    @api.exception_handler(NotFound)
    async def not_found(request: Request, exc: NotFound):
        # The caller was let through to it, and the engine does not find it: it rests (sealing.py).
        records = getattr(request.state, "admitted", None)
        if records is not None and viewers.of(request.state.user).resting() and core.leaves_out(records):
            return JSONResponse({"error": "Something in this namespace cannot be read, because it was damaged or its key is refused. Until that is put right its agents "
                                          "rest, and nothing new can be started there. Nothing was changed."}, 503)
        return JSONResponse({"error": str(exc)}, 404)

    api.add_exception_handler(Conflict, fail(409))
    @api.exception_handler(HTTPException)
    async def refused(_: Request, exc: HTTPException):
        return JSONResponse({"error": str(exc.detail)}, exc.status_code)

    @api.exception_handler(CryptoError)
    async def unreadable(request: Request, exc: CryptoError):
        away = isinstance(exc, KMSUnavailable)
        core.log.error("%s %s: %s", request.method, request.url.path, exc)
        said = ("What is kept here cannot be opened right now, because the key service cannot be reached. Nothing is lost. Try again in a minute."
                if away else f"Something here cannot be read, and it was left as it is: {exc}")
        if request.url.path.startswith("/auth/"):
            return shared.page("You were not signed in", said, "Try again", 503 if away else 500)
        return JSONResponse({"error": said}, 503 if away else 500)

    for exc_type in (ValueError, OrchestrationError, SandboxError, KeyError):
        api.add_exception_handler(exc_type, fail(400))

    @api.exception_handler(StoaError)
    async def stoa_error(_: Request, exc: StoaError):
        return JSONResponse({"error": str(exc)}, exc.status)

    def need(body: dict, key: str) -> Any:
        value = body.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            raise ValueError(f"'{key}' is required")
        return value

    # ---------------------------------------------------------------- threads & conversation
    @routes.get("/threads", USER)
    async def threads(archived: int = 0, v: Viewer = Depends(routes.viewer)):
        return v.store.thread_lines(bool(archived))

    @routes.post("/threads", USER)
    async def create_thread(body: dict = Body(default={}), v: Viewer = Depends(routes.viewer)):
        message = (body.get("message") or "").strip()
        title = (body.get("title") or "").strip() or (" ".join(message.split())[:60] if message else None)
        known(v, "namespace_id", body.get("namespace_id"))
        thread = core.store.create_thread(title, v.id, body.get("namespace_id"))
        if message:
            core.post_user_message(thread["id"], message, v.id)
        return v.store.thread_obj(thread["id"])

    @routes.get("/threads/{thread_id}", MEMBER)
    async def get_thread(thread_id: str, v: Viewer = Depends(routes.viewer)):
        return v.store.thread_obj(thread_id)

    @routes.patch("/threads/{thread_id}", MEMBER)
    async def patch_thread(thread_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        v.store.thread_row(thread_id)
        if core.store.shared and v.user["role"] != "admin" and isinstance(body.get("settings"), dict) and body["settings"].get("egress_allow") is not None:
            raise HTTPException(403, "Only an administrator can change which sites sandboxes may reach.")
        fields: dict = {}
        if body.get("title") is not None:
            fields["title"] = str(body["title"]).strip()[:200] or "Untitled"
        if body.get("archived") is not None:
            fields["archived"] = 1 if body["archived"] else 0
        if fields:
            core.store.touch_thread(thread_id, **fields)
        if isinstance(body.get("settings"), dict):
            if body["settings"].get("egress_allow") is not None:     # extra hosts this thread's sandboxes may reach
                core.sandboxes.egress.set_thread_allow(thread_id, body["settings"]["egress_allow"])
            core.apply_thread_settings(thread_id, body["settings"], actor="user")
        return v.store.thread_obj(thread_id)

    @routes.delete("/threads/{thread_id}", STEWARD)
    async def delete_thread(thread_id: str):
        await core.delete_thread(thread_id)
        return {"ok": True}

    @routes.get("/threads/{thread_id}/messages", MEMBER)
    async def messages(thread_id: str, after_seq: int = 0, limit: int = 500, v: Viewer = Depends(routes.viewer)):
        v.store.thread_row(thread_id)
        rows = v.db.all("SELECT * FROM (SELECT * FROM messages WHERE thread_id=? AND seq > ? ORDER BY seq DESC LIMIT ?) ORDER BY seq",
                           thread_id, after_seq, max(1, min(limit, 2000)))
        return [v.store.message_obj(row) for row in rows]

    def say(v: Viewer, thread_id: str, body: dict) -> dict:
        """Post a message from the user. `reply_to` (optional) is the feed post they were answering: it is checked,
        then recorded on the message so the feed files it under that post. The lead is told nothing different."""
        content = str(need(body, "content"))
        v.store.thread_row(thread_id)
        reply_to = v.feed.check_reply(body.get("reply_to"), thread_id)
        message = core.post_user_message(thread_id, content, v.id)
        if reply_to:
            core.db.update("messages", message["id"], reply_to=reply_to)
        return message

    @routes.post("/threads/{thread_id}/messages", MEMBER)
    async def post_message(thread_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        return say(v, thread_id, body)

    @routes.post("/threads/{thread_id}/read", MEMBER)
    async def mark_read(thread_id: str, v: Viewer = Depends(routes.viewer)):
        core.store.mark_read(thread_id, v.id)
        return {"ok": True}

    @routes.post("/messages/{message_id}/answer", MEMBER)
    async def answer_question(message_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """Answer a question the lead asked with `ask_user`: `{option: "<label>"}` to pick one, or `{text}` for any
        other answer. Returns the closed question and the user message that carries the answer to the lead."""
        option = body.get("option")
        return core.answer_question(message_id, option=str(option) if option is not None else None,
                                    text=None if body.get("text") is None else str(body["text"]), user_id=v.id)

    @routes.post("/threads/{thread_id}/interrupt", MEMBER)
    async def interrupt_thread(thread_id: str, v: Viewer = Depends(routes.viewer)):
        for a in v.db.all("SELECT id FROM agents WHERE thread_id=?", thread_id):
            core.engine.user_stop(a["id"])
        return {"ok": True}

    @routes.get("/threads/{thread_id}/todos", MEMBER)
    async def todos(thread_id: str, v: Viewer = Depends(routes.viewer)):
        rows = v.db.all("SELECT * FROM tasks WHERE thread_id=? AND kind='todo' ORDER BY created_at, rowid", thread_id)
        return [v.store.task_obj(row) for row in rows]

    @routes.post("/threads/{thread_id}/todos", MEMBER)
    async def add_todo(thread_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        v.store.thread_row(thread_id)
        row = core.store.create_task(thread_id, str(need(body, "title")), kind="todo",
                                     description=str(body.get("description") or ""), status="ready", created_by="user")
        return v.store.task_obj(row)

    @routes.patch("/tasks/{task_id}", MEMBER)
    async def patch_task(task_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        task = v.store.task_row(task_id)
        fields = {k: str(body[k]) for k in ("title", "description") if body.get(k) is not None}
        if body.get("status") is not None:
            if task["kind"] != "todo":
                raise ValueError("mission task status is managed by the crew; cancel the mission or message the director instead")
            if body["status"] not in ("ready", "running", "done", "cancelled"):
                raise ValueError("status must be ready, running, done or cancelled")
            fields["status"] = body["status"]
        return v.store.task_obj(core.store.set_task(task_id, **fields) if fields else task)

    @routes.delete("/tasks/{task_id}", MEMBER)
    async def delete_task(task_id: str, v: Viewer = Depends(routes.viewer)):
        task = v.store.task_row(task_id)
        if task["kind"] != "todo":
            raise ValueError("only items on the thread's task list can be deleted")
        core.db.run("DELETE FROM tasks WHERE id=?", task_id)
        core.events.emit("task.deleted", {"task_id": task_id}, task["thread_id"])
        return {"ok": True}

    @routes.get("/threads/{thread_id}/schedules", MEMBER)
    async def schedules(thread_id: str, v: Viewer = Depends(routes.viewer)):
        rows = v.db.all("SELECT * FROM schedules WHERE thread_id=? ORDER BY next_run_at", thread_id)
        return [v.store.schedule_obj(row) for row in rows]

    @routes.get("/threads/{thread_id}/decisions", MEMBER)
    async def decisions(thread_id: str, v: Viewer = Depends(routes.viewer)):
        """What the agents have decided in this thread, in force or not, the latest first (decisions.py)."""
        return [core.decisions.obj(row) for row in v.db.all("SELECT * FROM decisions WHERE thread_id=? ORDER BY created_at DESC, rowid DESC", thread_id)]

    @routes.patch("/decisions/{decision_id}", MEMBER)
    async def patch_decision(decision_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """`{in_force: false}` withdraws a decision, `true` puts it back. The agents of the thread are told."""
        if not isinstance(body.get("in_force"), bool):
            raise ValueError("in_force must be true or false")
        return core.decisions.put_in_force(decision_id, body["in_force"], {"id": v.id, "name": v.store.user_name(v.id)})

    @routes.delete("/schedules/{schedule_id}", MEMBER)
    async def delete_schedule(schedule_id: str, v: Viewer = Depends(routes.viewer)):
        row = v.db.one("SELECT thread_id FROM schedules WHERE id=?", schedule_id)
        if not row:
            raise NotFound("schedule not found")
        core.db.run("DELETE FROM schedules WHERE id=?", schedule_id)
        core.events.emit("schedule.changed", {"thread_id": row["thread_id"]}, row["thread_id"])
        return {"ok": True}

    # ---------------------------------------------------------------- activity
    @routes.get("/threads/{thread_id}/activity", MEMBER)
    async def thread_activity(thread_id: str, v: Viewer = Depends(routes.viewer)):
        thread = v.store.thread_obj(thread_id)
        db = v.db
        bus = db.all("SELECT * FROM (SELECT *, rowid AS rid FROM bus WHERE (thread_id=?1 OR other_thread_id=?1) ORDER BY created_at DESC, rowid DESC LIMIT 300) "
                     "ORDER BY created_at, rid", thread_id)
        return {
            "thread": thread,
            "agents": v.store.agent_objs(db.all("SELECT * FROM agents WHERE thread_id=? ORDER BY created_at, rowid", thread_id)),
            "missions": [v.store.mission_obj(m) for m in db.all("SELECT * FROM missions WHERE thread_id=? ORDER BY created_at", thread_id)],
            "tasks": [v.store.task_obj(t) for t in db.all("SELECT * FROM tasks WHERE thread_id=? AND kind != 'todo' ORDER BY created_at, rowid", thread_id)],
            "bus": [v.store.bus_obj(b) for b in bus],
            "requests": request_list(v.db, thread_id),
            "sandboxes": [core.sandboxes.obj(s) for s in v.db.all("SELECT * FROM sandboxes WHERE thread_id=? AND status != 'destroyed' ORDER BY created_at", thread_id)],
            "usage": v.store.usage_sum(thread_id),
        }

    @routes.get("/threads/{thread_id}/usage/requests", MEMBER)
    async def usage_requests(thread_id: str, limit: int = 500, v: Viewer = Depends(routes.viewer)):
        """Every model request made for this thread, oldest first, with its prompt-cache accounting.
        prompt_tokens = uncached input + cache writes + cache reads; cached_pct = share of the prompt read from cache."""
        v.store.thread_row(thread_id)
        rows = v.db.all(
            "SELECT * FROM (SELECT u.id, u.ts, u.agent_id, a.name AS agent, a.role, u.model, u.input_tokens, u.output_tokens, "
            "u.cache_read_tokens, u.cache_write_tokens, u.cost_usd, u.paid_by FROM usage_log u LEFT JOIN agents a ON a.id = u.agent_id "
            "WHERE u.thread_id=? ORDER BY u.id DESC LIMIT ?) ORDER BY id", thread_id, max(1, min(limit, 5000)))
        for row in rows:
            prompt = (row["input_tokens"] or 0) + (row["cache_read_tokens"] or 0) + (row["cache_write_tokens"] or 0)
            row["prompt_tokens"] = prompt
            paid_by = row.pop("paid_by")
            if v.store.shared:           # whose credential, by name
                row["paid_by"] = None if paid_by == ORGANIZATION else v.store.user_name(paid_by)
            row["cached_pct"] = round(100 * (row["cache_read_tokens"] or 0) / prompt, 1) if prompt else 0.0
        return rows

    @routes.get("/activity", USER)
    async def global_activity(v: Viewer = Depends(routes.viewer)):
        db = v.db
        agents = db.all("SELECT * FROM agents WHERE status IN ('running','queued','waiting') ORDER BY last_active_at DESC")
        missions = db.all("SELECT * FROM missions WHERE status IN ('queued','running') ORDER BY created_at")
        return {
            "agents": v.store.agent_objs(agents),
            "missions": [v.store.mission_obj(m) for m in missions],
            "threads": db.all("SELECT id, title FROM threads WHERE id IN (SELECT thread_id FROM agents WHERE status IN ('running','queued','waiting') "
                              "UNION SELECT thread_id FROM missions WHERE status IN ('queued','running')) ORDER BY rowid"),
            # The cost is what counts against the daily limit, with that of threads deleted since.
            "usage_today": {**v.store.usage_sum(since=day_start()), "cost_usd": v.store.spent_today(v.id)},
            "queue_depth": db.val("SELECT COUNT(*) FROM inbox WHERE delivered_at IS NULL")
                           + db.val("SELECT COUNT(*) FROM missions WHERE status='queued'"),
        }

    @routes.get("/agents", USER)
    async def list_agents(living: int = 1, limit: int = 500, v: Viewer = Depends(routes.viewer)):
        """Agents of every thread that is not archived, most recently active first, in brief: what a "jump to an
        agent" list needs. `living=1` (the default) leaves retired agents out."""
        where = "WHERE t.archived=0" + (" AND a.status != 'retired'" if living else "")
        return v.db.all(
            "SELECT a.id, a.name, a.role, a.status, a.generation, a.thread_id, t.title AS thread_title, a.mission_id "
            f"FROM agents a JOIN threads t ON t.id = a.thread_id {where} "
            "ORDER BY a.last_active_at DESC, a.rowid DESC LIMIT ?", max(1, min(limit, 2000)))

    @routes.get("/agents/{agent_id}", MEMBER)
    async def get_agent(agent_id: str, v: Viewer = Depends(routes.viewer)):
        return v.store.agent_obj(agent_id)

    @routes.get("/agents/{agent_id}/transcript", MEMBER)
    async def transcript(agent_id: str, after_seq: int = 0, before_seq: int | None = None, limit: int = 200, v: Viewer = Depends(routes.viewer)):
        v.store.agent_row(agent_id)
        limit = max(1, min(limit, 500))
        if before_seq is not None:
            rows = v.db.all("SELECT * FROM (SELECT * FROM transcript WHERE agent_id=? AND seq < ? ORDER BY seq DESC LIMIT ?) ORDER BY seq",
                               agent_id, before_seq, limit)
        else:
            rows = v.db.all("SELECT * FROM transcript WHERE agent_id=? AND seq > ? ORDER BY seq LIMIT ?", agent_id, after_seq, limit)
        return {"items": [transcript_item(row) for row in rows],
                "last_seq": v.db.val("SELECT COALESCE(MAX(seq), 0) FROM transcript WHERE agent_id=?", agent_id)}

    @routes.post("/agents/{agent_id}/message", MEMBER)
    async def message_agent(agent_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        agent = v.store.agent_row(agent_id)
        content = str(need(body, "content"))
        if agent["role"] == "lead":
            say(v, agent["thread_id"], body)
        else:
            core.orch.user_message_to_agent(agent_id, content, v.feed.check_reply(body.get("reply_to"), agent["thread_id"]),
                                            core.writer(agent["thread_id"], v.id))
            core.engine.poke()
        return {"ok": True}

    # ---------------------------------------------------------------- the feed
    @routes.get("/feed", USER)
    async def get_feed(thread_id: str | None = None, mission_id: str | None = None, agent_id: str | None = None,
                       types: str | None = None, q: str | None = None, before: str | None = None,
                       after: str | None = None, limit: int = 60, ids: str | None = None, v: Viewer = Depends(routes.viewer)):
        """The agents' activity as posts, newest first: `{posts, context, has_more, newest, oldest}` (API.md §1.9)."""
        def listed(text: str | None) -> list[str]:
            return [part.strip() for part in (text or "").split(",") if part.strip()]
        return v.feed.page(thread_id=thread_id or None, mission_id=mission_id or None, agent_id=agent_id or None,
                         types=listed(types) or None, q=q, before=before or None, after=after or None, limit=limit,
                         ids=listed(ids) if ids is not None else None)

    @routes.get("/feed/{post_id}/thread", USER)
    async def feed_thread(post_id: str, v: Viewer = Depends(routes.viewer)):
        """The whole thread of replies a post belongs to: `{root, replies (oldest first), focus}`."""
        return v.feed.thread(post_id)

    @routes.post("/agents/{agent_id}/interrupt", MEMBER)
    async def interrupt_agent(agent_id: str, v: Viewer = Depends(routes.viewer)):
        v.store.agent_row(agent_id)
        core.engine.user_stop(agent_id)
        return {"ok": True}

    @routes.get("/agents/{agent_id}/traffic", MEMBER)
    async def agent_traffic(agent_id: str, limit: int = 200, before: str | None = None, v: Viewer = Depends(routes.viewer)):
        """What reached this agent's work queue and what it sent, newest first: `{items, has_more}`."""
        return agent_view.agent_traffic(v, agent_id, limit, before or None)

    @routes.patch("/agents/{agent_id}", MEMBER)
    async def patch_agent(agent_id: str, body: dict = Body(...)):
        """Change the model or effort one agent runs on (`{model?, effort?}`), from its next model call. 409 once
        it has retired. A lead's change is the thread's settings change, so the two stay in step."""
        return agent_view.retune_agent(core, agent_id, body.get("model"), body.get("effort"))

    @routes.get("/activity/turns", USER)
    async def activity_turns(v: Viewer = Depends(routes.viewer)):
        """When the turn each running agent is in began, for "working for 2m" in the activity views."""
        return agent_view.running_turns(v)

    @routes.get("/attention", USER)
    async def attention_route(v: Viewer = Depends(routes.viewer)):
        """Where the user is needed, across every thread that is not archived (docs/API.md §1.3)."""
        return attention(v)

    @routes.get("/access", USER)
    async def access_notices(v: Viewer = Depends(routes.viewer)):
        """Supervised access to the caller's namespaces, newest first (supervised.py): `[{id, kind: open | ended | emergency | reviewed, for_admins,
        namespace_id, at, ends_at, ended_at, review_due, by: {id, name}, approved_by, emergency, reason, scope: {namespace, thread}, export, held,
        reviewed, opened: [{table, id, at, thread_id, title}], mail: {open | ended | emergency: "sent" or why not}}]`. Administrators also get
        the emergency unlocks. Nothing here opens anything: that is the unlock service's, under /unlock/."""
        return notices(v)

    @routes.get("/missions/{mission_id}", MEMBER)
    async def get_mission(mission_id: str, v: Viewer = Depends(routes.viewer)):
        return v.store.mission_obj(mission_id)

    @routes.get("/missions/{mission_id}/timeline", MEMBER)
    async def get_mission_timeline(mission_id: str, v: Viewer = Depends(routes.viewer)):
        return mission_timeline(v, mission_id)

    @routes.post("/missions/{mission_id}/cancel", MEMBER)
    async def cancel_mission(mission_id: str):
        return core.orch.cancel_mission(mission_id, by="user")

    @routes.post("/missions/{mission_id}/budget", STEWARD)
    async def mission_budget(mission_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """Set a mission's spending budget (`budget_usd`, 0 for none) or raise it (`add_usd`). Raising it above what
        has been spent resumes a mission paused at its budget. This is the user's control: no agent tool reaches it."""
        if body.get("add_usd") is not None:
            current = v.store.mission_obj(mission_id)
            target = max(current["budget_usd"], current["spent_usd"]) + float(body["add_usd"])
        else:
            target = float(need(body, "budget_usd"))
        return core.orch.set_budget(mission_id, target)

    # ---------------------------------------------------------------- workspace files
    def _workspace(thread_id: str) -> Path:
        ws = cfg.workspace(thread_id)
        ws.mkdir(parents=True, exist_ok=True)
        return ws.resolve()

    def _iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    @routes.get("/threads/{thread_id}/files", MEMBER)
    async def list_files(thread_id: str, path: str = ""):
        root = _workspace(thread_id)
        # Agents' code can change the tree at any moment: what is checked here is reached without following links.
        target = confine(root, path)
        rel = target.relative_to(root).as_posix() if target != root else ""
        if core.watch.kept_back(thread_id, rel):
            raise NotFound("not a directory")
        try:
            found = Tree(root).entries(rel)
        except OSError:
            raise NotFound("not a directory") from None
        entries = [{"name": name, "path": f"{rel}/{name}" if rel else name, "type": "dir" if stat.S_ISDIR(st.st_mode) else "file",
                    "size": st.st_size if stat.S_ISREG(st.st_mode) else 0, "modified_at": _iso(st.st_mtime)}
                   for name, st in sorted(found, key=lambda e: (not stat.S_ISDIR(e[1].st_mode), e[0].lower())) if not core.watch.hidden(thread_id, rel, name)]
        return {"path": rel, "entries": entries}

    def _open(root: Path, path: str, thread_id: str):
        target = confine(root, path)
        if core.watch.kept_back(thread_id, target.relative_to(root).as_posix()):        # the security watch's decoy (decoys.py)
            raise NotFound("not a file")
        try:
            return target, Tree(root).open(target.relative_to(root).as_posix())
        except OSError:
            raise NotFound("not a file") from None

    @routes.get("/threads/{thread_id}/files/content", MEMBER)
    async def file_content(thread_id: str, path: str):
        root = _workspace(thread_id)
        target, fh = _open(root, path, thread_id)
        with fh:
            size = os.fstat(fh.fileno()).st_size
            data = fh.read(MAX_TEXT + 1)
        binary = b"\x00" in data[:8192]
        return {"path": target.relative_to(root).as_posix(), "size": size, "truncated": size > MAX_TEXT, "binary": binary,
                "text": "" if binary else data[:MAX_TEXT].decode("utf-8", "replace")}

    @routes.get("/threads/{thread_id}/files/raw", MEMBER)
    async def file_raw(thread_id: str, path: str):
        root = _workspace(thread_id)
        target, fh = _open(root, path, thread_id)
        size = os.fstat(fh.fileno()).st_size
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        inline = mime.startswith("image/") and mime != "image/svg+xml"
        # Agent-written files are untrusted: never let the browser render them as a document on this origin.
        def chunks():
            with fh:
                while block := fh.read(256 * 1024):
                    yield block
        return StreamingResponse(chunks(), media_type=mime if inline else "application/octet-stream",
                                 headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox",
                                          "Content-Length": str(size),
                                          "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=utf-8''{quote(target.name)}"})

    @routes.post("/sandboxes/{sandbox_id}/stop", MEMBER)
    async def stop_sandbox(sandbox_id: str):
        return core.sandboxes.obj(await core.sandboxes.stop(sandbox_id))

    @routes.post("/sandboxes/{sandbox_id}/destroy", MEMBER)
    async def destroy_sandbox(sandbox_id: str):
        return core.sandboxes.obj(await core.sandboxes.destroy(sandbox_id))

    # ---------------------------------------------------------------- sandbox network (egress) decisions
    @routes.get("/egress/log", USER)
    async def egress_log(thread_id: str | None = None, action: str | None = None, limit: int = 200, v: Viewer = Depends(routes.viewer)):
        """What the egress proxy decided, newest first: `[{id, ts, thread_id, sandbox_id, host, port, action, reason}]`."""
        return v.sandboxes.egress.log_rows(thread_id or None, action or None, limit)

    @routes.get("/egress/blocked", USER)
    async def egress_blocked(thread_id: str | None = None, v: Viewer = Depends(routes.viewer)):
        """Distinct hosts that were refused, newest first, with counts: what the user may want to allow."""
        return v.sandboxes.egress.blocked(thread_id or None)

    # ---------------------------------------------------------------- memory & notes
    @routes.get("/memory", USER)
    async def memory(kind: str | None = None, scope: str | None = None, thread_id: str | None = None, q: str | None = None,
                     role: str | None = None, mission_id: str | None = None, status: str | None = None, namespace_id: str | None = None,
                     v: Viewer = Depends(routes.viewer)):
        return v.store.memory_list(namespace_id or EVERYONE, kind=kind or None, scope=scope or None, thread_id=thread_id or None, q=q or None,
                                      role=role or None, mission_id=mission_id or None, status=status or "active")

    @routes.get("/memory/outline", USER)
    async def memory_outline_route(status: str | None = None, v: Viewer = Depends(routes.viewer)):
        """How many items live at each level (docs/API.md §1.4): the counts behind the Memory page's outline."""
        return memory_outline(v.db, status or "active")

    @routes.post("/memory", USER)
    async def create_memory(body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """An item written by the user, at any of the four levels. A lesson (`kind: "lesson"`) needs the `role` it is for."""
        for name in ("thread_id", "mission_id", "namespace_id"):
            known(v, name, body.get(name))
        return core.store.memory_create(namespace_id=body.get("namespace_id") or v.id, kind=need(body, "kind"), scope=need(body, "scope"), title=str(need(body, "title")),
                                        content=str(body.get("content") or ""), thread_id=body.get("thread_id"),
                                        tags=[str(t) for t in body.get("tags") or []], pinned=bool(body.get("pinned")),
                                        role=body.get("role"), mission_id=body.get("mission_id"),
                                        locked=bool(body.get("locked")), source_ref=body.get("source_ref"))

    @routes.patch("/memory/{memory_id}", MEMBER)
    async def patch_memory(memory_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """Edit, lock or unlock an item; `status: "active"` restores a retired lesson and `"retired"` retires one."""
        home = v.store.memory_row(memory_id)["namespace_id"]
        for name in ("thread_id", "mission_id"):
            known(v, name, body.get(name))
            table = RECORDS[name][0]
            if body.get(name) and v.db.val("SELECT namespace_id FROM threads WHERE id=" + ("?" if table == "threads" else "(SELECT thread_id FROM missions WHERE id=?)"),
                                           body[name]) != home:
                raise ValueError("an item stays in its namespace: copy it instead")
        return core.store.memory_update(memory_id, **{k: body.get(k) for k in (
            "title", "content", "tags", "pinned", "kind", "scope", "thread_id", "role", "mission_id", "locked", "status",
            "source_ref")})

    @routes.delete("/memory/{memory_id}", MEMBER)
    async def delete_memory(memory_id: str):
        core.store.memory_delete(memory_id)
        return {"ok": True}

    @routes.get("/memory/{memory_id}/history", MEMBER)
    async def memory_history(memory_id: str, v: Viewer = Depends(routes.viewer)):
        """An item's track record, oldest first: who created, kept, revised, dropped, displaced, edited or restored it."""
        return v.store.memory_history(memory_id)

    # ---------------------------------------------------------------- lineage
    @routes.get("/lineage", USER)
    async def lineage(v: Viewer = Depends(routes.viewer)):
        return v.lineage.families()

    @routes.get("/lineage/{role}", USER)
    async def lineage_family(role: str, thread_id: str | None = None, v: Viewer = Depends(routes.viewer)):
        if thread_id:
            v.store.thread_row(thread_id)
        return v.lineage.family(role, thread_id or None)

    @routes.get("/agents/{agent_id}/lineage", MEMBER)
    async def agent_lineage(agent_id: str, v: Viewer = Depends(routes.viewer)):
        return v.lineage.agent_lineage(agent_id)

    @routes.post("/agents/{agent_id}/retire", MEMBER)
    async def retire_agent(agent_id: str):
        """Ask an agent to hand its seat to a successor now, whatever its age. 409 if it has already retired or has
        no open work to hand over."""
        core.lineage.retire_by_user(agent_id)
        return {"ok": True}

    # ---------------------------------------------------------------- namespaces, and work between threads
    @routes.get("/namespaces", USER)
    async def namespaces(v: Viewer = Depends(routes.viewer)):
        """The namespaces the caller is in, with their members; the private one first (docs/API.md §1.10)."""
        return listing(v.db)

    @routes.post("/namespaces", USER)
    async def create_namespace(body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        return core.namespaces.create(v.id, str(need(body, "name")))

    @routes.patch("/namespaces/{namespace_id}", STEWARD)
    async def rename_namespace(namespace_id: str, body: dict = Body(...)):
        return core.namespaces.rename(namespace_id, str(need(body, "name")))

    @routes.put("/namespaces/{namespace_id}/members/{user_id}", STEWARD)
    async def set_member(namespace_id: str, user_id: str, body: dict = Body(default={})):
        return core.namespaces.set_member(namespace_id, user_id, str(body.get("role") or "member"))

    @routes.delete("/namespaces/{namespace_id}/members/{user_id}", STEWARD)
    async def remove_member(namespace_id: str, user_id: str):
        core.namespaces.remove_member(namespace_id, user_id)
        return {"ok": True}

    @routes.post("/namespaces/{namespace_id}/leave", MEMBER)
    async def leave_namespace(namespace_id: str, v: Viewer = Depends(routes.viewer)):
        core.namespaces.remove_member(namespace_id, v.id)
        return {"ok": True}

    @routes.get("/users", USER)
    async def users():
        """Everybody on this install, so that they can be added to a namespace: `[{id, name, email}]`."""
        return core.store.directory()

    @routes.get("/usage/fleet", ADMIN)
    async def fleet_usage(days: int = 30):
        """What everybody's agents used in the last `days` days (usage.py)."""
        return fleet(core, days)

    @routes.get("/people", ADMIN)
    async def people():
        """Everybody who has signed in: `[{id, name, email, email_verified, role, status, created_at, last_seen_at, running_agents, spent_today_usd,
        data_until, data_destroyed_at, hold: {by: {id, name}, at, reason}}]`: until when the private data of somebody who is disabled is kept, and whether it is held."""
        return core.people()

    @routes.get("/people/record", ADMIN)
    async def people_record(limit: int = 200, before: int | None = None, about: str | None = None):
        """What was done about people, newest first: `[{id, at, by, what, about, reason}]`; `before` an id for what is older, `about` a
        user. No route changes it."""
        return core.care.people.record(limit, before, about)

    @routes.patch("/people/{user_id}", ADMIN)
    async def set_person(user_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """`{status: active | disabled}`. Disabling ends the person's sessions, pauses their agents, and begins the 90 days after which their
        private data is destroyed. Enabling cancels that. If it has happened already they get a new account when they next sign in, and
        the old one, which is answered here for the last time, stays disabled."""
        if user_id == v.id:
            raise ValueError("you cannot disable yourself")
        before = next((p for p in core.people() if p["id"] == user_id), None)
        if not core.set_user_status(user_id, str(need(body, "status")), v.id):
            return before or {}
        if body["status"] == "disabled":
            await core.stop_sandboxes_of(user_id)
            await core.hosting.rest_with(user_id)
        return next(p for p in core.people() if p["id"] == user_id)

    @routes.put("/people/{user_id}/hold", ADMIN)
    async def hold_person(user_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """`{reason}`. A legal hold: their private data is not destroyed until it is released."""
        core.care.people.hold(user_id, v.id, str(need(body, "reason")))
        return next(p for p in core.people() if p["id"] == user_id)

    @routes.delete("/people/{user_id}/hold", ADMIN)
    async def release_person(user_id: str, v: Viewer = Depends(routes.viewer)):
        """The date counts again, and is at least a week away."""
        core.care.people.release(user_id, v.id)
        return next(p for p in core.people() if p["id"] == user_id)

    @routes.post("/threads/{thread_id}/take", MEMBER)
    async def take_thread(thread_id: str, v: Viewer = Depends(routes.viewer)):
        """Become the owner of a thread whose owner has left the namespace."""
        core.namespaces.take_over(thread_id, v.id)
        return v.store.thread_obj(thread_id)

    @routes.get("/goals", USER)
    async def goals(v: Viewer = Depends(routes.viewer)):
        """Goals several threads work towards, open ones first (docs/API.md §1.11)."""
        return [goal_obj(v.db, g) for g in v.db.all("SELECT * FROM goals ORDER BY (status IN ('planning','active')) DESC, created_at DESC LIMIT 200")]

    @routes.post("/goals", USER)
    async def create_goal(body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """`{title, brief, done_when?, namespace_id?, show_plan?, budget_usd?}`. Opens the thread that coordinates it, whose lead plans it at once."""
        title, brief = str(need(body, "title")).strip(), str(need(body, "brief")).strip()
        known(v, "namespace_id", body.get("namespace_id"))
        goal_id = core.orch.new_goal(v.id, title, brief, str(body.get("done_when") or "").strip(), body.get("namespace_id"), bool(body.get("show_plan")),
                                     None if body.get("budget_usd") is None else float(body["budget_usd"]))
        return goal_obj(v.db, v.db.one("SELECT * FROM goals WHERE id=?", goal_id))

    @routes.get("/goals/{goal_id}", MEMBER)
    async def get_goal(goal_id: str, v: Viewer = Depends(routes.viewer)):
        return goal_obj(v.db, v.db.one("SELECT * FROM goals WHERE id=?", goal_id))

    @routes.post("/goals/{goal_id}/start", STEWARD)
    async def start_goal(goal_id: str):
        """Start the plan of a goal whose user asked to see it first."""
        return core.orch.start_goal(goal_id)

    @routes.post("/goals/{goal_id}/budget", STEWARD)
    async def goal_budget(goal_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """Set what all the missions of a goal may cost together (`budget_usd`, 0 for no limit) or raise it (`add_usd`).
        Raising it above what has been spent resumes a goal paused at its budget."""
        if body.get("add_usd") is not None:
            g = v.db.one("SELECT budget_usd, spent_usd FROM goals WHERE id=?", goal_id)
            return core.orch.set_goal_budget(goal_id, max(g["budget_usd"], g["spent_usd"]) + float(body["add_usd"]))
        return core.orch.set_goal_budget(goal_id, float(need(body, "budget_usd")))

    @routes.post("/goals/{goal_id}/close", STEWARD)
    async def close_goal(goal_id: str):
        return core.orch.close_goal(goal_id)

    @routes.get("/requests", USER)
    async def requests(thread_id: str | None = None, open: int = 0, v: Viewer = Depends(routes.viewer)):
        """Work that threads have asked of each other, newest first."""
        return request_list(v.db, thread_id or None, bool(open))

    @routes.post("/requests/{request_id}/withdraw", MEMBER)
    async def withdraw_request(request_id: str):
        return core.orch.withdraw_request(request_id)

    # ---------------------------------------------------------------- hosted apps (hosting.py; Stoa runs them)
    @routes.get("/apps", USER)
    async def apps(v: Viewer = Depends(routes.viewer)):
        """The apps of the caller's namespaces, and `open_to_you`: those of others that they may open (docs/API.md §1.5)."""
        base = cfg.apps_url if cfg.oidc else cfg.stoa_public_url
        try:
            return {"available": True, "reason": "", "services": await core.hosting.no_services(), "base_url": base, "apps": await core.hosting.listing(v), "open_to_you": await core.hosting.open_to(v.id)}
        except StoaError as e:
            if e.status in (502, 503):
                return {"available": False, "reason": await core.hosting.why_not() if cfg.oidc else "", "base_url": base, "apps": [], "open_to_you": []}
            raise

    @routes.get("/apps/{app_id}", MEMBER)
    async def get_app(app_id: str, v: Viewer = Depends(routes.viewer)):
        return await core.hosting.one(v, app_id)

    @routes.get("/apps/{app_id}/logs", MEMBER)
    async def app_logs(app_id: str, tail: int = 200):
        return await core.stoa.logs(app_id, max(1, min(tail, 5000)))

    @routes.post("/apps/{app_id}/people", STEWARD)
    async def let_in(app_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """`{who}`: the email address, name or id of somebody on this install, who can open the app from now on. `409 {error, found}` if that
        could be somebody else than is meant: ask, and send the id of `found`."""
        found = core.hosting.let_in(app_id, str(need(body, "who")), v.id)
        if found:
            return JSONResponse({"error": "Look whether this is who you mean.", "found": found}, 409)
        return await core.hosting.one(v, app_id)

    @routes.delete("/apps/{app_id}/people/{user_id}", STEWARD)
    async def let_out(app_id: str, user_id: str, v: Viewer = Depends(routes.viewer)):
        core.hosting.let_out(app_id, user_id)
        return await core.hosting.one(v, app_id)

    @routes.patch("/apps/{app_id}", STEWARD)
    async def app_access(app_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """`{everyone?, tell_visitor?}`: open to everybody who can sign in here; whether the app is told each visitor's name and address."""
        wanted = [body.get(k) for k in ("everyone", "tell_visitor")]
        if any(w is not None and not isinstance(w, bool) for w in wanted):
            raise ValueError("'everyone' and 'tell_visitor' are true or false")
        core.hosting.set_access(app_id, *wanted)
        return await core.hosting.one(v, app_id)

    @routes.post("/apps/{app_id}/{verb}", MEMBER)
    async def app_action(app_id: str, verb: str, body: dict = Body(default={}), v: Viewer = Depends(routes.viewer)):
        if verb not in ("start", "stop", "restart", "rollback"):
            raise NotFound("unknown action")
        return await core.hosting.act(v, app_id, verb, body)

    @routes.delete("/apps/{app_id}", STEWARD)
    async def delete_app(app_id: str):
        await core.hosting.delete(app_id)
        return {"ok": True}

    def to_host(request: Request, answer: dict, status: int) -> Response:
        """Signed, so that Stoa does not take the word of whatever else may be at this address."""
        raw = dumps(answer).encode()
        return Response(raw, status, {"Cache-Control": "no-store", "X-Gate-Sign": sign(core.stoa.gate_key(), "answer", request.headers.get("x-gate-nonce", ""),
                                                                                      f"{request.url.path} {status}", raw)}, "application/json")

    @routes.post("/gate/redeem", HOST)
    async def redeem_code(request: Request, body: dict = Body(...)):
        """A code from `/auth/app` for a visit, once."""
        found = core.hosting.redeem(*(str(body.get(k) or "") for k in ("app", "code", "state")))
        return to_host(request, found or {"error": "That code is not good."}, 200 if found else 403)

    @routes.post("/gate/check", HOST)
    async def check_visit(request: Request, body: dict = Body(...)):
        """Whether a visit, named by its hash, is good at this moment."""
        return to_host(request, core.hosting.check(str(body.get("app") or ""), str(body.get("visit") or "")), 200)

    # ---------------------------------------------------------------- settings & system
    async def settings_obj(user: dict) -> dict:
        health = await core.stoa.health()
        why = core.hosting.why(health) if cfg.oidc else ""
        limits, admin = core.store.limits(user["id"]), user["role"] == "admin"
        shared = core.store.several_users()
        if not shared:             # rules between users mean nothing to the only one
            limits = {k: v for k, v in limits.items() if k not in ("max_agents_per_user", "daily_budget_per_user_usd")}
        if not cfg.apps_url:       # nor do those of hosted apps where these are nobody's in particular, or there are none
            limits = {k: v for k, v in limits.items() if k not in APP_LIMITS}
        out = {
            "user": {"id": user["id"], "role": user["role"], **(core.store.identity(user["id"]) if cfg.oidc else {})},
            "sign_in": bool(cfg.oidc),          # people sign in here, and can sign out
            # what of `limits` is the same for everyone and only an administrator changes
            "shared_limits": [k for k in SHARED_LIMITS if k in limits],
            # `api_key` describes the credential in use (the name predates OAuth support): present, source
            # (file | token | env | profile | federation | none | mock), kind (api_key | oauth | none), detail.
            "llm": {"mode": core.provider.mode, "api_key": core.provider.credentials(),
                    "stored": {"api_key": cfg.api_key_path.is_file(), "auth_token": cfg.auth_token_path.is_file()}},
            # where model calls go and the service's extra variables (§1.6); no secret value is ever in it
            "endpoint": core.endpoint.describe(),
            "models": [{"id": m.id, "label": m.label, "input_per_mtok": m.input, "output_per_mtok": m.output}
                       for m in models.CATALOG.values()],
            "efforts": models.EFFORTS,
            # every role, legacy ones included: {id, label, description, kind: working | review | system, legacy}
            "roles": prompts.role_catalogue(),
            "profile": core.store.profile(user["id"]), "defaults": core.store.defaults(user["id"]), "limits": limits,
            "sandbox": await core.sandboxes.probe(),
            "egress": await core.sandboxes.egress.describe(),
            "stoa": {"available": not why, "reason": why, "services": (health or {}).get("services", ""), "base_url": cfg.apps_url} if cfg.oidc else {"available": bool(health), "base_url": cfg.stoa_public_url},
            "watch": core.watch.describe(),
            "version": __version__,
        }
        if cfg.oidc:               # one's own API key: whether there is one, and what is wrong with it (own_keys.py)
            out["own_key"] = core.keys.status(user["id"])
        if not admin:              # how the install reaches the model is for those who run it
            del out["endpoint"], out["llm"]["stored"]
            out["llm"]["api_key"] = {k: out["llm"]["api_key"].get(k) for k in ("present", "source", "kind")}
        return out

    @routes.get("/settings", USER)
    async def get_settings(v: Viewer = Depends(routes.viewer)):
        return await settings_obj(v.user)

    @routes.patch("/settings", USER)
    async def patch_settings(body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        shared = core.shared_part(body)
        if shared and v.user["role"] != "admin":
            raise HTTPException(403, f"Only an administrator can change {', '.join(shared)}: it is the same for everyone.")
        core.apply_global_settings(body, v.id)
        return await settings_obj(v.user)

    def store_secret(path: Path, value: str) -> None:
        if any(ch.isspace() for ch in value) or len(value) < 8:
            raise ValueError("that does not look like a credential (it must be a single token with no spaces)")
        write_private(path, value)           # mode 0600, swapped into place in one step

    async def credentials_changed(user: dict) -> dict:
        core.events.emit("settings.changed", {}, to=EVERYONE)
        core.engine.retry(ORGANIZATION)         # agents that stopped for lack of credentials get another go
        return await settings_obj(user)

    @routes.put("/settings/api-key", ADMIN)
    async def put_key(body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        store_secret(cfg.api_key_path, str(need(body, "key")).strip())
        return await credentials_changed(v.user)

    @routes.delete("/settings/api-key", ADMIN)
    async def delete_key(v: Viewer = Depends(routes.viewer)):
        cfg.api_key_path.unlink(missing_ok=True)
        return await credentials_changed(v.user)

    @routes.put("/settings/auth-token", ADMIN)
    async def put_token(body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        token = str(need(body, "token")).strip()
        for prefix in ("ANTHROPIC_AUTH_TOKEN=", "Bearer "):      # tolerate a pasted .env line or header value
            token = token.removeprefix(prefix).strip().strip('"')
        store_secret(cfg.auth_token_path, token)
        return await credentials_changed(v.user)

    @routes.delete("/settings/auth-token", ADMIN)
    async def delete_token(v: Viewer = Depends(routes.viewer)):
        cfg.auth_token_path.unlink(missing_ok=True)
        return await credentials_changed(v.user)

    @routes.put("/settings/own-key", USER)
    async def put_own_key(body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """`{key, destination}`: the caller's own API key, for agents in the threads they own. `destination` repeats
        `own_key.destination`, which stands for the `own_key.sent_to` that the page has to have shown."""
        core.keys.save(v.id, str(need(body, "key")), body.get("destination"))
        return await settings_obj(v.user)

    @routes.delete("/settings/own-key", USER)
    async def delete_own_key(v: Viewer = Depends(routes.viewer)):
        core.keys.remove(v.id)
        return await settings_obj(v.user)

    @routes.post("/settings/own-key/again", USER)
    async def try_own_key_again(body: dict = Body(default={}), v: Viewer = Depends(routes.viewer)):
        """The account was topped up, or the key may go where model calls go now (`{destination}`, as above)."""
        core.keys.again(v.id, body.get("destination"))
        return await settings_obj(v.user)

    @routes.post("/settings/credentials/recheck", ADMIN)
    async def recheck_credentials(v: Viewer = Depends(routes.viewer)):
        """Call after signing in outside Wardroom (`ant auth login`): re-reads the environment and wakes stalled agents."""
        return await credentials_changed(v.user)

    @routes.post("/settings/endpoint/reload", ADMIN)
    async def reload_endpoint(v: Viewer = Depends(routes.viewer)):
        """Read Claude Code's settings file again. In use: what changed in it takes effect now. Not in use: this is
        the only thing that opens the file, so the user can see what turning it on would do; nothing is applied."""
        core.reload_endpoint()
        return await settings_obj(v.user)

    @routes.get("/health", PUBLIC)
    async def health():
        return {"ok": True, "version": __version__, "uptime_s": int(time.time() - core.started), "sign_in": "/auth/sign-in" if cfg.oidc else None}

    # ---------------------------------------------------------------- live stream
    def _own(event: dict, v: Viewer) -> dict:
        """One event serves everybody in a namespace. What of the thread in it is unread is each reader's own, and is added here,
        as it is now rather than when the event was made."""
        thread = event["data"].get("thread") if event["type"] in ("thread.created", "thread.updated") else None
        return {**event, "data": {**event["data"], "thread": {**thread, "unread": v.store.unread_of(v.id, thread["id"])}}} if thread else event

    def _sse(event: dict) -> str:
        head = f"id: {event['id']}\n" if event.get("id") else ""
        return f"{head}event: {event['type']}\ndata: {dumps(event)}\n\n"

    @routes.get("/events", USER)
    async def events(request: Request, thread_id: str | None = None, after: int | None = None, v: Viewer = Depends(routes.viewer)):
        last = request.headers.get("last-event-id") or after
        sub = core.events.subscribe(thread_id or None, audiences(v.user))
        missed = core.events.replay(v.db, int(last), thread_id or None) if last else []

        async def rests_on(told: list[dict]) -> str:
            """For a web process, whose readers look something up as soon as they hear of it: it must be there by then."""
            if not (core.copy and request.headers.get(FOR_WEB)) or all(e["type"] in EPHEMERAL for e in told):
                return ""
            await core.copy.saved()
            return f": batch {core.copy.saver.batch}\n\n"

        async def stream():
            seen, checked, spoke = 0, time.monotonic(), time.monotonic()
            try:
                yield ": connected\n\n"
                if missed and (first := await rests_on(missed)):
                    yield first
                for event in missed:
                    seen = event["id"]
                    yield _sse(_own(event, v))
                while True:
                    try:
                        event = await asyncio.wait_for(sub.queue.get(), STREAM_CHECK)
                    except asyncio.TimeoutError:
                        event = {}
                    if time.monotonic() - checked >= STREAM_CHECK:       # signed out, or another role, since it was opened
                        checked = time.monotonic()
                        if identify(request, access) != v.user:
                            break
                    if event == {}:
                        if time.monotonic() - spoke >= 15:
                            spoke = time.monotonic()
                            yield ": ping\n\n"
                        continue
                    # What else is waiting goes out with it, in one write: with hundreds of agents streaming, a write per event
                    # was a tenth of the event loop's time (docs/SCALE.md). None, the end, is always last.
                    batch = [event]
                    while len(batch) < STREAM_BATCH and batch[-1] is not None:
                        try:
                            batch.append(sub.queue.get_nowait())
                        except asyncio.QueueEmpty:
                            break
                    said = "".join(_sse(_own(e, v)) for e in batch if e is not None and not (e["id"] and e["id"] <= seen))
                    if said:
                        yield await rests_on([e for e in batch if e is not None]) + said
                    if batch[-1] is None:
                        break
            finally:
                core.events.unsubscribe(sub)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})

    watch_api.mount(routes, core)
    routes.check()
    api.include_router(r)

    @api.get("/api/{rest:path}")
    async def api_not_found(rest: str):
        return JSONResponse({"error": f"no such endpoint: /api/{rest}"}, 404)

    # ---------------------------------------------------------------- the web app
    class WebFiles(StaticFiles):
        """The web app has no build step and no hashed file names, so the browser must revalidate every file
        (cheap: ETag / 304) or an update to Wardroom keeps showing a stale interface."""

        def file_response(self, *args, **kwargs):
            response = super().file_response(*args, **kwargs)
            response.headers["Cache-Control"] = "no-cache"
            return response

    if (cfg.web_dir / "index.html").is_file():
        api.mount("/", WebFiles(directory=cfg.web_dir, html=True), name="web")
    else:
        @api.get("/")
        def no_web():
            return Response(f"Wardroom core is running, but no web app was found at {cfg.web_dir}.", media_type="text/plain")

    return api
