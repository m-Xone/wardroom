"""Who may use the core's API: whoever holds this install's token.

Listening on loopback is not enough. Containers can reach the host's loopback on Docker Desktop and similar engines,
and so can anything else on the machine; a hosted app could otherwise change settings, budgets and the network policy.

  token    random, in <home>/secrets/api_token (0600). The launcher reads it; so can a script of the user's.
  code     single use, two minutes, made for a holder of the token; the launcher puts one in the URL it opens
  ticket   derived from the token, for the two things a browser cannot attach a header to: the event stream and file
           downloads. It is good for nothing else.

The web app keeps the token in its own origin's storage and sends it as a header. A cookie would be wrong here: cookies
are shared by every port of a host, and agents' apps are published on other ports of this one.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from pathlib import Path

from .secretfile import write_private

CODE_SECONDS = 120


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class Access:
    OPEN = (("GET", "/api/health"), ("POST", "/api/login"))          # the only requests that need no sign-in

    def __init__(self, path: Path):
        self.path = path
        try:
            self.token = path.read_text(encoding="utf-8").strip()
        except OSError:
            self.token = ""
        if len(self.token) < 32:
            self.token = secrets.token_urlsafe(32)
            write_private(path, self.token)
        self.ticket = hmac.new(self.token.encode(), b"wardroom-read-ticket", hashlib.sha256).hexdigest()
        self._codes: dict[str, float] = {}

    def new_code(self) -> str:
        now = time.monotonic()
        self._codes = {c: t for c, t in self._codes.items() if t > now}
        code = secrets.token_urlsafe(24)
        self._codes[code] = now + CODE_SECONDS
        return code

    def redeem(self, code: str) -> dict | None:
        expires = self._codes.pop(code, 0.0)
        return {"token": self.token, "ticket": self.ticket} if expires > time.monotonic() else None

    def allows(self, method: str, path: str, authorization: str, ticket: str) -> bool:
        if (method, path) in self.OPEN:
            return True
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer" and same(value.strip(), self.token):
            return True
        readable = path == "/api/events" or (path.startswith("/api/threads/") and path.endswith("/files/raw"))
        return method == "GET" and readable and bool(ticket) and same(ticket, self.ticket)
