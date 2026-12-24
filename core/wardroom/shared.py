"""An install that an organization shares. It is one when WARDROOM_OIDC_ISSUER is set, and then:

  * people sign in through that provider, and the session cookie is the only thing that signs anybody in: the launcher's
    token (access.py) does nothing here
  * the service answers under one public address, and changes are accepted from pages of that address alone
  * the user of a local install is set aside, with whatever threads it had
  * hosted apps and previews are at an address of their own, for the people they are meant for (hosting.py), and off without one

    WARDROOM_PUBLIC_URL            https://wardroom.example.org: how browsers reach it (behind a proxy that does TLS)
    WARDROOM_APPS_URL              https://apps.example.net: hosted apps are at <id>.apps.example.net, which has to be another
                                   site than Wardroom's to a browser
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
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .oidc import ConfigError, OidcConfig, SignInError, is_loopback, usable_url
from .sealing import not_practised
from .sessions import hash_of
from .signin import HEADERS, SESSION_COOKIE, SignIn, read_cookies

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


# Second-level names under a country's that many organizations register below, as in example.co.uk. Not all of them: with one that
# is missing here, an address that would be fine is refused.
SHARED_SECOND = {"ac", "co", "com", "edu", "go", "gob", "gov", "gv", "ltd", "me", "ne", "net", "or", "org"}


def one_site(a: str, b: str) -> bool:
    """Whether a browser could take two hosts for parts of one site, or one of them is below the other."""
    x, y = (h.lower().split(".")[::-1] for h in (a, b))
    same = next((i for i, (p, q) in enumerate(zip(x, y)) if p != q), min(len(x), len(y)))
    return same in (len(x), len(y)) or (same >= 2 and not (same == 2 and len(x[0]) == 2 and x[1] in SHARED_SECOND))


def apps_address(env: Mapping[str, str], public: str) -> str:
    """Where hosted apps are, or "" if that is not set: then there are none. ConfigError says what is wrong with it.

    Apps run code that agents wrote. On the same site as Wardroom, a browser would send Wardroom's cookie along with what an app's
    page asks for, and might run both in one process. So it has to be another site: checked here as well as can be done without
    the list of all public suffixes, and on the strict side."""
    url = env.get("WARDROOM_APPS_URL", "").strip().rstrip("/").lower()
    if not url:
        return ""
    parts = urlsplit(url) if usable_url(url, True) else None
    host = (parts.hostname or "") if parts else ""
    here = urlsplit(public).hostname or ""
    if parts is None or parts.path or "?" in url or not re.fullmatch(r"localhost|([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]", host) or len(host) > 200:
        raise ConfigError("WARDROOM_APPS_URL must be the https address under which every hosted app gets a name of its own, without a path: with https://apps.example.net "
                          "an app is at https://app-….apps.example.net (http is accepted for localhost only).")
    if host == "localhost" or parts.scheme == "http":          # to try it out: every name under localhost is this machine, and a site of its own
        if host != "localhost" or not is_loopback(here):
            raise ConfigError("WARDROOM_APPS_URL can be at localhost only if WARDROOM_PUBLIC_URL is on this machine, too.")
    elif one_site(host, here):
        raise ConfigError(f"WARDROOM_APPS_URL has to be on another domain than WARDROOM_PUBLIC_URL, not one beside or below it: apps run code that agents wrote, and "
                          f"a browser would take {host} and {here} for one site. Use a domain that is registered separately.")
    return url.removesuffix(":443" if parts.scheme == "https" else ":80")


def cookies_of(request: Request) -> dict[str, str]:
    return read_cookies(request.headers.getlist("cookie"))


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
        user = self.sign_in.current(cookies_of(request), touch=used)
        return {"id": user.id, "role": user.role} if user else None

    def refusal(self, request: Request) -> str | None:
        """Why a request is not looked at further, whoever it is from."""
        if (request.method, request.url.path) == ("GET", "/api/health"):       # asked by the cluster, by address
            return None
        if request.url.path.startswith("/api/gate/"):          # asked by the app host, by address, with its own token (routes.py)
            return "forbidden host" if request.headers.get("host", "").lower() == self.host else None
        if request.headers.get("host", "").lower() != self.host:
            return "forbidden host"
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("origin", "").lower() != self.origin:
            return "cross-origin request refused"           # also when it names none: every browser does
        return None


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Wardroom</title><style>body{{margin:0;min-height:100vh;display:grid;place-items:center;font:16px/1.5 system-ui,sans-serif;
background:Canvas;color:CanvasText;color-scheme:light dark}}main{{max-width:30rem;padding:24px}}h1{{font-size:22px;margin:0 0 8px}}</style></head>
<body><main><h1>{title}</h1><p>{text}</p><p><a href="{at}">{link}</a></p></main></body></html>"""


