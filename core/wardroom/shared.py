"""An install that an organization shares. It is one when WARDROOM_OIDC_ISSUER is set, and then:

  * people sign in through that provider, and the session cookie is the only thing that signs anybody in: the launcher's
    token (access.py) does nothing here
  * the service answers under one public address, and changes are accepted from pages of that address alone
  * the user of a local install is set aside, with whatever threads it had
  * hosted apps and previews are off, because they have no owners yet and would be open to everybody

    WARDROOM_PUBLIC_URL            https://wardroom.example.org: how browsers reach it (behind a proxy that does TLS)
    WARDROOM_OIDC_ISSUER           the provider, exactly as it names itself
    WARDROOM_OIDC_CLIENT_ID        <public url>/auth/callback has to be registered with the provider
    WARDROOM_OIDC_CLIENT_SECRET_FILE   a file with the secret; none for a public client
    WARDROOM_OIDC_ADMIN_GROUP      whose members are administrators; without it there are none
    WARDROOM_OIDC_GROUPS_CLAIM     default: groups
    WARDROOM_OIDC_SCOPES           default: openid email profile
    WARDROOM_OIDC_AFTER_SIGN_OUT   where the provider sends people afterwards; has to be registered there
"""
from __future__ import annotations

import hashlib
import html
import re
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING, Mapping
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .oidc import ConfigError, OidcConfig, SignInError, usable_url
from .sealing import not_practised
from .sessions import hash_of
from .signin import HEADERS, SESSION_COOKIE, SignIn

if TYPE_CHECKING:
    from .app import App


def from_environment(env: Mapping[str, str]) -> tuple[str, OidcConfig] | None:
    """(public address, provider), or None for a local install. ConfigError says what is wrong with the settings."""
    issuer = env.get("WARDROOM_OIDC_ISSUER", "").strip()
    if not issuer:
        return None
    public = env.get("WARDROOM_PUBLIC_URL", "").strip().rstrip("/")
    if not usable_url(public, True) or urlsplit(public).path or "?" in public:
        raise ConfigError("WARDROOM_PUBLIC_URL must be the https address that browsers use, without a path (http is accepted for this machine only).")
    secret = env.get("WARDROOM_OIDC_CLIENT_SECRET_FILE", "").strip()
    return public, OidcConfig(
        issuer=issuer, client_id=env.get("WARDROOM_OIDC_CLIENT_ID", "").strip(), redirect_uri=f"{public}/auth/callback",
        client_secret_file=Path(secret).expanduser() if secret else None, admin_group=env.get("WARDROOM_OIDC_ADMIN_GROUP", "").strip(),
        groups_claim=env.get("WARDROOM_OIDC_GROUPS_CLAIM", "").strip() or "groups",
        scopes=tuple(env.get("WARDROOM_OIDC_SCOPES", "").split()) or ("openid", "email", "profile"),
        after_sign_out=env.get("WARDROOM_OIDC_AFTER_SIGN_OUT", "").strip())


