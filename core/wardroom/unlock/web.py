"""The unlock service's own pages and API, under /unlock/ at an origin of its own (WARDROOM_UNLOCK_URL), never Wardroom's. Content
read through an unlock never passes through the main server, and the main server has no route to it.

Being another origin is what keeps the main web app out: a script there (or a main server that was taken over) cannot read
these pages, call this API with this service's cookie, or ask a security key for a signature for this service's relying
party, which is its own host name.

Signing in is a hand-over: Wardroom's /auth/unlock makes a ticket for an administrator who is signed in there, good for a
minute and once (`Unlock.hand_over`), and this service gives its own session cookie for it. That alone does nothing: every
act is signed with a security key, and the view is opened with one more signature, which gives a token that the page keeps in
memory and sends with each read.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from ..crypto import CryptoError, KMSUnavailable
from ..sessions import ABSOLUTE_SECONDS
from .outlog import NotRecorded
from .service import Unlock

log = logging.getLogger("wardroom")
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
TICK_SECONDS = 15
COOKIE = "__Host-wardroom-unlock"       # of this origin only; Wardroom's own cookie is never sent here
NONCE = "__Host-wardroom-unlock-begun"  # the browser that began a hand-over (`sign_in`)
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Supervised access · Wardroom</title><link rel="icon" href="data:,"></head><body><main id="unlock" data-wardroom="{wardroom}"><p>Loading…</p></main>
<script type="module" src="/unlock/page.js"></script></body></html>"""


def create(unlock: Unlock, unlock_url: str, web_dir: Path, *, ticking: bool = True) -> FastAPI:
    host, origin = urlsplit(unlock_url).netloc.lower(), unlock_url.lower()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        async def loop() -> None:
            while True:
                try:
                    await unlock.tick()
                except Exception:
                    log.exception("the unlock service's look at what has run out failed")
                await asyncio.sleep(TICK_SECONDS)
        task = asyncio.create_task(loop()) if ticking else None
        try:
            yield
        finally:
            if task:
                task.cancel()
            unlock.close()

    app = FastAPI(title="Wardroom unlock", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.unlock = unlock

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.headers.get("host", "").lower() != host:
            return JSONResponse({"error": "forbidden host"}, 403)
        if request.method not in ("GET", "HEAD") and request.headers.get("origin", "").lower() != origin:
            return JSONResponse({"error": "cross-origin request refused"}, 403)
        try:
            response = await call_next(request)
        except ValueError as e:              # Refused, and what view.py says of a kind that is not in scope
            response = JSONResponse({"error": str(e)}, 400)
        except PermissionError as e:
            response = JSONResponse({"error": str(e)}, 403)
        except LookupError as e:
            response = JSONResponse({"error": str(e)}, 404)
        except NotRecorded as e:
            response = JSONResponse({"error": f"The log outside Wardroom did not confirm this ({e}), so nothing was done or shown. Try again once it answers."}, 503)
        except KMSUnavailable:
            response = JSONResponse({"error": "The key service does not answer, so nothing can be opened now."}, 503)
        except CryptoError as e:
            response = JSONResponse({"error": f"Something cannot be read: {e}"}, 503)
        for name, value in (("Content-Security-Policy", CSP), ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                            ("Referrer-Policy", "same-origin"), ("Cache-Control", "no-store")):
            response.headers.setdefault(name, value)
        return response

    def me(request: Request) -> dict | None:
        return unlock.who(request.cookies.get(COOKIE, ""))

    def admin(request: Request) -> dict:
        return unlock._admin(me(request))

    @app.get("/unlock/")
    async def page():
        return HTMLResponse(PAGE.replace("{wardroom}", "/unlock/sign-in"))

    @app.get("/unlock/sign-in")
    async def sign_in():
        """The hand-over begins here: a value in a cookie of this browser, and its hash to Wardroom, which keeps it with the ticket."""
        nonce = secrets.token_urlsafe(32)
        response = RedirectResponse(f"{unlock.public_url}/auth/unlock?n={hashlib.sha256(nonce.encode()).hexdigest()}", 303)
        # Lax: it has to come back with the top-level navigation from Wardroom's origin
        response.set_cookie(NONCE, nonce, max_age=300, path="/", secure=True, httponly=True, samesite="lax")
        return response

    @app.get("/unlock/hand-over")
    async def hand_over(request: Request, ticket: str = ""):
        response = RedirectResponse("/unlock/", 303)
        response.set_cookie(COOKIE, unlock.hand_over(ticket, request.cookies.get(NONCE, "")), max_age=ABSOLUTE_SECONDS, path="/", secure=True,
                            httponly=True, samesite="strict")
        response.delete_cookie(NONCE, path="/", secure=True, httponly=True, samesite="lax")
        return response

    @app.post("/unlock/api/sign-out")
    async def sign_out(request: Request):
        unlock.sign_out(request.cookies.get(COOKIE, ""))
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return response

    @app.get("/unlock/api/keys/waiting")
    async def keys_waiting(request: Request):
        admin(request)
        return unlock.waiting_keys()

    @app.get("/unlock/page.js")
    async def script():
        return FileResponse(web_dir / "js" / "unlock-page.js", media_type="text/javascript")

    @app.get("/unlock/api/me")
    async def whoami(request: Request):
        person = admin(request)
        return {"user": person, "keys": unlock.keys_of(person["id"]), "trial_log": unlock.sink.trial, "mail": unlock.mailer is not None}

    @app.get("/unlock/api/people")
    async def people(request: Request):
        admin(request)
        return unlock.people()

    @app.post("/unlock/api/keys/begin")
    async def key_begin(request: Request, body: dict = Body(default={})):
        return unlock.begin_key(admin(request), str(body.get("label") or ""))

    @app.post("/unlock/api/keys/finish")
    async def key_finish(request: Request, body: dict = Body(...)):
        return await unlock.finish_key(admin(request), str(body.get("draft")), body.get("credential") or {})

    @app.post("/unlock/api/drafts")
    async def draft(request: Request, body: dict = Body(...)):
        return unlock.prepare(admin(request), body)

    @app.post("/unlock/api/sign")
    async def sign(request: Request, body: dict = Body(...)):
        return await unlock.sign(admin(request), str(body.get("draft")), body.get("signature") or {})

    @app.get("/unlock/api/requests")
    async def requests(request: Request):
        admin(request)
        return unlock.requests()

    @app.post("/unlock/api/requests/{request_id}/end")
    async def end(request_id: str, request: Request):
        return await unlock.end(admin(request), request_id)

    @app.get("/unlock/api/view/{what}")
    async def view(what: str, request: Request):
        if what not in ("kinds", "rows", "search", "export"):
            raise LookupError("There is no such view.")
        q = request.query_params
        return await unlock.read(admin(request), request.headers.get("x-unlock-view", ""), what, kind=q.get("kind"), thread_id=q.get("thread_id"),
                                 agent_id=q.get("agent_id"), q=q.get("q"), offset=q.get("offset"))

    return app
