"""An OpenID Connect provider for tests: a real HTTP server with real RSA and EC keys, which can be told to misbehave."""
from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import json
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, parse_qsl, unquote_plus, urlencode, urlsplit

import jwt
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from wardroom.oidc import OidcConfig, Provider
from wardroom.db import SCHEMA
from wardroom.sessions import SessionStore
from wardroom.signin import SignIn

START = 1_800_000_000.0
SECRET = "s3cret+with/odd=chars&more"
CLIENT = "wardroom client"
CALLBACK = "https://wardroom.example/auth/callback"
RSA_KEY = rsa.generate_private_key(65537, 2048)
OTHER_KEY = rsa.generate_private_key(65537, 2048)
EC_KEY = ec.generate_private_key(ec.SECP256R1())
ED_KEY = ed25519.Ed25519PrivateKey.generate()


def sync(test):
    """Tests are coroutines; pytest is given a plain function."""
    @functools.wraps(test)
    def run(*args, **kwargs):
        asyncio.run(test(*args, **kwargs))
    return run


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now


def algorithm_of(key):
    return {rsa.RSAPrivateKey: "RS256", ec.EllipticCurvePrivateKey: "ES256"}.get(
        next((t for t in (rsa.RSAPrivateKey, ec.EllipticCurvePrivateKey) if isinstance(key, t)), None), "EdDSA")


def public_jwk(key, kid, **extra):
    alg = algorithm_of(key)
    made = jwt.get_algorithm_by_name(alg).to_jwk(key.public_key(), as_dict=True)
    made.pop("key_ops", None)
    return {k: v for k, v in {**made, "kid": kid, "use": "sig", "alg": alg, **extra}.items() if v is not None}


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class FakeProvider:
    def __init__(self, clock):
        self.clock, self.issuer = clock, ""
        self.person = {"sub": "alice-1", "email": "alice@example.com", "email_verified": True, "name": "Alice"}
        self.keys = [public_jwk(RSA_KEY, "k1")]
        self.signer, self.header = RSA_KEY, {"kid": "k1"}
        self.metadata, self.claims = {}, {}         # changes to the discovery document and the ID token; None removes
        self.replies = {}                           # path -> a handler that answers instead
        self.forge = None                           # claims -> token, instead of signing it
        self.secret = SECRET                        # None: a public client
        self.codes, self.asked, self.tokens = {}, [], []

    def count(self, path):
        return sum(1 for p in self.asked if p == path)

    async def serve(self, request):
        self.asked.append(request.path)
        if request.path in self.replies:
            return await self.replies[request.path](request)
        if request.path == "/.well-known/openid-configuration":
            doc = {"issuer": self.issuer, "authorization_endpoint": self.issuer + "/authorize?tenant=a",
                   "token_endpoint": self.issuer + "/token", "jwks_uri": self.issuer + "/keys",
                   "end_session_endpoint": self.issuer + "/logout", **self.metadata}
            return web.json_response({k: v for k, v in doc.items() if v is not None})
        if request.path == "/keys":
            return web.json_response({"keys": self.keys})
        if request.path == "/token":
            return await self.token(request)
        return web.Response(status=404)

    def authorize(self, location, **changes):
        """What the person's browser brings back after signing in at `location`: the callback's query string."""
        asked = dict(parse_qsl(urlsplit(location).query))
        assert location.startswith(self.issuer + "/authorize?tenant=a&")
        assert asked["client_id"] == CLIENT and asked["redirect_uri"] == CALLBACK and asked["response_type"] == "code"
        assert asked["code_challenge_method"] == "S256" and "openid" in asked["scope"].split()
        code = "code-" + secrets.token_urlsafe(16)
        self.codes[code] = asked
        answer = {"code": code, "state": asked["state"], **changes}
        return urlencode({k: v for k, v in answer.items() if v is not None})

    def authenticated(self, request, form):
        if self.secret is None:
            return "client_secret" not in form and "Authorization" not in request.headers and form["client_id"] == [CLIENT]
        if "Authorization" in request.headers:
            pair = base64.b64decode(request.headers["Authorization"].removeprefix("Basic ")).decode().split(":")
            return [unquote_plus(p) for p in pair] == [CLIENT, self.secret]
        return form.get("client_secret") == [self.secret] and form["client_id"] == [CLIENT]

    async def token(self, request):
        form = parse_qs(await request.text())
        if not self.authenticated(request, form):
            return web.json_response({"error": "invalid_client"}, status=401)
        asked = self.codes.pop(form["code"][0], None)
        if (asked is None or b64(hashlib.sha256(form["code_verifier"][0].encode()).digest()) != asked["code_challenge"]
                or form["redirect_uri"] != [asked["redirect_uri"]]):
            return web.json_response({"error": "invalid_grant", "error_description": "canary-description"}, status=400)
        now = int(self.clock())
        claims = {"iss": self.issuer, "aud": CLIENT, "iat": now, "exp": now + 300, "nonce": asked["nonce"], **self.person, **self.claims}
        claims = {k: v for k, v in claims.items() if v is not None}
        made = self.forge(claims) if self.forge else jwt.encode(claims, self.signer, algorithm_of(self.signer), headers=self.header)
        self.tokens.append(made)
        return web.json_response({"access_token": "canary-access-token", "token_type": "Bearer", "id_token": made})


class World:
    """A provider, a Wardroom that trusts it, and a clock that both read."""

    def __init__(self, clock, provider, signin, conn):
        self.clock, self.provider, self.signin, self.conn, self.store = clock, provider, signin, conn, signin.store

    async def go(self, browser, return_to="/", **changes):
        """The whole way through, for one browser (a dict of its cookies)."""
        start = await self.signin.begin(return_to, browser)
        accept(browser, start.cookies)
        done = await self.signin.finish(self.provider.authorize(start.location, **changes), browser)
        accept(browser, done.cookies)
        return done


def accept(browser, cookies):
    for c in cookies:
        if c.max_age:
            browser[c.name] = c.value
        else:
            browser.pop(c.name, None)


def database():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    for table in ("users", "sessions"):
        conn.execute(re.search(rf"CREATE TABLE IF NOT EXISTS {table} .*?;", SCHEMA, re.S)[0])
    return conn


@asynccontextmanager
async def provider(tmp_path, clock, *, public=False, **config):
    """A provider that is up, and the settings of a Wardroom that trusts it."""
    fake = FakeProvider(clock)
    runner = web.ServerRunner(web.Server(fake.serve), shutdown_timeout=0.1)      # some handlers never finish
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    fake.issuer = f"http://127.0.0.1:{runner.addresses[0][1]}"
    fake.stop = runner.cleanup
    secret = None
    if public:
        fake.secret = None
    else:
        secret = tmp_path / "client_secret"
        secret.write_text(SECRET + "\n", encoding="utf-8")
    try:
        yield fake, OidcConfig(**{"issuer": fake.issuer, "client_id": CLIENT, "redirect_uri": CALLBACK, "client_secret_file": secret,
                                  "admin_group": "wardroom-admins", **config})
    finally:
        await runner.cleanup()


@asynccontextmanager
async def world(tmp_path, *, public=False, timeout=5.0, **config):
    clock = Clock()
    async with provider(tmp_path, clock, public=public, **config) as (fake, settings):
        conn = database()
        try:
            yield World(clock, fake, SignIn(settings, SessionStore(conn, clock), clock, Provider(settings, clock, timeout)), conn)
        finally:
            conn.close()


def unsigned(claims, header):
    return ".".join(b64(json.dumps(part).encode()) for part in (header, claims)) + "."
