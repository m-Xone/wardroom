"""Stand-ins for the crypto tests: a clock, a KMS that counts and fails on request, and a Transit server."""
from __future__ import annotations

import asyncio
import base64
import json
import os

from aiohttp import web
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from wardroom.crypto import KMSRefused, KMSUnavailable


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class CountingKMS:
    """Wraps for real, counts, and can be told to be away, to refuse or to wait."""

    def __init__(self, name="a"):
        self.mark, self.key = f"fake-{name}:", AESGCM(os.urandom(32))
        self.wraps = self.unwraps = 0
        self.away = self.refuse = False
        self.refuse_context = ""
        self.gate: asyncio.Event | None = None
        self.away_after: int | None = None

    def recognizes(self, wrapped):
        return wrapped.startswith(self.mark)

    async def _answer(self):
        if self.gate:
            await self.gate.wait()
        await asyncio.sleep(0)
        if self.away_after is not None:
            self.away_after -= 1
            self.away = self.away or self.away_after < 0
        if self.away:
            raise KMSUnavailable("away")
        if self.refuse:
            raise KMSRefused("no")

    async def wrap(self, key, context):
        self.wraps += 1
        await self._answer()
        nonce = os.urandom(12)
        return self.mark + base64.b64encode(nonce + self.key.encrypt(nonce, key, context.encode())).decode()

    async def unwrap(self, wrapped, context):
        self.unwraps += 1
        if context == self.refuse_context:
            raise KMSRefused("no")
        await self._answer()
        raw = base64.b64decode(wrapped[len(self.mark):])
        try:
            return self.key.decrypt(raw[:12], raw[12:], context.encode())
        except InvalidTag:
            raise KMSRefused("does not unwrap") from None


class FakeTransit:
    """The two Transit operations as Vault does them: a derived key needs a context and makes a key from it, one that is
    not derived ignores it, and associated data is authenticated by the versions that know it."""

    def __init__(self, *, derived=True, knows_aad=True, tokens=("good-token",)):
        self.derived, self.knows_aad, self.tokens = derived, knows_aad, set(tokens)
        self.versions, self.requests = [os.urandom(32)], []
        self.status: int | None = None
        self.body: str | None = None
        self.delay = 0.0
        self.on_request = None

    def _key(self, version, context):
        root = self.versions[version - 1]
        return AESGCM(HKDF(hashes.SHA256(), 32, None, context).derive(root) if self.derived else root)

    async def handle(self, request):
        body = await request.json()
        self.requests.append((request.path, dict(request.headers), body))
        if self.on_request:
            self.on_request()
        if self.delay:
            await asyncio.sleep(self.delay)

        def no(status, text):
            return web.json_response({"errors": [text]}, status=status)
        if self.status:
            headers = {"Location": "/elsewhere"} if self.status == 307 else {}
            # A server that repeats what it was sent must not get it into our logs.
            return web.Response(status=self.status, text=json.dumps({"errors": [json.dumps(body), request.headers["X-Vault-Token"]]}), headers=headers)
        if self.body is not None:
            return web.Response(text=self.body)
        if request.headers.get("X-Vault-Token") not in self.tokens:
            return no(403, "permission denied")
        if request.match_info["key"] != "wardroom":
            return no(404, "no key")
        if self.derived and not body.get("context"):
            return no(400, "missing 'context' for key derivation")
        context = base64.b64decode(body.get("context", ""))
        aad = base64.b64decode(body.get("associated_data", "")) if self.knows_aad else b""
        if request.match_info["action"] == "encrypt":
            version, nonce = len(self.versions), os.urandom(12)
            raw = nonce + self._key(version, context).encrypt(nonce, base64.b64decode(body["plaintext"]), aad)
            return web.json_response({"data": {"ciphertext": f"vault:v{version}:{base64.b64encode(raw).decode()}", "key_version": version}})
        _, version, sealed = body["ciphertext"].split(":")
        raw = base64.b64decode(sealed)
        try:
            plain = self._key(int(version[1:]), context).decrypt(raw[:12], raw[12:], aad)
        except InvalidTag:
            return no(400, "cipher: message authentication failed")
        return web.json_response({"data": {"plaintext": base64.b64encode(plain).decode()}})

    async def __aenter__(self):
        app = web.Application()
        app.router.add_post("/v1/{mount:.+}/{action}/{key}", self.handle)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.address = "http://127.0.0.1:%d" % site._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        await self.runner.cleanup()