ASK = PAGE.replace('<p><a href="{at}">{link}</a></p>', '<form method="post" action="/auth/app">{fields}<button disabled>Open it</button></form>{script}<p><a href="/">Do not open it</a></p>')


# The button works once somebody has had the page before them for a second: another page may have opened it under a double click, or
# behind its own window.
AFTER_A_LOOK = """const b = document.querySelector('button'); let t;
const look = () => { clearTimeout(t); b.disabled = true;
  if (document.visibilityState === 'visible' && document.hasFocus()) t = setTimeout(() => { b.disabled = false; }, 1000); };
for (const e of ['focus', 'blur', 'pageshow']) addEventListener(e, look);
document.addEventListener('visibilitychange', look); look();"""


def page(title: str, text: str, link: str, status: int = 200, at: str = "/auth/sign-in") -> HTMLResponse:
    return HTMLResponse(PAGE.format(title=html.escape(title), text=html.escape(text), link=html.escape(link), at=at), status)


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
        go = await signin.begin(to, cookies_of(request))
        return answer(RedirectResponse(go.location, 303), go.cookies)

    @api.get("/auth/callback")
    async def callback(request: Request):
        done = await signin.finish(request.url.query, cookies_of(request))
        return answer(RedirectResponse(done.location, 303), done.cookies)

    @api.post("/auth/sign-out")
    async def sign_out(request: Request):
        """`{location}`: where the page goes next, which is the provider's own sign-out if it has one."""
        gone = await signin.sign_out(cookies_of(request))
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
        return answer(HTMLResponse(PAGE.replace('<p><a href="{at}">{link}</a></p>', f'<form method="post" action="/auth/unlock?n={n}">'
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
    @api.get("/auth/app")
    async def open_app(request: Request, app: str = "", state: str = "", to: str = "/"):
        """On the way into a hosted app (hosting.py). What it answers is the same for one that does not exist and one that is not for
        this person. A page cannot do this in the background or in a frame, only take somebody here."""
        if request.headers.get("sec-fetch-dest", "document") != "document":
            return answer(page("Not opened", "An app can only be opened as a page of its own.", "Wardroom", 403), ())
        user = signin.current(cookies_of(request), touch=False)
        if not user:
            return answer(RedirectResponse("/auth/sign-in?" + urlencode({"to": f"/auth/app?{request.url.query}"}), 303), ())
        about = core.hosting.to_be_told(user.id, app)
        if about:
            mark = secrets.token_urlsafe(16)
            fields = "".join(f'<input type="hidden" name="{k}" value="{html.escape(v)}">' for k, v in (("app", app), ("state", state), ("to", to)))
            text = (f"“{about['name']}” by {about['by']} is told who visits it. When you open it, it gets your name, {user.name or 'which is not known'}, and your address, "
                    f"{user.email or 'which is not known'}. You are asked this once for each app.")
            told = HTMLResponse(ASK.format(title="This app is told who you are", text=html.escape(text), fields=fields, script=f'<script nonce="{mark}">{AFTER_A_LOOK}</script>'))
            told.headers["Content-Security-Policy"] = f"default-src 'none'; script-src 'nonce-{mark}'; style-src 'unsafe-inline'; form-action 'self' {core.hosting.url('enter')}; frame-ancestors 'none'; base-uri 'none'"
            answer(told, ())
            told.headers["Referrer-Policy"] = "same-origin"           # with none at all a browser does not say either where its form comes from
            return told
        location = core.hosting.begin(cookies_of(request).get(SESSION_COOKIE, ""), app, state, to)
        if not location:
            return answer(page("You cannot open this app", "There is no app at this address, or it is not shared with you. Whoever gave you the address can share it "
                               "with you on their Apps page.", "Go to Wardroom", 404, "/"), ())
        return answer(RedirectResponse(location, 303), ())

    @api.post("/auth/app")
    async def go_on(request: Request):
        """Somebody was told that the app learns who they are, and goes on. (From another page this is refused, as every change is.)"""
        user = signin.current(cookies_of(request))
        form = dict(parse_qsl((await request.body())[:4096].decode("latin-1"), keep_blank_values=True))
        if user:
            core.hosting.was_told(user.id, form.get("app", ""))
        return answer(RedirectResponse("/auth/app?" + urlencode({k: form.get(k, "") for k in ("app", "state", "to")}), 303), ())

    @api.get("/auth/signed-out")
    async def signed_out():
        return answer(page("You are signed out", "Your agents carry on with what you gave them.", "Sign in again"), ())

    @api.exception_handler(SignInError)
    async def failed(_: Request, e: SignInError):
        return answer(page("You were not signed in", str(e), "Try again", e.status), e.cookies)


__all__ = ["ConfigError", "SharedAccess", "apps_address", "from_environment", "mount"]
