"""Streaming reverse proxy (HTTP and WebSocket) to app and sandbox containers.

The only upstreams ever contacted are addresses a `Resolver` returns for a registered target; the
client-supplied URL contributes a path and query string, never a host.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import time
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote

import aiohttp
from aiohttp import WSMsgType, web
from multidict import CIMultiDict
from yarl import URL

from .docker import Docker, DockerError
from .gate import SCHEME, Visit, without_own_cookies

log = logging.getLogger("stoa.proxy")

HOP_BY_HOP = frozenset(
    {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection",
     "te", "trailer", "transfer-encoding", "upgrade"}
)  # fmt: skip
_REPLACED = frozenset({"host", "expect", "forwarded", "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host"})
_WS_HANDSHAKE = frozenset(
    {"sec-websocket-key", "sec-websocket-version", "sec-websocket-extensions", "sec-websocket-protocol",
     "sec-websocket-accept"}
)  # fmt: skip
_UNSENDABLE_CLOSE_CODES = frozenset({1005, 1006, 1015})
#: Headers an app may take for the word of a proxy on who is there. From a visitor they are only a claim.
_IDENTITY = ("x-wardroom-", "x-forwarded-", "x-auth-request-", "x-remote-", "remote-", "x-user", "x-email", "x-real-ip", "x-original-")
_CHUNK = 64 * 1024
WS_MESSAGE = 1024 * 1024  #: Guarded: the longest WebSocket message, which is kept in memory until it is complete
_WS_CLOSE_GRACE = 12.0


@dataclass(frozen=True)
class Target:
    """A registered upstream: a port of a docker container, optionally pinned to one network."""

    container: str
    port: int
    network: str | None = None


@dataclass(frozen=True)
class Upstream:
    host: str
    port: int


class Resolver(Protocol):
    """Maps a target to the address to connect to. Tests inject a fake pointing at a local server."""

    async def resolve(self, target: Target) -> Upstream | None: ...

    def invalidate(self, container: str) -> None: ...


class UpstreamError(Exception):
    """The upstream could not be reached or failed before a response started."""

    def __init__(self, message: str, *, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


class DockerResolver:
    """Resolves where a container port can be reached, caching hits briefly and misses very briefly.

    Normally that is the container's own IP (``docker inspect``). With `publish` it is the loopback host port
    the engine published the container port on (``docker port``), for hosts that cannot reach container IPs.
    """

    def __init__(self, docker: Docker, *, ttl: float = 15.0, miss_ttl: float = 2.0, publish: bool = False,
                 sandbox_ttl: float | None = None) -> None:  # fmt: skip
        self._docker = docker
        self._ttl = ttl
        self._miss_ttl = miss_ttl
        self._publish = publish
        self._cache: dict[tuple[str, str | None], tuple[float, str | None]] = {}
        self._ports: dict[tuple[str, int], tuple[float, int | None]] = {}
        self._looking: dict[tuple[str, str | None], asyncio.Task[str | None]] = {}
        self._sandbox_ttl = ttl if sandbox_ttl is None else sandbox_ttl

    async def resolve(self, target: Target) -> Upstream | None:
        if self._publish:
            return await self._resolve_published(target)
        key = (target.container, target.network)
        cached = self._cache.get(key)
        if cached is not None and cached[0] > time.monotonic():
            ip = cached[1]
        else:
            looking = self._looking.get(key)
            if looking is None:  # once, however many wait for it
                looking = self._looking[key] = asyncio.create_task(self._lookup(target))
                looking.add_done_callback(lambda _: self._looking.pop(key, None))
            ip = await asyncio.shield(looking)
            # The address of an app stays its own. That of a sandbox can be another's as soon as it has stopped.
            ttl = self._ttl if target.network else self._sandbox_ttl
            self._cache[key] = (time.monotonic() + (ttl if ip else self._miss_ttl), ip)
        return Upstream(ip, target.port) if ip else None

    def invalidate(self, container: str) -> None:
        for key in [key for key in self._cache if key[0] == container]:
            del self._cache[key]
        for published in [key for key in self._ports if key[0] == container]:
            del self._ports[published]

    async def _resolve_published(self, target: Target) -> Upstream | None:
        key = (target.container, target.port)
        cached = self._ports.get(key)
        if cached is not None and cached[0] > time.monotonic():
            host_port = cached[1]
        else:
            try:
                host_port = await self._docker.published_port(target.container, target.port)
            except DockerError as exc:
                log.warning("resolve failed", extra={"container": target.container, "error": str(exc)})
                host_port = None
            self._ports[key] = (time.monotonic() + (self._ttl if host_port else self._miss_ttl), host_port)
        return Upstream("127.0.0.1", host_port) if host_port else None

    async def _lookup(self, target: Target) -> str | None:
        try:
            info = (await self._docker.inspect(target.container)).get(target.container)
        except DockerError as exc:
            log.warning("resolve failed", extra={"container": target.container, "error": str(exc)})
            return None
        if info is None or not info.running:
            return None
        if target.network is not None:
            candidates = [info.ips.get(target.network)]
        else:
            candidates = [info.ips[name] for name in sorted(info.ips)]
        for candidate in candidates:
            try:
                return str(ipaddress.ip_address(candidate or ""))
            except ValueError:
                continue
        return None


class Proxy:
    def __init__(self, resolver: Resolver, *, keep: bool = True) -> None:
        """`keep`: connections to apps stay open for the next request. Where open files are counted (gate.py) they do not."""
        self._resolver = resolver
        self._keep = keep
        self._client: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        """Open the upstream client: no cookies kept, no body decoding, no environment proxies."""
        self._client = aiohttp.ClientSession(
            auto_decompress=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            connector=aiohttp.TCPConnector(limit=0, force_close=not self._keep),
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=5.0, sock_read=300.0),
            skip_auto_headers=("User-Agent", "Accept", "Accept-Encoding", "Content-Type"),
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None

    @property
    def _session(self) -> aiohttp.ClientSession:
        if self._client is None:
            raise RuntimeError("proxy used before start()")
        return self._client

    async def handle(self, request: web.Request, target: Target, public_host: str, visit: Visit | None = None) -> web.StreamResponse:
        """Proxy `request` to `target`. Raises `UpstreamError` if nothing has been sent to the client yet. `visit` says
        whose request it is, where apps are only for some (gate.py)."""
        upstream = await self._resolver.resolve(target)
        if upstream is None:
            raise UpstreamError("the container is not running or has no address", status=503)
        try:
            return await self._forward(request, upstream, public_host, visit)
        except aiohttp.ClientConnectorError:
            # Nothing was sent. The address may be stale (container restarted): look it up again, once.
            self._resolver.invalidate(target.container)
            fresh = await self._resolver.resolve(target)
            if fresh is None or fresh == upstream:
                raise UpstreamError("connection to the app failed") from None
        try:
            return await self._forward(request, fresh, public_host, visit)
        except aiohttp.ClientConnectorError:
            self._resolver.invalidate(target.container)
            raise UpstreamError("connection to the app failed") from None

    async def _forward(self, request: web.Request, upstream: Upstream, public_host: str, visit: Visit | None) -> web.StreamResponse:
        url = URL.build(
            scheme="http",
            host=upstream.host,
            port=upstream.port,
            path=request.rel_url.raw_path,
            query_string=request.rel_url.raw_query_string,
            encoded=True,
        )
        headers = _request_headers(request, public_host, visit)
        if _is_websocket(request):
            return await self._websocket(request, url, headers, 0 if visit is None else WS_MESSAGE)
        return await self._http(request, url, headers)

    async def _http(self, request: web.Request, url: URL, headers: CIMultiDict[str]) -> web.StreamResponse:
        body = request.content.iter_chunked(_CHUNK) if request.body_exists else None
        try:
            upstream = await self._session.request(request.method, url, headers=headers, data=body, allow_redirects=False)
        except aiohttp.ClientConnectorError:
            raise
        except asyncio.TimeoutError:
            raise UpstreamError("the app did not respond in time", status=504) from None
        except aiohttp.ClientError as exc:
            raise UpstreamError(f"the app closed the connection ({type(exc).__name__})") from None
        try:
            response = web.StreamResponse(status=upstream.status, reason=upstream.reason)
            dropped = HOP_BY_HOP | _connection_tokens(upstream.headers.getall("Connection", []))
            for name, value in upstream.headers.items():
                if name.lower() not in dropped:
                    response.headers.add(name, value)
            await response.prepare(request)
            try:
                async for chunk in upstream.content.iter_any():
                    await response.write(chunk)
                await response.write_eof()
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                # Headers are gone already; cut the connection so the client sees a truncated response.
                log.warning("upstream failed mid-response", extra={"path": request.path, "error": repr(exc)})
                if request.transport is not None:
                    request.transport.close()
            return response
        finally:
            if upstream.content.at_eof():
                upstream.release()  # body fully read: the connection can be reused
            else:
                upstream.close()

    async def _websocket(self, request: web.Request, url: URL, headers: CIMultiDict[str], longest: int) -> web.StreamResponse:
        offered = [p.strip() for v in request.headers.getall("Sec-WebSocket-Protocol", []) for p in v.split(",")]
        for name in _WS_HANDSHAKE:
            headers.popall(name, None)
        try:
            upstream = await self._session.ws_connect(
                url, headers=headers, protocols=[p for p in offered if p], autoclose=False, autoping=False, max_msg_size=longest
            )
        except aiohttp.ClientConnectorError:
            raise
        except aiohttp.WSServerHandshakeError as exc:
            return web.Response(status=exc.status if exc.status >= 400 else 502, text="websocket upgrade refused\n")
        except asyncio.TimeoutError:
            raise UpstreamError("the app did not respond in time", status=504) from None
        except aiohttp.ClientError as exc:
            raise UpstreamError(f"the app closed the connection ({type(exc).__name__})") from None
        try:
            client = web.WebSocketResponse(
                protocols=[upstream.protocol] if upstream.protocol else [],
                autoclose=False,
                autoping=False,
                max_msg_size=longest,
                compress=longest == 0,  # what is short on the way can be long in memory
            )
            await client.prepare(request)
            pumps = {asyncio.create_task(_pump(client, upstream)), asyncio.create_task(_pump(upstream, client))}
            try:
                _, pending = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
                if pending:
                    await asyncio.wait(pending, timeout=_WS_CLOSE_GRACE)
            finally:
                for pump in pumps:
                    pump.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)
                await client.close()
            return client
        finally:
            await upstream.close()


async def _pump(source: web.WebSocketResponse | aiohttp.ClientWebSocketResponse,
                sink: web.WebSocketResponse | aiohttp.ClientWebSocketResponse) -> None:  # fmt: skip
    """Copy frames from `source` to `sink` until either side closes, propagating the close frame."""
    while True:
        message = await source.receive()
        kind = message.type
        try:
            if kind is WSMsgType.TEXT:
                await sink.send_str(message.data)
            elif kind is WSMsgType.BINARY:
                await sink.send_bytes(message.data)
            elif kind is WSMsgType.PING:
                await sink.ping(message.data)
            elif kind is WSMsgType.PONG:
                await sink.pong(message.data)
            elif kind is WSMsgType.CLOSE:
                code = message.data if isinstance(message.data, int) else 1000
                if not 1000 <= code <= 4999 or code in _UNSENDABLE_CLOSE_CODES:
                    code = 1000
                reason = str(message.extra or "").encode("utf-8")[:123]
                await sink.close(code=code, message=reason)
                await source.close(code=code, message=reason)
                return
            elif kind is WSMsgType.CLOSING:  # we are closing `source` ourselves, from the other pump
                return
            else:  # CLOSED or ERROR: the peer vanished without a close frame
                await sink.close(code=1011 if kind is WSMsgType.ERROR else 1001)
                return
        except (ConnectionError, aiohttp.ClientError):
            return


def _sendable(value: str) -> bool:
    """Bytes that are not text cannot be sent on, nor control characters, and would end the request with an error of ours."""
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return not re.search(r"[\x00-\x08\x0a-\x1f\x7f]", value)


def _is_websocket(request: web.Request) -> bool:
    return (
        request.method == "GET"
        and request.headers.get("Upgrade", "").lower() == "websocket"
        and "upgrade" in _connection_tokens(request.headers.getall("Connection", []))
    )


def _connection_tokens(values: list[str]) -> frozenset[str]:
    return frozenset(token.strip().lower() for value in values for token in value.split(",") if token.strip())


def _request_headers(request: web.Request, public_host: str, visit: Visit | None = None) -> CIMultiDict[str]:
    """End-to-end request headers plus the forwarding headers; ``Host`` stays the public host."""
    dropped = HOP_BY_HOP | _REPLACED | _connection_tokens(request.headers.getall("Connection", []))
    headers: CIMultiDict[str] = CIMultiDict()
    for name, value in request.headers.items():
        if name.lower() not in dropped:
            headers.add(name, value)
    if visit is not None:
        for name in set(headers):  # many servers read "_" as "-", so a name with one could pass for a header that is set here
            if "_" in name or name.lower().startswith(_IDENTITY) or any(not _sendable(value) for value in headers.getall(name)):
                headers.popall(name, None)
        without_own_cookies(headers)
        if visit.name is not None or visit.email is not None:  # the app's owner has it told who is there
            headers["X-Wardroom-Name"] = quote(visit.name or "", safe=" ")
            headers["X-Wardroom-Email"] = quote(visit.email or "", safe="@+")
            headers["X-Wardroom-Email-Verified"] = "yes" if visit.verified else "no"
    headers["Host"] = public_host
    headers["X-Forwarded-For"] = request.remote or "unknown"
    headers["X-Forwarded-Proto"] = request.scheme if visit is None else request[SCHEME]
    headers["X-Forwarded-Host"] = public_host
    return headers
