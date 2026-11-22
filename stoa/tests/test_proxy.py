from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from pathlib import Path
from typing import AsyncIterator

import aiohttp
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer

from helpers import SERVICE, FakeResolver, Harness, running
from stoa.docker import ContainerInfo
from stoa.proxy import DockerResolver, Target, Upstream

HOST = "svc.localhost:7800"
CONTAINER = "stoa-app-svc"
RELEASE = web.AppKey("release", asyncio.Event)
WS_CLOSED = web.AppKey("ws_closed", list)


async def echo(request: web.Request) -> web.Response:
    """Reports exactly what the upstream received."""
    body = await request.read()
    return web.json_response({
        "method": request.method, "target": request.raw_path, "headers": [[k, v] for k, v in request.headers.items()],
        "length": len(body), "sha256": hashlib.sha256(body).hexdigest(),
    })  # fmt: skip


async def stream(request: web.Request) -> web.StreamResponse:
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await response.prepare(request)
    await response.write(b"first\n")
    await request.app[RELEASE].wait()  # hold the response open until the test has seen the first chunk
    await response.write(b"second\n")
    return response


async def custom(request: web.Request) -> web.Response:
    response = web.Response(status=418, reason="Teapot Time", body=b"short and stout", content_type="text/x-tea")
    response.headers.add("Set-Cookie", "a=1; Path=/; HttpOnly")
    response.headers.add("Set-Cookie", "b=2; Domain=svc.localhost")
    response.headers["X-Upstream"] = "yes"
    response.headers["Keep-Alive"] = "timeout=5"
    return response


async def redirect(request: web.Request) -> web.Response:
    return web.Response(status=302, headers={"Location": "http://elsewhere.example/landing?x=1"})


async def gzipped(request: web.Request) -> web.Response:
    return web.Response(body=b"\x1f\x8bnot-really-gzip", headers={"Content-Encoding": "gzip", "Content-Type": "text/plain"})


