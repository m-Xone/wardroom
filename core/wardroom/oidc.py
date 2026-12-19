"""The organization's OpenID Connect provider: finding it, exchanging a code with it, and checking the ID token it returns.

A deployment trusts one provider, named by its issuer. Everything here is a question put to that provider; what to do
with the answer (cookies, users, sessions) is in signin.py and sessions.py.

The provider is trusted to say who somebody is, and nothing more: its answers are bounded in size and time, redirects
are not followed, and a token is believed only after its signature, issuer, audience, times and nonce are checked.
A failure is a SignInError whose text can be shown to the person signing in. No text made here, for a person or for the
log, contains a token, a code, a secret or anything else that the other side sent.
"""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote_plus, urlsplit

import aiohttp
import jwt

KEEP_SECONDS = 3600             # how long the discovery document and the keys are used before they are read again
KEY_REFRESH_SECONDS = 30        # at most one early refresh of the keys in this time, whatever key ids tokens name
RETRY_SECONDS = 5               # after a failed request, how long the failure is repeated without asking again
TIMEOUT_SECONDS = 10
MAX_BYTES = 512 * 1024
LEEWAY_SECONDS = 60             # how far the provider's clock may be from ours

# Asymmetric only. With HMAC the "key" would be something public or shared, and "none" is no signature at all. The key
# type and curve belong to the algorithm, so that a token cannot have a key used in a way it was not published for.
ALGORITHMS = {"RS256": ("RSA", None), "RS384": ("RSA", None), "RS512": ("RSA", None),
              "PS256": ("RSA", None), "PS384": ("RSA", None), "PS512": ("RSA", None),
              "ES256": ("EC", "P-256"), "ES384": ("EC", "P-384"), "ES512": ("EC", "P-521"), "EdDSA": ("OKP", "Ed25519")}

# reason -> (HTTP status to answer with, what to tell the person)
REASONS = {
    "unavailable": (503, "Your organization's sign-in service cannot be reached. Anyone already signed in is not affected. "
                         "Try again in a few minutes."),
    "bad_provider": (502, "Your organization's sign-in service gave an answer that Wardroom cannot use. "
                          "An administrator should check the sign-in settings and Wardroom's log."),
    "misconfigured": (500, "Sign-in is not set up correctly. An administrator should check the sign-in settings and Wardroom's "
                           "log."),
    "stale": (400, "This sign-in took too long, was already used, or was begun in another browser. Start again."),
    "refused": (403, "Your organization's sign-in service did not complete the sign-in. Start again, or ask an administrator "
                     "whether you have access to Wardroom."),
    "unverified": (403, "The answer from your organization's sign-in service could not be verified, so you were not signed in. "
                        "Start again; if it keeps happening, tell an administrator."),
    "disabled": (403, "Your Wardroom account is disabled. An administrator can enable it."),
}

log = logging.getLogger("wardroom")


class ConfigError(ValueError):
    """The sign-in settings cannot be used. The message is for the administrator."""


class SignInError(RuntimeError):
    """Nobody was signed in. `str()` is for the person at the browser; `detail` is for the log, and is just as safe.
    `cookies` are to be set on the error page: they clear what the failed attempt left in the browser."""

    def __init__(self, reason: str, detail: str = ""):
        self.reason, self.detail = reason, detail
        self.status, message = REASONS[reason]
        self.cookies: tuple = ()
        super().__init__(message)


def usable_url(url: Any, loopback: bool) -> bool:
    """Whether `url` is https, or, where `loopback` allows it, http to this machine. A URL that two parsers could read
    differently (whitespace, backslashes, a user name before the host) is not usable."""
    if not isinstance(url, str) or not re.fullmatch(r"[!-~]{1,2048}", url) or "\\" in url or "#" in url:
        return False
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname, parts.port        # .port raises for a port that is not a number
    except ValueError:
        return False
    if not host or "@" in parts.netloc:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and loopback and is_loopback(host))


