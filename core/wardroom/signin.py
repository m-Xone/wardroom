"""Signing in to a shared Wardroom through the organization's provider, for the API's routes to call.

    begin      a person wants in: an address to send the browser to, and a cookie that remembers the attempt
    finish     the browser is back with a code: a user, a session cookie, and where to go
    current    every other request: the user this browser is signed in as, or None
    sign_out   end the session here, and an address where the provider can end its own

An attempt (state, nonce, PKCE verifier, where to return) is kept in the browser that began it, in a cookie encrypted
with a key that lives as long as this process. Another browser does not have the cookie, so it cannot finish the attempt;
and beginning costs the server nothing to remember, so a flood of beginnings cannot push out the ones that are real. What
is remembered is which attempts were used, until they would have expired anyway. After a restart, or on another replica,
the cookie cannot be read and the person starts again.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import parse_qsl, unquote, urlencode

from cryptography.fernet import Fernet, InvalidToken

from .oidc import OidcConfig, Provider, SignInError
from .sessions import ABSOLUTE_SECONDS, Disabled, SessionStore, User

SESSION_COOKIE = "__Host-wardroom"
ATTEMPT_COOKIE = "__Host-wardroom-signin-"      # and a name made from the state, so that two tabs can sign in at once
ATTEMPT_SECONDS = 600
MAX_ATTEMPT_COOKIES = 8
# For the answers of all sign-in routes: the callback's address holds the code, which must not be cached or passed on.
# Whoever opened the window loses hold of it, or a page of an app could read where Wardroom sent it.
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "Cross-Origin-Opener-Policy": "same-origin"}

# What the groups claim said, for explaining why somebody is not an administrator.
GROUPS = {
    "listed": "The user is in the administrators' group.",
    "not_listed": "The user is not in the administrators' group.",
    "not_configured": "No administrators' group is configured, so nobody is an administrator.",
    "missing": "The provider sent no groups. It has to be set up to put them in the ID token.",
    "malformed": "The provider sent groups in a form that is not a name or a list of names.",
    "overage": "The user is in more groups than the provider puts in a token, so it left them out. Set it up to send only the "
               "groups assigned to Wardroom, or use an application role instead.",
}

log = logging.getLogger("wardroom")


@dataclass(frozen=True)
class Cookie:
    """One cookie to set. A browser accepts the __Host- prefix only with Secure, Path=/ and no Domain, also when the
    cookie is being removed; that is why removal is a Cookie too and not the framework's delete_cookie."""
    name: str
    value: str = field(repr=False)
    max_age: int                # 0 removes it

    def options(self) -> dict[str, Any]:
        """For `response.set_cookie(**cookie.options())`."""
        return {"key": self.name, "value": self.value, "max_age": self.max_age, "path": "/", "secure": True, "httponly": True,
                "samesite": "lax"}


@dataclass(frozen=True)
class Redirect:
    """Where to send the browser, and the cookies to set on that answer."""
    location: str = field(repr=False)       # to the provider it holds the state
    cookies: tuple[Cookie, ...]


@dataclass(frozen=True)
class SignedIn(Redirect):
    user: User
    groups: str                 # a key of GROUPS


def local_path(value: Any) -> str:
    """`value` if it is an address within this app, otherwise "/".

    Browsers read "//host", "/\\host" and "/<tab>/host" as another site, and proxies may decode or tidy a path before the
    browser sees it. So nothing in the path may look like that, before or after decoding; the query and fragment, which
    cannot change the host, only have to be plain characters."""
    if not isinstance(value, str) or not re.fullmatch(r"/[!-~]{0,1023}", value) or "\\" in value:
        return "/"
    path = re.split(r"[?#]", value, maxsplit=1)[0]
    for _ in range(4):
        if "//" in path or "\\" in path or not path.isprintable() or {".", ".."} & set(path.split("/")):
            return "/"
        decoded = unquote(path)
        if decoded == path:
            return value
        path = decoded
    return "/"                  # encoded over and over: nothing honest looks like that


