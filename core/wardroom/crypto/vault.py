"""The organization key in HashiCorp Vault's Transit engine, which wraps and unwraps without ever giving the key out.

Make the key with derivation on, and give Wardroom only the two operations it needs:

    vault write transit/keys/wardroom type=aes256-gcm96 derived=true
    path "transit/encrypt/wardroom" { capabilities = ["update"] }      # not "create", which would let a typo make a key
    path "transit/decrypt/wardroom" { capabilities = ["update"] }

The context is sent both as Transit's `context`, from which a derived key makes a key per user, and as `associated_data`,
which the cipher authenticates. Either is enough. Vault ignores the first on a key that is not derived, and old versions
ignore the second, both without a word; so before first use this asks for something wrapped for one context to be unwrapped
for another, and does not go on if that works.

What Vault says about a failure is not passed on: only the status is, which cannot contain anything secret.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import json
import os
import re
import ssl
from pathlib import Path
from urllib.parse import quote, urlsplit

import aiohttp

from .errors import KMSRefused, KMSUnavailable
from .values import pack

MAX_ANSWER = 65_536
# 404 is a wrong mount or key name. 412 (a replica that is behind), 429 and every 5xx (sealed, in standby, overloaded) pass.
REFUSED = {400, 401, 403, 404, 405, 413, 415}


def _loopback(host: str) -> bool:
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class VaultTransit:
    def __init__(self, address: str, key: str, token_file: Path, *, mount: str = "transit", namespace: str = "",
                 ca_file: Path | None = None, timeout: float = 10.0, allow_http: bool = False):
        """`token_file` is read for every request, so whatever renews the token only has to replace the file.
        `allow_http` is for a mesh that encrypts by itself: user keys are in these requests."""
        parts = urlsplit(address)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.query or parts.fragment:
            raise ValueError("the address of Vault has to look like https://vault.example.com:8200")
        if parts.scheme == "http" and not allow_http and not _loopback(parts.hostname):
            raise ValueError("Vault has to be reached over https, or on this machine: user keys travel in the requests")
        self.address, self.key, self.mount, self.namespace = address.rstrip("/"), key, mount.strip("/"), namespace
        if not key or not self.mount:
            raise ValueError("Vault needs the name of a Transit mount and of a key")
        self.token_file, self.timeout = Path(token_file), timeout
        self._ssl = ssl.create_default_context(cafile=str(ca_file) if ca_file else None) if parts.scheme == "https" else None
        self._binds = False

    def __repr__(self) -> str:
        return f"VaultTransit({self.address!r}, {self.mount + '/' + self.key!r})"

    def recognizes(self, wrapped: str) -> bool:
        return wrapped.startswith("vault:v")

    def older(self, wrapped: str, newest: str) -> bool:
        """The version is in what Vault makes: vault:v<number>:<the rest>."""
        was, is_now = (re.match(r"vault:v(\d{1,9}):", w) for w in (wrapped, newest))
        return bool(was and is_now) and int(was[1]) < int(is_now[1])

    async def wrap(self, key: bytes, context: str) -> str:
        await self._check_binding()
        return await self._encrypt(key, context)

    async def unwrap(self, wrapped: str, context: str) -> bytes:
        await self._check_binding()
        return await self._decrypt(wrapped, context)

    async def _encrypt(self, key: bytes, context: str) -> str:
        wrapped = await self._ask("encrypt", "ciphertext", {"plaintext": base64.b64encode(key).decode("ascii"), **self._bound(context)})
        if not self.recognizes(wrapped):
            raise KMSUnavailable("Vault answered an encryption with something that is not a ciphertext")
        return wrapped

    async def _decrypt(self, wrapped: str, context: str) -> bytes:
        plain = await self._ask("decrypt", "plaintext", {"ciphertext": wrapped, **self._bound(context)})
        try:
            return base64.b64decode(plain, validate=True)
        except binascii.Error:
            pass
        raise KMSUnavailable("Vault answered a decryption with something that is not base64")

    @staticmethod
    def _bound(context: str) -> dict[str, str]:
        if not context:
            raise ValueError("wrapping needs a context")
        encoded = base64.b64encode(pack("wardroom/organization-key", "1", context)).decode("ascii")
        return {"context": encoded, "associated_data": encoded}

    async def _check_binding(self) -> None:
        if self._binds:
            return
        probe = await self._encrypt(os.urandom(32), "check:one")
        await self._decrypt(probe, "check:one")          # so that the refusal below is about the context and nothing else
        try:
            await self._decrypt(probe, "check:another")
        except KMSRefused as e:
            if e.status != 400:
                raise
            self._binds = True
            return
        raise KMSRefused(f"the Transit key {self.key} ignores the context, so users' keys could be exchanged. Make it with "
                         "type=aes256-gcm96 derived=true")

    def _token(self) -> str:
        try:
            token = self.token_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            token = ""
        if not token or not token.isascii() or not token.isprintable():
            # Counted as temporary: the file may be about to be replaced.
            raise KMSUnavailable(f"there is no usable Vault token in {self.token_file}")
        return token

    async def _ask(self, action: str, wanted: str, body: dict) -> str:
        token = self._token()
        status, raw = await self._post(action, token, body)
        if status == 403:        # the token may have been replaced between reading it and using it
            newer = self._token()
            if newer != token:
                status, raw = await self._post(action, newer, body)
        if status in REFUSED:
            raise KMSRefused(f"Vault refused to {action} with {self.mount}/{self.key} (status {status})", status)
        if status != 200:        # a redirect too: following it would hand the token and the key to whoever it names
            raise KMSUnavailable(f"Vault could not {action} with {self.mount}/{self.key} (status {status})")
        try:
            value = json.loads(raw)["data"][wanted]
        except (ValueError, KeyError, TypeError):
            value = None
        if not isinstance(value, str) or not value:
            raise KMSUnavailable(f"what answers at {self.address} does not answer like Vault")
        return value

    async def _post(self, action: str, token: str, body: dict) -> tuple[int, bytes]:
        """One session per request. They are rare (one per user and quarter of an hour), and nothing has to be closed."""
        headers = {"X-Vault-Token": token, "X-Vault-Request": "true"}
        if self.namespace:
            headers["X-Vault-Namespace"] = self.namespace
        url = f"{self.address}/v1/{quote(self.mount)}/{action}/{quote(self.key, safe='')}"
        problem = ""
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as session:
                async with session.post(url, json=body, headers=headers, allow_redirects=False,
                                        ssl=True if self._ssl is None else self._ssl) as answer:
                    raw = b""
                    async for chunk in answer.content.iter_any():
                        raw += chunk
                        if len(raw) > MAX_ANSWER:
                            return 502, b""
                    return answer.status, raw
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as e:
            problem = type(e).__name__
        # Raised out here, without the original: aiohttp's errors can carry the request, and the token with it.
        raise KMSUnavailable(f"Vault at {self.address} cannot be reached ({problem})")