async def websocket(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(protocols=["chat.v2"])
    await ws.prepare(request)
    await ws.send_str(json.dumps({"host": request.headers["Host"], "xff": request.headers.get("X-Forwarded-For"),
                                  "origin": request.headers.get("Origin"), "protocol": ws.ws_protocol}))  # fmt: skip
    async for message in ws:
        if message.type is WSMsgType.TEXT and message.data == "bye":
            await ws.close(code=4001, message=b"server says bye")
        elif message.type is WSMsgType.TEXT:
            await ws.send_str(f"echo:{message.data}")
        elif message.type is WSMsgType.BINARY:
            await ws.send_bytes(message.data[::-1])
    request.app[WS_CLOSED].append((ws.close_code, ws.closed))
    return ws


async def ws_forbidden(request: web.Request) -> web.Response:
    return web.Response(status=403, text="no")


@contextlib.asynccontextmanager
async def proxied(tmp_path: Path) -> AsyncIterator[tuple[Harness, web.Application]]:
    """Stoa with one service app whose 'container' is a local aiohttp server."""
    upstream = web.Application()
    upstream[RELEASE], upstream[WS_CLOSED] = asyncio.Event(), []
    upstream.router.add_route("*", "/echo{tail:.*}", echo)
    upstream.router.add_get("/stream", stream)
    upstream.router.add_get("/custom", custom)
    upstream.router.add_get("/redirect", redirect)
    upstream.router.add_get("/gzipped", gzipped)
    upstream.router.add_get("/ws", websocket)
    upstream.router.add_get("/ws-forbidden", ws_forbidden)
    server = TestServer(upstream)
    await server.start_server()
    try:
        resolver = FakeResolver({CONTAINER: Upstream("127.0.0.1", server.port)})
        async with running(tmp_path, resolver=resolver) as stoa:
            assert (await stoa.deploy("svc", SERVICE))[1]["status"] == "running"
            yield stoa, upstream
    finally:
        await server.close()


async def test_request_reaches_upstream_with_forwarding_headers(tmp_path: Path) -> None:
    async with proxied(tmp_path) as (stoa, _):
        headers = {"Host": HOST, "Cookie": "session=abc", "X-Custom": "kept", "Connection": "keep-alive, X-Hop",
                   "X-Hop": "dropped", "X-Forwarded-For": "6.6.6.6", "X-Forwarded-Host": "spoofed", "Forwarded": "for=6.6.6.6",
                   "Authorization": "Bearer app-level-token", "Accept-Encoding": "br"}  # fmt: skip
        async with stoa.client.session.get(stoa.url("/echo/a%20b/%2e%2e/c?q=1&q=2&x=%2F"), headers=headers) as response:
            assert response.status == 200
            seen = await response.json()
        received = {name.lower(): value for name, value in seen["headers"]}
        assert seen["target"] == "/echo/a%20b/%2e%2e/c?q=1&q=2&x=%2F"  # path and query pass through byte for byte
        assert received["host"] == HOST  # the public host, not the container address
        assert (received["x-forwarded-for"], received["x-forwarded-proto"], received["x-forwarded-host"]) == ("127.0.0.1", "http", HOST)
        assert (received["cookie"], received["x-custom"], received["authorization"]) == ("session=abc", "kept", "Bearer app-level-token")
        assert received["accept-encoding"] == "br"
        assert "x-hop" not in received and "forwarded" not in received and "keep-alive" not in received
        assert [name for name, _ in seen["headers"] if name.lower() == "x-forwarded-for"] == ["X-Forwarded-For"]


async def test_request_body_is_streamed_both_with_and_without_content_length(tmp_path: Path) -> None:
    payload = bytes(range(256)) * 4096  # 1 MiB
    digest = hashlib.sha256(payload).hexdigest()

    async def chunks() -> AsyncIterator[bytes]:
        for start in range(0, len(payload), 64 * 1024):
            yield payload[start : start + 64 * 1024]
            await asyncio.sleep(0)

    async with proxied(tmp_path) as (stoa, _):
        for body in (payload, chunks()):
            async with stoa.client.post("/echo", data=body, headers={"Host": HOST, "Content-Type": "application/x-thing"}) as response:
                seen = await response.json()
            received = {name.lower(): value for name, value in seen["headers"]}
            assert (seen["method"], seen["length"], seen["sha256"]) == ("POST", len(payload), digest)
            assert received["content-type"] == "application/x-thing"
            assert ("content-length" in received) != ("transfer-encoding" in received)


async def test_response_is_streamed_not_buffered(tmp_path: Path) -> None:
    async with proxied(tmp_path) as (stoa, upstream):
        async with stoa.client.get("/stream", headers={"Host": HOST}) as response:
            assert response.headers["Content-Type"] == "text/event-stream"
            first = await asyncio.wait_for(response.content.readline(), timeout=5)
            assert first == b"first\n"  # arrived while the upstream response is still open
            upstream[RELEASE].set()
            assert await response.content.read() == b"second\n"


async def test_status_headers_cookies_and_redirects_pass_through_untouched(tmp_path: Path) -> None:
    async with proxied(tmp_path) as (stoa, _):
        async with stoa.client.get("/custom", headers={"Host": HOST}) as response:
            assert (response.status, response.reason) == (418, "Teapot Time")
            assert await response.read() == b"short and stout"
            assert response.headers.getall("Set-Cookie") == ["a=1; Path=/; HttpOnly", "b=2; Domain=svc.localhost"]
            assert response.headers["X-Upstream"] == "yes" and response.headers["Content-Type"] == "text/x-tea"
            assert "Keep-Alive" not in response.headers  # hop-by-hop
        async with stoa.client.get("/redirect", headers={"Host": HOST}, allow_redirects=False) as response:
            assert response.status == 302 and response.headers["Location"] == "http://elsewhere.example/landing?x=1"
        async with stoa.client.session.get(stoa.url("/gzipped"), headers={"Host": HOST}, auto_decompress=False) as response:
            assert response.headers["Content-Encoding"] == "gzip" and await response.read() == b"\x1f\x8bnot-really-gzip"
        async with stoa.client.head("/custom", headers={"Host": HOST}) as response:
            assert response.status == 418 and await response.read() == b""


async def test_websocket_is_proxied_in_both_directions_with_close_propagation(tmp_path: Path) -> None:
    async with proxied(tmp_path) as (stoa, upstream):
        headers = {"Host": HOST, "Origin": "http://svc.localhost:7800"}
        async with stoa.client.ws_connect("/ws", headers=headers, protocols=["chat.v1", "chat.v2"]) as ws:
            assert ws.protocol == "chat.v2"  # negotiated end to end
            hello = json.loads(await ws.receive_str())
            assert hello == {"host": HOST, "xff": "127.0.0.1", "origin": "http://svc.localhost:7800", "protocol": "chat.v2"}
            await ws.send_str("ping-pong")
            assert await ws.receive_str() == "echo:ping-pong"
            await ws.send_bytes(b"\x00\x01\x02" * 50_000)
            assert await ws.receive_bytes() == (b"\x00\x01\x02" * 50_000)[::-1]
            await ws.send_str("bye")  # the upstream closes with its own code and reason
            closing = await ws.receive()
            assert (closing.type, closing.data, closing.extra) == (WSMsgType.CLOSE, 4001, "server says bye")
        async with stoa.client.ws_connect("/ws", headers={"Host": HOST}) as ws:
            await ws.receive_str()
            await ws.close(code=4002, message=b"client done")  # and a client close reaches the upstream
        for _ in range(100):
            if len(upstream[WS_CLOSED]) == 2:
                break
            await asyncio.sleep(0.02)
        assert upstream[WS_CLOSED] == [(4001, True), (4002, True)]


async def test_refused_websocket_upgrade_reports_the_upstream_status(tmp_path: Path) -> None:
    async with proxied(tmp_path) as (stoa, _):
        try:
            await stoa.client.ws_connect("/ws-forbidden", headers={"Host": HOST})
        except aiohttp.WSServerHandshakeError as exc:
            assert exc.status == 403
        else:
            raise AssertionError("upgrade should have been refused")


async def test_upstream_down_gives_friendly_502_and_starting_page(tmp_path: Path) -> None:
    resolver = FakeResolver({CONTAINER: Upstream("127.0.0.1", 9)})  # nothing listens on the discard port
    async with running(tmp_path, resolver=resolver) as stoa:
        await stoa.deploy("svc", SERVICE)
        status, headers, body = await stoa.get(HOST, "/anything")
        assert status == 502 and headers["Content-Type"].startswith("text/html") and headers["Cache-Control"] == "no-store"
        assert b"svc is not responding" in body and b'http-equiv="refresh"' in body
        assert CONTAINER in resolver.invalidated  # a failed connection drops the cached address
        async with stoa.client.post("/submit", data=b"payload", headers={"Host": HOST}) as response:
            assert response.status == 502
        try:
            await stoa.client.ws_connect("/ws", headers={"Host": HOST})
        except aiohttp.WSServerHandshakeError as exc:
            assert exc.status == 502
        else:
            raise AssertionError("upgrade should have failed")
        await stoa.api("POST", "/api/apps/svc/restart")  # status: starting
        status, headers, body = await stoa.get(HOST, "/")
        assert status == 503 and headers["Retry-After"] == "2" and b"svc is starting" in body and b'content="2"' in body
        resolver.upstreams.clear()  # the container has no address at all
        assert (await stoa.get(HOST, "/"))[0] == 503


async def test_stale_address_is_re_resolved_once(tmp_path: Path) -> None:
    async with proxied(tmp_path) as (stoa, _):
        good = stoa.resolver.upstreams[CONTAINER]

        class Restarted(FakeResolver):
            async def resolve(self, target: Target) -> Upstream | None:
                return good if self.invalidated else Upstream("127.0.0.1", 9)  # stale until invalidated

        flaky = Restarted()
        stoa.resolver.resolve = flaky.resolve  # type: ignore[method-assign]
        stoa.resolver.invalidate = flaky.invalidate  # type: ignore[method-assign]
        async with stoa.client.post("/echo", data=b"hello", headers={"Host": HOST}) as response:
            assert response.status == 200 and (await response.json())["length"] == 5


async def test_proxy_only_ever_contacts_the_resolved_upstream(tmp_path: Path) -> None:
    """The client controls the path and the Host header, never where the proxy connects to."""
    async with proxied(tmp_path) as (stoa, _):
        for target in ("/echo/@evil.example/", "/echo//evil.example/x", "/echo/http://evil.example/", "/echo?u=http://evil.example"):
            status, _, body = await stoa.get(HOST, target)
            assert status == 200 and json.loads(body)["target"] == target
        reader, writer = await asyncio.open_connection("127.0.0.1", stoa.client.port)
        writer.write(b"GET http://evil.example/echo HTTP/1.1\r\nHost: svc.localhost:7800\r\nConnection: close\r\n\r\n")
        response = await reader.read()
        writer.close()
        assert response.startswith(b"HTTP/1.1 400") and b"evil" not in response


async def test_docker_resolver_caches_and_invalidates() -> None:
    class Inspecting:
        def __init__(self) -> None:
            self.calls = 0
            self.info: ContainerInfo | None = ContainerInfo(
                name="c", status="running", running=True, restarting=False, restart_count=0, exit_code=0,
                started_at="t", ips={"stoa-apps": "10.87.16.5", "bridge": "172.17.0.9"})  # fmt: skip

        async def inspect(self, *names: str) -> dict[str, ContainerInfo]:
            self.calls += 1
            return {"c": self.info} if self.info else {}

    docker = Inspecting()
    resolver = DockerResolver(docker)  # type: ignore[arg-type]
    assert await resolver.resolve(Target("c", 3000, "stoa-apps")) == Upstream("10.87.16.5", 3000)
    assert await resolver.resolve(Target("c", 3000, "stoa-apps")) == Upstream("10.87.16.5", 3000)
    assert docker.calls == 1  # cached
    assert await resolver.resolve(Target("c", 8080)) == Upstream("172.17.0.9", 8080)  # any network: first by name
    assert await resolver.resolve(Target("c", 3000, "wardroom-sbx")) is None  # not attached to that network
    resolver.invalidate("c")
    docker.info = None
    assert await resolver.resolve(Target("c", 3000, "stoa-apps")) is None and docker.calls == 4