def groups_say(claims: Mapping[str, Any], claim: str, admin_group: str) -> str:
    """Which key of GROUPS applies. Only "listed" makes an administrator, and only a plain, exact name leads there."""
    if not admin_group:
        return "not_configured"
    elsewhere = claims.get("_claim_names")
    if (isinstance(elsewhere, dict) and claim in elsewhere) or (claim == "groups" and claims.get("hasgroups") is True):
        return "overage"
    value = claims.get(claim)
    if value is None:
        return "missing"
    names = [value] if isinstance(value, str) else value
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return "malformed"
    return "listed" if admin_group in names else "not_listed"


def shown(value: Any, limit: int) -> str:
    """Text from the provider that will be displayed: without control characters, or marks that reverse what follows."""
    return "".join(c for c in value if c.isprintable())[:limit].strip() if isinstance(value, str) else ""


def attempt_cookie(state: str) -> str:
    return ATTEMPT_COOKIE + hashlib.sha256(state.encode()).hexdigest()[:16]


def with_query(url: str, params: dict[str, str]) -> str:
    return url + ("&" if "?" in url else "?") + urlencode(params)


class SignIn:
    def __init__(self, config: OidcConfig, store: SessionStore, clock: Callable[[], float] = time.time,
                 provider: Provider | None = None):
        self.config, self.store, self.clock = config, store, clock
        self.provider = provider or Provider(config, clock)
        self._sealed = Fernet(Fernet.generate_key())
        self._used: dict[str, float] = {}               # state -> when it can be forgotten, oldest first

    # -- beginning ---------------------------------------------------------------------------------
    async def begin(self, return_to: str = "/", cookies: Mapping[str, str] | None = None) -> Redirect:
        """`return_to` is what the browser asked for, unchecked; `cookies` are the request's."""
        try:
            meta = await self.provider.metadata()
        except SignInError as e:
            log.warning("sign-in could not begin: %s", e.detail)
            raise
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        attempt = {"state": state, "nonce": nonce, "verifier": verifier, "to": local_path(return_to),
                   "until": self.clock() + ATTEMPT_SECONDS}
        sealed = self._sealed.encrypt(json.dumps(attempt).encode()).decode()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        location = with_query(meta.authorization_endpoint, {
            "response_type": "code", "client_id": self.config.client_id, "redirect_uri": self.config.redirect_uri,
            "scope": " ".join(self.config.scopes), "state": state, "nonce": nonce,
            "code_challenge": challenge, "code_challenge_method": "S256"})
        # Attempts that were given up leave their cookies for ten minutes; many would make a request too large to accept.
        left = [name for name in cookies or {} if name.startswith(ATTEMPT_COOKIE)]
        gone = tuple(Cookie(name, "", 0) for name in left) if len(left) >= MAX_ATTEMPT_COOKIES else ()
        return Redirect(location, (*gone, Cookie(attempt_cookie(state), sealed, ATTEMPT_SECONDS)))

    # -- finishing ---------------------------------------------------------------------------------
    async def finish(self, query: str, cookies: Mapping[str, str]) -> SignedIn:
        """`query` is the callback's raw query string. SignInError if nobody was signed in, with the cookies to set."""
        clear: tuple[Cookie, ...] = ()
        try:
            answer = read_answer(query)
            attempt = self._take(answer.get("state", ""), cookies)
            clear = (Cookie(attempt_cookie(attempt["state"]), "", 0),)
            claims = await self._ask(answer, attempt)
            groups = groups_say(claims, self.config.groups_claim, self.config.admin_group)
            try:
                user, session_id = self.store.sign_in(
                    self.config.issuer, claims["sub"], email=shown(claims.get("email"), 320),
                    email_verified=claims.get("email_verified") is True, name=shown(claims.get("name"), 200),
                    role="admin" if groups == "listed" else "member", replaces=cookies.get(SESSION_COOKIE, ""))
            except Disabled:
                raise SignInError("disabled", "the user is disabled") from None
        except SignInError as e:
            log.warning("sign-in refused: %s", e.detail)
            e.cookies = clear
            raise
        log.info("user %s signed in as %s (groups: %s)", user.id, user.role, groups)
        return SignedIn(attempt["to"], (*clear, Cookie(SESSION_COOKIE, session_id, ABSOLUTE_SECONDS)), user, groups)

    def _take(self, state: str, cookies: Mapping[str, str]) -> dict:
        """The attempt with this state, if this browser began it, in time, and has not used it. Using it up comes before
        anything else is done with it, so that two answers arriving together cannot both count."""
        now = self.clock()
        while self._used and next(iter(self._used.values())) <= now:
            del self._used[next(iter(self._used))]
        try:
            attempt = json.loads(self._sealed.decrypt(cookies.get(attempt_cookie(state), "").encode()))
        except (InvalidToken, ValueError):
            raise SignInError("stale", "this browser has no sign-in under way that matches the answer") from None
        if not state or attempt["state"] != state or state in self._used:
            raise SignInError("stale", "the sign-in was already used")
        if not attempt["until"] - ATTEMPT_SECONDS <= now < attempt["until"]:
            raise SignInError("stale", "the sign-in took too long")
        self._used[state] = now + ATTEMPT_SECONDS
        return attempt

    async def _ask(self, answer: dict[str, str], attempt: dict) -> dict:
        """The verified claims of whoever the provider sent back."""
        # RFC 9207. An answer from another provider must not have its code, or its error, taken for ours.
        if "iss" in answer:
            if answer["iss"] != self.config.issuer:
                raise SignInError("unverified", "the answer names another issuer")
        elif (await self.provider.metadata()).names_itself:
            raise SignInError("unverified", "the answer does not name its issuer, which this provider always does")
        if "error" in answer:
            known = answer["error"] in ("access_denied", "login_required", "interaction_required", "consent_required",
                                        "account_selection_required", "invalid_request", "invalid_scope", "unauthorized_client",
                                        "unsupported_response_type", "server_error", "temporarily_unavailable")
            error = answer["error"] if known else "an error that is not in the standard"
            raise SignInError("unavailable" if error in ("server_error", "temporarily_unavailable") else "refused",
                              f"the provider answered with {error}")
        if not answer.get("code"):
            raise SignInError("refused", "the answer has neither a code nor an error")
        return await self.provider.verify(await self.provider.exchange(answer["code"], attempt["verifier"]), attempt["nonce"])

    # -- signed in ---------------------------------------------------------------------------------
    def current(self, cookies: Mapping[str, str], touch: bool = True) -> User | None:
        """Who is signed in. This asks only the database, so it works while the provider does not."""
        return self.store.check(cookies.get(SESSION_COOKIE, ""), touch)

    async def sign_out(self, cookies: Mapping[str, str]) -> Redirect:
        """End this browser's session, then say where to go: the provider's own sign-out if it has one, else "/". Not
        knowing the provider's address is no reason to keep anybody signed in, so that failure is only logged."""
        self.store.revoke(cookies.get(SESSION_COOKIE, ""))
        location = self.config.after_sign_out or "/"
        try:
            end = (await self.provider.metadata()).end_session_endpoint
        except SignInError as e:
            log.warning("signed out here only: %s", e.detail)
            end = ""
        if end:
            back = {"post_logout_redirect_uri": self.config.after_sign_out} if self.config.after_sign_out else {}
            location = with_query(end, {"client_id": self.config.client_id, **back})
        return Redirect(location, (Cookie(SESSION_COOKIE, "", 0),))


def read_cookies(headers: list[str]) -> dict[str, str]:
    """The cookies of a request, exactly as the browser names them. Frameworks take away more than spaces around a name, and then a cookie
    that any host of the same domain may set looks like one with the __Host- prefix. One of ours that is there twice counts as none."""
    found: dict[str, str] = {}
    twice = set()
    for part in (p for h in headers for p in h.split(";")):
        name, equals, value = part.strip(" \t").partition("=")
        if equals:
            if name in found:
                twice.add(name)
            found[name] = value[1:-1] if len(value) > 1 and value[0] == value[-1] == '"' else value          # set so because of the = in it
    return {k: v for k, v in found.items() if not (k in twice and k.startswith("__Host-"))}


def read_answer(query: str) -> dict[str, str]:
    """The parameters of an authorization response. One that is given twice could be read differently by two readers, and
    the standard forbids it."""
    try:
        if len(query) > 16_384:
            raise ValueError
        pairs = parse_qsl(query, keep_blank_values=True, errors="strict", max_num_fields=50)
    except ValueError:
        raise SignInError("stale", "the answer cannot be read") from None
    answer = dict(pairs)
    if len(answer) != len(pairs):
        raise SignInError("stale", "the answer gives a parameter twice")
    return answer
