"""The log outside Wardroom that every step of an unlock goes to before it takes effect.

    WARDROOM_UNLOCK_LOG              https://logs.example.org/wardroom   the organization's security log, or a relay in front of it
                                     file:/path/unlock.log               for trying it out only, with WARDROOM_UNLOCK_LOG_TRIAL=1: whoever runs Wardroom can change it
    WARDROOM_UNLOCK_LOG_TOKEN_FILE   a file with a bearer token for it, if it wants one; read for every entry
    WARDROOM_UNLOCK_LOG_CA_FILE      if its certificate is not from a public authority

The interface is one request per entry:

    POST <address>     {"seq": 12, "prev": "<hex>", "hash": "<hex>", "entry": {...}}
    answer 2xx         {"recorded": "<the same hash>", "receipt": "<anything the log wants to give back>"}

An entry counts as recorded only when the answer names its hash: a proxy that answers 200 to everything does not do.
`hash` is SHA-256 over `prev`, a line break and the entry in its one spelling (webauthn.canonical), so each entry
vouches for every one before it, and the log can see a gap or a change. Entries go in order: one that was not recorded is
sent again before anything later, and until it is recorded nothing new opens.

syslog is not offered: it never says whether a message was kept, so nothing could wait for it. A relay that takes
these requests and hands them on to syslog, answering once it has, works.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import ssl
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import aiohttp

log = logging.getLogger("wardroom")
START = "0" * 64
MAX_ANSWER = 65_536


class NotRecorded(RuntimeError):
    """The log did not confirm an entry. Nothing that waits for it happens."""


def chain_hash(prev: str, body: str) -> str:
    return hashlib.sha256(f"{prev}\n{body}".encode("utf-8")).hexdigest()


class Sink(Protocol):
    trial: bool

    async def record(self, seq: int, prev: str, hash_: str, body: str) -> str:
        """A receipt, or NotRecorded."""


class HttpsLog:
    trial = False

    def __init__(self, address: str, token_file: Path | None = None, ca_file: Path | None = None, timeout: float = 10.0):
        parts = urlsplit(address)
        loopback = False
        try:
            loopback = parts.hostname == "localhost" or ipaddress.ip_address(parts.hostname or "").is_loopback
        except ValueError:
            pass
        if parts.scheme not in ("https", "http") or not parts.hostname or parts.username or (parts.scheme == "http" and not loopback):
            raise ValueError("WARDROOM_UNLOCK_LOG has to be an https address (http only on this machine), or file: to try it out")
        self.address, self.token_file, self.timeout = address, token_file, timeout
        self._ssl = ssl.create_default_context(cafile=str(ca_file) if ca_file else None) if parts.scheme == "https" else None

    def __repr__(self) -> str:
        return f"HttpsLog({self.address!r})"

    async def record(self, seq: int, prev: str, hash_: str, body: str) -> str:
        headers = {"content-type": "application/json"}
        if self.token_file:
            try:
                headers["authorization"] = "Bearer " + self.token_file.read_text(encoding="utf-8").strip()
            except OSError as e:
                raise NotRecorded(f"the token for the unlock log cannot be read: {e.strerror}") from None
        sent = f'{{"seq":{seq},"prev":"{prev}","hash":"{hash_}","entry":{body}}}'
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                async with s.post(self.address, data=sent.encode("utf-8"), headers=headers, ssl=self._ssl if self._ssl else False,
                                  allow_redirects=False) as r:
                    raw = await r.content.read(MAX_ANSWER)
                    status = r.status
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise NotRecorded(f"the unlock log does not answer ({type(e).__name__})") from None
        if not 200 <= status < 300:
            raise NotRecorded(f"the unlock log answered {status}")
        try:
            answer = json.loads(raw)
        except ValueError:
            answer = None
        if not isinstance(answer, dict) or answer.get("recorded") != hash_:
            raise NotRecorded("the unlock log answered without naming the entry, so it is not known to have it")
        return str(answer.get("receipt") or hash_)[:500]


class FileLog:
    """For trying it out. Anybody who runs this machine can change the file, which is the point of the real one."""
    trial = True

    def __init__(self, path: Path):
        self.path = path

    def __repr__(self) -> str:
        return f"FileLog({str(self.path)!r}, for trying out only)"

    async def record(self, seq: int, prev: str, hash_: str, body: str) -> str:
        line = f'{{"seq":{seq},"prev":"{prev}","hash":"{hash_}","entry":{body}}}\n'
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)      # the bytes that were hashed, on Windows too
            try:
                os.write(fd, line.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as e:
            raise NotRecorded(f"the trial log {self.path} cannot be written: {e.strerror}") from None
        return f"file:{seq}"


def from_setting(value: str, token_file: str = "", ca_file: str = "", trial: bool = False) -> Sink:
    """`trial` is WARDROOM_UNLOCK_LOG_TRIAL=1: without it a file is refused, so that a trial setting does not end up in use by mistake."""
    value = value.strip()
    if not value:
        raise ValueError("WARDROOM_UNLOCK_LOG is not set. Nothing can be opened without a log outside Wardroom (docs/SHARED.md).")
    if value.startswith("file:"):
        if not trial:
            raise ValueError("A file as the unlock log is for trying it out only: whoever runs the machine can change it. Set WARDROOM_UNLOCK_LOG_TRIAL=1 to say that this is a trial.")
        return FileLog(Path(value[len("file:"):]).expanduser())
    if value.startswith(("syslog:", "tcp:", "udp:")):
        raise ValueError("syslog never says whether it kept a message, so nothing could wait for it. Put a relay in front of it that "
                         "answers over HTTPS as docs/SHARED.md says, and name that.")
    return HttpsLog(value, Path(token_file).expanduser() if token_file else None, Path(ca_file).expanduser() if ca_file else None)