def is_loopback(host: str) -> bool:
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class OidcConfig:
    issuer: str                             # exactly as the provider writes it, including a final slash if it has one
    client_id: str
    redirect_uri: str                       # this deployment's callback, as registered with the provider
    client_secret_file: Path | None = None  # None: a public client, which has PKCE only
    admin_group: str = ""                   # members of this group are administrators; "" means nobody is
    groups_claim: str = "groups"            # the name of a top-level claim of the ID token
    scopes: tuple[str, ...] = ("openid", "email", "profile")
    after_sign_out: str = ""                # where the provider sends the browser afterwards; must be registered there

    def __post_init__(self) -> None:
        if not usable_url(self.issuer, True) or "?" in self.issuer:
            raise ConfigError("The issuer must be an https address without a query (http is accepted for this machine only).")
        for name, url in (("callback", self.redirect_uri), ("after-sign-out", self.after_sign_out)):
            if not usable_url(url, True) and (url or name == "callback"):
                raise ConfigError(f"The {name} address must be https (http is accepted for this machine only).")
        if not self.client_id or not self.groups_claim:
            raise ConfigError("The client id and the name of the groups claim must not be empty.")
        if isinstance(self.scopes, str) or "openid" not in self.scopes:
            raise ConfigError("The scopes must be a list that includes 'openid'.")
        self.client_secret()                    # a missing file is better found at start than at the first sign-in

    def client_secret(self) -> str:
        """Read each time it is needed, so that a replaced secret is used without a restart."""
        if self.client_secret_file is None:
            return ""
        try:
            secret = Path(self.client_secret_file).read_text(encoding="utf-8").strip("\r\n")
        except (OSError, UnicodeDecodeError) as e:
            why = type(e).__name__
            raise ConfigError(f"The client secret file cannot be read ({why}): {self.client_secret_file}") from None
        if not secret:
            raise ConfigError(f"The client secret file is empty: {self.client_secret_file}")
        return secret


@dataclass(frozen=True)
class Metadata:
    """The parts of the discovery document that are used."""
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    end_session_endpoint: str               # "" if the provider has none that can be used
    names_itself: bool                      # it promises `iss` in every authorization response (RFC 9207)
    secret_in_body: bool                    # it does not take the client secret in the Authorization header