class SharedAccess:
    """Stands where `access.Access` does on a local install."""
    OPEN = (("GET", "/api/health"),)

    def __init__(self, public_url: str, sign_in: SignIn):
        self.origin = public_url.lower()
        self.host = urlsplit(self.origin).netloc
        self.sign_in = sign_in

    def user(self, request: Request) -> dict | None:
        # Pages ask for things by themselves all day. Only what a person does keeps their session from ending.
        # A live stream asks again and again for as long as its page is open, with the headers it was opened with.
        used = request.url.path != "/api/events" and (request.method not in ("GET", "HEAD") or request.headers.get("x-wardroom-active") == "1")
        user = self.sign_in.current(request.cookies, touch=used)
        return {"id": user.id, "role": user.role} if user else None

    def refusal(self, request: Request) -> str | None:
        """Why a request is not looked at further, whoever it is from."""
        if (request.method, request.url.path) == ("GET", "/api/health"):       # asked by the cluster, by address
            return None
        if request.headers.get("host", "").lower() != self.host:
            return "forbidden host"
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("origin", "").lower() != self.origin:
            return "cross-origin request refused"           # also when it names none: every browser does
        return None


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Wardroom</title><style>body{{margin:0;min-height:100vh;display:grid;place-items:center;font:16px/1.5 system-ui,sans-serif;
background:Canvas;color:CanvasText;color-scheme:light dark}}main{{max-width:30rem;padding:24px}}h1{{font-size:22px;margin:0 0 8px}}</style></head>
<body><main><h1>{title}</h1><p>{text}</p><p><a href="/auth/sign-in">{link}</a></p></main></body></html>"""


def page(title: str, text: str, link: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(PAGE.format(title=html.escape(title), text=html.escape(text), link=html.escape(link)), status)


def mount(api: FastAPI, core: "App", access: SharedAccess) -> None:
    """The routes of signing in and out. They are beside the API, not in it: a browser goes to them as to pages."""
    signin = access.sign_in

    def answer(response: Response, cookies: tuple) -> Response:
        for c in cookies:
            response.set_cookie(**c.options())
        response.headers.update(HEADERS)
        return response

    @api.get("/auth/sign-in")
    async def sign_in(request: Request, to: str = "/"):
        if core.db.seal and not_practised(core.db.seal, core.cfg.encryption):       # asked each time: it may just have been done
            return answer(page("Wardroom is not ready yet", "Its recovery kit has not been tried out. Whoever set this up has to run "
                               "“python -m wardroom.recovery_kit practise” with three of the people who hold a share.", "Try again", 503), ())
        go = await signin.begin(to, request.cookies)
        return answer(RedirectResponse(go.location, 303), go.cookies)

    @api.get("/auth/callback")
    async def callback(request: Request):
        done = await signin.finish(request.url.query, request.cookies)
        return answer(RedirectResponse(done.location, 303), done.cookies)

    @api.post("/auth/sign-out")
    async def sign_out(request: Request):
        """`{location}`: where the page goes next, which is the provider's own sign-out if it has one."""
        gone = await signin.sign_out(request.cookies)
        return answer(JSONResponse({"location": gone.location if gone.location != "/" else "/auth/signed-out"}), gone.cookies)

    @api.get("/auth/unlock")
    async def to_unlock(request: Request, n: str = ""):
        """Administrators only: over to the unlock service, which is at an origin of its own, with a ticket good for a minute and once.
        The hand-over begins there (/unlock/sign-in), which puts a value in a cookie of its own and sends its hash here as `n`: the ticket
        then works in that browser alone. A link from anywhere can bring a browser here, so nothing is made on this request: a page of this
        origin asks first, and only its own form, sent from here (the Origin is checked for every change), makes the ticket."""
        refused = unlock_refused(request, n)
        if refused:
            return refused
        name = core.store.user_name(access.user(request)["id"])
        body = (f"Go on to the unlock service as {html.escape(name)}? Only if you began this yourself, just now: somebody else's link would sign you in "
                "there as somebody else.")
        return answer(HTMLResponse(PAGE.replace('<p><a href="/auth/sign-in">{link}</a></p>', f'<form method="post" action="/auth/unlock?n={n}">'
                                                '<button type="submit">Go on</button></form>').format(title="Supervised access", text=body)), ())

    @api.post("/auth/unlock")
    async def unlock_ticket(request: Request, n: str = ""):
        refused = unlock_refused(request, n)
        if refused:
            return refused
        user = access.user(request)
        ticket = secrets.token_urlsafe(32)
        core.db.run("DELETE FROM unlock_tickets WHERE expires<?", time.time())
        core.db.run("INSERT INTO unlock_tickets (hash, user_id, expires, nonce, session) VALUES (?, ?, ?, ?, ?)", hashlib.sha256(ticket.encode()).hexdigest(),
                    user["id"], time.time() + 60, n, hash_of(request.cookies.get(SESSION_COOKIE, "")))
        return answer(RedirectResponse(f"{core.cfg.unlock_url}/unlock/hand-over?ticket={ticket}", 303), ())

    def unlock_refused(request: Request, n: str) -> Response | None:
        if not core.cfg.unlock_url:
            return answer(page("Supervised access", "No unlock service is set up for this install (WARDROOM_UNLOCK_URL).", "Back", 404), ())
        if not re.fullmatch(r"[0-9a-f]{64}", n):
            return answer(RedirectResponse(f"{core.cfg.unlock_url}/unlock/sign-in", 303), ())
        user = access.user(request)
        if not user:
            return answer(RedirectResponse("/auth/sign-in?" + urlencode({"to": f"/auth/unlock?n={n}"}), 303), ())
        if user["role"] != "admin":
            return answer(page("Supervised access", "Only administrators use the unlock service.", "Back", 403), ())
        return None

    @api.get("/auth/signed-out")
    async def signed_out():
        return answer(page("You are signed out", "Your agents carry on with what you gave them.", "Sign in again"), ())

    @api.exception_handler(SignInError)
    async def failed(_: Request, e: SignInError):
        return answer(page("You were not signed in", str(e), "Try again", e.status), e.cookies)


__all__ = ["ConfigError", "SharedAccess", "from_environment", "mount"]