@dataclass
class _Kept:
    """Something read from the provider, and when it was last asked for."""
    value: Any = None
    read_at: float = float("-inf")
    failed_at: float = float("-inf")
    failure: SignInError | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Provider:
    def __init__(self, config: OidcConfig, clock: Callable[[], float] = time.time, timeout: float = TIMEOUT_SECONDS):
        self.config, self.clock, self.timeout = config, clock, timeout
        self._loopback = urlsplit(config.issuer).scheme == "http"   # only a development provider may use http itself
        self._metadata, self._keys = _Kept(), _Kept()
        self._keys_hurried_at = float("-inf")

    # -- what the provider publishes ---------------------------------------------------------------
    def _within(self, since: float, seconds: float) -> bool:
        return 0 <= self.clock() - since < seconds          # a clock that was set back counts as time passed

    async def _get(self, kept: _Kept, read: Callable[[], Any]) -> Any:
        """The kept value, or a new one. One request at a time: whoever waited uses what the first one got."""
        async with kept.lock:
            if self._within(kept.read_at, KEEP_SECONDS):
                return kept.value
            if self._within(kept.failed_at, RETRY_SECONDS) and kept.failure:
                raise SignInError(kept.failure.reason, kept.failure.detail)
            return await self._read(kept, read)

    async def _read(self, kept: _Kept, read: Callable[[], Any]) -> Any:
        try:
            value = await read()
        except SignInError as e:
            kept.failed_at, kept.failure = self.clock(), e
            raise
        kept.value, kept.read_at = value, self.clock()
        return value

    async def metadata(self) -> Metadata:
        return await self._get(self._metadata, self._read_metadata)

    async def _read_metadata(self) -> Metadata:
        address = self.config.issuer.removesuffix("/") + "/.well-known/openid-configuration"
        doc = await self._document(address, "discovery document")
        if doc.get("issuer") != self.config.issuer:
            raise SignInError("bad_provider", "the discovery document is for another issuer than the one configured; they must "
                                              "be the same to the letter, a final slash included")
        for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not usable_url(doc.get(name), self._loopback):
                raise SignInError("bad_provider", f"the discovery document has no usable {name}")
        pkce = doc.get("code_challenge_methods_supported")
        if pkce is not None and not (isinstance(pkce, list) and "S256" in pkce):    # some do not say; they are sent it anyway
            raise SignInError("bad_provider", "the provider says that it does not support PKCE with S256")
        methods = doc.get("token_endpoint_auth_methods_supported")
        in_body = isinstance(methods, list) and "client_secret_basic" not in methods
        if self.config.client_secret_file and in_body and "client_secret_post" not in methods:
            raise SignInError("bad_provider", "the provider does not accept a client secret")
        end = doc.get("end_session_endpoint")
        return Metadata(doc["authorization_endpoint"], doc["token_endpoint"], doc["jwks_uri"],
                        end if usable_url(end, self._loopback) else "",
                        doc.get("authorization_response_iss_parameter_supported") is True, in_body)

    async def _read_keys(self) -> list[dict]:
        doc = await self._document((await self.metadata()).jwks_uri, "key set")
        keys = doc.get("keys")
        keys = [k for k in keys if isinstance(k, dict)][:100] if isinstance(keys, list) else []
        if not keys:
            raise SignInError("bad_provider", "the provider's key set holds no keys")
        return keys

    async def _keys_again(self) -> list[dict]:
        """The keys, read anew because a token names one we do not have: that is how rotation shows itself. Anyone can
        name a key that does not exist, so this happens rarely however often it is asked for."""
        async with self._keys.lock:
            if self._within(self._keys_hurried_at, KEY_REFRESH_SECONDS):
                return self._keys.value or []
            self._keys_hurried_at = self.clock()
            return await self._read(self._keys, self._read_keys)

    # -- talking to it -----------------------------------------------------------------------------
    async def _document(self, url: str, what: str) -> dict:
        status, doc = await self._request("GET", url, what)
        if status != 200 or doc is None:
            raise SignInError("unavailable" if status >= 500 or status == 429 else "bad_provider",
                              f"the provider's {what} is not a JSON object (HTTP status {status})")
        return doc

    async def _request(self, method: str, url: str, what: str, **sent: Any) -> tuple[int, dict | None]:
        """The status, and the body if it is a JSON object. Errors are named by their type only: their text can quote
        the request, and the request can hold the code and the client secret."""
        body = bytearray()
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout), cookie_jar=aiohttp.DummyCookieJar(),
                                        headers={"Accept": "application/json", "Accept-Encoding": "identity"},
                                        auto_decompress=False)      # a small answer that unpacks to a huge one stays small
        try:
            async with session, session.request(method, url, allow_redirects=False, **sent) as response:
                async for chunk in response.content.iter_chunked(65536):
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise SignInError("bad_provider", f"the provider's {what} is larger than {MAX_BYTES} bytes")
                status = response.status
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            why = type(e).__name__
            raise SignInError("unavailable", f"no answer to the request for the provider's {what} ({why})") from None
        if 300 <= status < 400:
            raise SignInError("bad_provider", f"the provider redirected the request for its {what}, which is not followed")
        try:
            doc = json.loads(body)
        except (ValueError, RecursionError):
            doc = None
        return status, doc if isinstance(doc, dict) else None

    async def exchange(self, code: str, verifier: str) -> str:
        """The ID token for an authorization code. The access token that comes with it has no use here and is dropped."""
        cfg, meta = self.config, await self.metadata()
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": cfg.redirect_uri, "code_verifier": verifier}
        headers = {}
        try:
            secret = cfg.client_secret()
        except ConfigError as e:
            raise SignInError("misconfigured", str(e)) from None
        if secret and not meta.secret_in_body:
            pair = f"{quote_plus(cfg.client_id)}:{quote_plus(secret)}"      # RFC 6749, 2.3.1: encoded, then joined
            headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
        else:
            form["client_id"] = cfg.client_id
            if secret:
                form["client_secret"] = secret
        status, doc = await self._request("POST", meta.token_endpoint, "token", data=form, headers=headers)
        if status >= 500 or status == 429:
            raise SignInError("unavailable", f"the provider's token endpoint answered with HTTP status {status}")
        if status != 200:
            error = (doc or {}).get("error")
            if error in ("invalid_client", "unauthorized_client"):
                raise SignInError("misconfigured", f"the provider does not accept Wardroom's client id or secret ({error})")
            raise SignInError("refused", f"the provider did not accept the code (HTTP status {status})")
        token = (doc or {}).get("id_token")
        if not isinstance(token, str) or not token:
            raise SignInError("bad_provider", "the provider's answer to the code has no ID token")
        return token

    # -- believing it ------------------------------------------------------------------------------
    async def verify(self, token: str, nonce: str) -> dict:
        """The claims of an ID token (OpenID Connect Core, 3.1.3.7), or SignInError."""
        try:
            header = jwt.get_unverified_header(token)
        except (jwt.PyJWTError, ValueError, TypeError, RecursionError):
            raise SignInError("unverified", "the ID token cannot be read") from None
        alg, kid = header.get("alg"), header.get("kid")
        if not isinstance(alg, str) or alg not in ALGORITHMS:
            raise SignInError("unverified", "the ID token is not signed with an algorithm that is accepted")
        if "crit" in header:            # extensions that must be understood, and none are
            raise SignInError("unverified", "the ID token needs an extension that is not supported")
        keys = matching(await self._get(self._keys, self._read_keys), alg, kid)
        claims = self._signed(token, alg, keys)
        if claims is None and (kid is None or not keys):
            claims = self._signed(token, alg, matching(await self._keys_again(), alg, kid))
        if claims is None:
            raise SignInError("unverified", "the ID token is not signed with a key of the provider")
        self._check_claims(claims, nonce)
        return claims

    def _signed(self, token: str, alg: str, keys: list[Any]) -> dict | None:
        """The claims if one of the keys made the signature, and the token is from this provider for this client."""
        options = {"require": ["iss", "sub", "aud", "exp", "iat", "nonce"],
                   "verify_exp": False, "verify_iat": False, "verify_nbf": False}       # _check_claims, by our own clock
        for key in keys:
            try:
                return jwt.decode(token, key, algorithms=[alg], audience=self.config.client_id, issuer=self.config.issuer,
                                  options=options)
            except jwt.InvalidSignatureError:
                continue
            except (jwt.PyJWTError, ValueError, TypeError, RecursionError) as e:
                raise SignInError("unverified", f"the ID token was refused ({type(e).__name__})") from None
        return None

    def _check_claims(self, claims: dict, nonce: str) -> None:
        def refuse(why: str) -> None:
            raise SignInError("unverified", f"the ID token was refused: {why}")
        now, times = self.clock(), {}
        for name in ("exp", "iat", "nbf"):
            value = times[name] = claims.get(name, 0 if name == "nbf" else None)
            # The range also turns away NaN, which Python's JSON reader accepts and which no later comparison would stop.
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < 1e12:
                refuse(f"its '{name}' is not a time")
        if now >= times["exp"] + LEEWAY_SECONDS:
            refuse("it has expired")
        if times["iat"] > now + LEEWAY_SECONDS or times["nbf"] > now + LEEWAY_SECONDS:
            refuse("it is from the future; compare this machine's clock with the provider's")
        several = isinstance(claims["aud"], list) and len(claims["aud"]) > 1
        if (several or "azp" in claims) and claims.get("azp") != self.config.client_id:
            refuse("it was issued to another client")
        if not nonce or claims["nonce"] != nonce:
            refuse("it does not belong to this sign-in")
        subject = claims["sub"]
        if not isinstance(subject, str) or not 0 < len(subject) <= 255 or not subject.isprintable():
            refuse("its subject cannot be used")


def matching(keys: list[dict], alg: str, kid: Any) -> list[Any]:
    """The published keys that may have signed a token with this header. Without a key id there must be only one."""
    kty, crv = ALGORITHMS[alg]
    found = []
    for k in keys:
        if (k.get("kty") != kty or (crv and k.get("crv") != crv) or k.get("use", "sig") != "sig" or k.get("alg", alg) != alg
                or (kid is not None and k.get("kid") != kid) or "d" in k):          # "d": a private key, published
            continue
        try:
            key = jwt.PyJWK(k, algorithm=alg).key
        except (jwt.PyJWTError, ValueError, TypeError, KeyError):
            continue            # one key that cannot be read does not spoil the others
        if kty != "RSA" or 2048 <= key.key_size <= 8192:
            found.append(key)
    return found if kid is not None or len(found) == 1 else []
