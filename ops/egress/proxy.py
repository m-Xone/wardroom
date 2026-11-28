#!/usr/bin/env python3
"""Wardroom egress proxy: the only thing a proxied sandbox can reach on the network.

Sandboxes that go through this proxy sit on an internal container network with no route to anywhere else. They
are given HTTP(S)_PROXY variables pointing here, and this process decides, request by request, what they may
reach. It speaks two things: HTTP ``CONNECT`` (tunnels, which is how HTTPS goes through a proxy) and plain HTTP
with an absolute ``http://`` URL.

For every request, in this order:

1. The caller is identified by its source address. An address the policy file does not list is refused.
2. The host and port are checked against that caller's policy (``allowlist``: listed names only, on the
   listed ports; ``public``: any name). IP-literal hosts are refused unless that exact address is listed.
3. The proxy resolves the name itself and refuses if ANY address it resolves to is private, loopback,
   link-local, carrier-grade NAT, multicast, unspecified, reserved, or a cloud metadata address.
4. It connects to an address it has just checked. The name is never resolved a second time, so an answer that
   changes between check and connect (DNS rebinding) cannot redirect the connection.

A refusal is ``403`` with a plain-text body that names the host. Every decision is appended to a JSON-lines log
that the Wardroom core tails. The policy file is re-read whenever it changes on disk; if it is missing or
unreadable, everything is refused.

Standard library only: this file is copied into the state directory and run inside the sandbox image.
"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import re
import signal
import socket
import sys
from datetime import datetime, timezone
from urllib.parse import urlsplit

HEADER_LIMIT = 16 * 1024          # bytes of request head (request line + headers) accepted from a client
LOG_MAX_BYTES = 8_000_000         # the decision log is rotated to <name>.1 at this size
MAX_ADDRESSES = 64                # more resolved addresses than this is treated as a refusal, not truncated

# Destinations that are never reachable, whatever the policy says. `is_global` below already covers most of
# these; the explicit list is here so the rule does not depend on one Python version's idea of "global".
_BLOCKED_V4 = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8",            # "this network" / unspecified
    "10.0.0.0/8",           # private
    "100.64.0.0/10",        # carrier-grade NAT (also where some clouds put their metadata service)
    "127.0.0.0/8",          # loopback
    "169.254.0.0/16",       # link-local, including the 169.254.169.254 metadata address
    "172.16.0.0/12",        # private
    "192.0.0.0/24",         # IETF protocol assignments (some clouds' metadata service lives here)
    "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24",      # documentation
    "192.88.99.0/24",       # 6to4 relay anycast
    "192.168.0.0/16",       # private
    "198.18.0.0/15",        # benchmarking
    "224.0.0.0/4",          # multicast
    "240.0.0.0/4",          # reserved, and 255.255.255.255 broadcast
    "168.63.129.16/32",     # Azure's platform/metadata endpoint, a "public" address by range
)]
_BLOCKED_V6 = [ipaddress.ip_network(n) for n in (
    "::/96",                # unspecified, loopback and the deprecated IPv4-compatible range
    "64:ff9b:1::/48",       # local-use NAT64
    "100::/64",             # discard-only
    "2001::/23",            # IETF protocol assignments, including Teredo
    "2001:db8::/32",        # documentation
    "2002::/16",            # 6to4 (wraps an IPv4 address we would otherwise have to unwrap)
    "fc00::/7",             # unique local, including the fd00:ec2::254 metadata address
    "fe80::/10",            # link-local
    "fec0::/10",            # site-local (deprecated)
    "ff00::/8",             # multicast
)]
_NAT64 = ipaddress.ip_network("64:ff9b::/96")

_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_PORT = re.compile(r"^[0-9]{1,5}$")
_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_HOSTNAME = re.compile(rf"^(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})*$")
_NUMERIC_LABEL = re.compile(r"^(?:[0-9]+|0x[0-9a-f]*)$")
# Headers that belong to the client-to-proxy hop and are not passed on (Host is rewritten from the URL).
_HOP_HEADERS = {"proxy-connection", "proxy-authorization", "connection", "keep-alive", "host"}

EXPLAIN = {
    "unknown client": "this proxy does not know the sandbox the request came from",
    "invalid host": "the host name is not valid",
    "invalid port": "the port is not valid",
    "ip address not listed": "requests to a bare IP address are refused unless the user has listed that address",
    "host not on the allowlist": "the host is not on the list of hosts this sandbox may reach",
    "port not allowed": "the port is not one this sandbox may use",
    "private address": "it is, or resolves to, a private, loopback, link-local or metadata address, "
                       "which a sandbox may never reach",
    "no policy": "no usable policy is in force for this sandbox",
}
USER_CAN_ALLOW = {"ip address not listed", "host not on the allowlist", "port not allowed"}


def address_block_reason(text: str, permit_loopback: bool = False) -> str | None:
    """Why this address may not be connected to, or None if it is an ordinary public address.

    `permit_loopback` exists for the test-suite only (its upstream servers live on 127.0.0.1). It lifts the
    loopback rule and nothing else, and nothing in `main()` can turn it on.
    """
    if "%" in text:
        return "scoped address"
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return "unparseable address"
    if ip.version == 6:
        if ip.ipv4_mapped is not None:                       # ::ffff:a.b.c.d is that IPv4 address
            ip = ip.ipv4_mapped
        elif ip in _NAT64:                                   # 64:ff9b::a.b.c.d reaches that IPv4 address
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip.is_loopback:
        return None if permit_loopback else "loopback address"
    for net in (_BLOCKED_V4 if ip.version == 4 else _BLOCKED_V6):
        if ip in net:
            return f"address in {net}"
    if (ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved
            or not ip.is_global):
        return "non-public address"
    return None


def classify_host(raw: str) -> tuple[str, str]:
    """('name', hostname) | ('ip', canonical address) | ('invalid', '')."""
    host = raw.strip().lower()
    if host.startswith("["):
        if not host.endswith("]"):
            return "invalid", ""
        try:
            return "ip", str(ipaddress.IPv6Address(host[1:-1]))
        except ValueError:
            return "invalid", ""
    if host.endswith("."):
        host = host[:-1]
    try:
        return "ip", str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if not _HOSTNAME.match(host):
        return "invalid", ""
    # "2130706433", "0x7f.1", "127.1" and friends are addresses to the C resolver. They are not canonical, so
    # they can be neither listed nor checked as written: refuse the whole family.
    if _NUMERIC_LABEL.match(host.rsplit(".", 1)[-1]):
        return "invalid", ""
    return "name", host


class Client:
    __slots__ = ("thread_id", "sandbox_id", "mode", "exact", "suffixes")

    def __init__(self, entry: dict, default: dict):
        self.thread_id = entry.get("thread_id") if isinstance(entry.get("thread_id"), str) else None
        self.sandbox_id = entry.get("sandbox_id") if isinstance(entry.get("sandbox_id"), str) else None
        mode = entry.get("mode", default.get("mode"))
        self.mode = mode if mode in ("allowlist", "public") else None
        allow = entry.get("allow", default.get("allow"))
        self.exact: set[str] = set()
        self.suffixes: list[str] = []
        for item in allow if isinstance(allow, list) else []:
            if not isinstance(item, str):
                continue
            item = item.strip().lower()
            if item.startswith("*."):
                kind, name = classify_host(item[2:])
                if kind == "name":
                    self.suffixes.append("." + name)          # subdomains only: "*.a.com" does not match "a.com"
            else:
                kind, name = classify_host(item)
                if kind != "invalid":
                    self.exact.add(name)

    def lists(self, host: str) -> bool:
        return host in self.exact or any(host.endswith(s) for s in self.suffixes)


class Policy:
    """A parsed policy file. Anything malformed in it is dropped, which can only make the policy stricter."""

    def __init__(self, data: object = None):
        data = data if isinstance(data, dict) else {}
        self.version = data.get("version")
        self.ports = frozenset(p for p in data.get("ports") or [] if type(p) is int and 1 <= p <= 65535) \
            if isinstance(data.get("ports"), list) else frozenset()
        default = data.get("default") if isinstance(data.get("default"), dict) else {}
        self.clients: dict[str, Client] = {}
        clients = data.get("clients") if isinstance(data.get("clients"), dict) else {}
        for address, entry in clients.items():
            try:
                key = str(ipaddress.ip_address(address))
            except ValueError:
                continue
            if isinstance(entry, dict):
                self.clients[key] = Client(entry, default)


class Decision:
    __slots__ = ("allow", "reason", "client", "kind", "host")

    def __init__(self, allow: bool, reason: str, client: Client | None, kind: str, host: str):
        self.allow, self.reason, self.client, self.kind, self.host = allow, reason, client, kind, host


def decide(policy: Policy, client_ip: str, raw_host: str, port: int) -> Decision:
    """The allow/deny rule for one request, before any name is resolved. Pure: no I/O."""
    client = policy.clients.get(client_ip)
    kind, host = classify_host(raw_host)

    def deny(reason: str) -> Decision:
        return Decision(False, reason, client, kind, host)

    if client is None:
        return deny("unknown client")
    if kind == "invalid":
        return deny("invalid host")
    if type(port) is not int or not 1 <= port <= 65535:
        return deny("invalid port")
    if client.mode is None:
        return deny("no policy")
    if kind == "ip":
        if host not in client.exact:
            return deny("ip address not listed")
    elif client.mode == "allowlist" and not client.lists(host):
        return deny("host not on the allowlist")
    if client.mode == "allowlist" and port not in policy.ports:
        return deny("port not allowed")
    return Decision(True, "listed" if client.mode == "allowlist" or kind == "ip" else "public", client, kind, host)


class BadRequest(Exception):
    pass


class Request:
    __slots__ = ("tunnel", "host", "port", "head")

    def __init__(self, tunnel: bool, host: str, port: int, head: bytes):
        self.tunnel, self.host, self.port, self.head = tunnel, host, port, head


def split_authority(text: str, default_port: int | None = None) -> tuple[str, int]:
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            raise BadRequest("malformed IPv6 address")
        host, rest = text[:end + 1], text[end + 1:]
        if rest and not rest.startswith(":"):
            raise BadRequest("malformed authority")
        port = rest[1:] if rest else None
    else:
        if text.count(":") > 1:
            raise BadRequest("malformed authority")
        host, sep, port = text.partition(":")
        port = port if sep else None
    if port is None:
        if default_port is None:
            raise BadRequest("a port is required")
        return host, default_port
    if not _PORT.match(port):
        raise BadRequest("malformed port")
    return host, int(port)


def parse_request(head: bytes) -> Request:
    """Parse a request head (through the blank line). Raises BadRequest for anything not strictly well-formed."""
    if not head.endswith(b"\r\n\r\n"):
        raise BadRequest("incomplete request")
    lines = head[:-4].decode("latin-1").split("\r\n")
    if any(ch in line for line in lines for ch in "\r\n\x00"):
        raise BadRequest("malformed request")
    parts = lines[0].split(" ")
    if len(parts) != 3:
        raise BadRequest("malformed request line")
    method, target, version = parts
    if not _TOKEN.match(method) or version not in ("HTTP/1.0", "HTTP/1.1"):
        raise BadRequest("malformed request line")
    if not target or any(ord(ch) <= 0x20 or ord(ch) >= 0x7f for ch in target):
        raise BadRequest("malformed request target")
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not _TOKEN.match(name):        # also rejects obsolete line folding (a leading space)
            raise BadRequest("malformed header")
        headers.append((name, value.strip()))
    if method.upper() == "CONNECT":
        host, port = split_authority(target)
        return Request(True, host, port, b"")
    try:
        url = urlsplit(target)
    except ValueError:
        raise BadRequest("malformed URL") from None
    if url.scheme.lower() != "http" or not url.netloc:
        raise BadRequest("this is a proxy: send CONNECT host:port, or a request for an absolute http:// URL")
    if "@" in url.netloc:
        raise BadRequest("credentials in the URL are not accepted")
    host, port = split_authority(url.netloc, 80)
    path = (url.path or "/") + (f"?{url.query}" if url.query else "")
    if not path.startswith("/"):
        raise BadRequest("malformed URL")
    # The origin server gets an origin-form request whose Host is taken from the URL that was checked, never
    # from a Host header the client supplied, and one request per connection.
    out = [f"{method} {path} HTTP/1.1", f"Host: {host}" + ("" if port == 80 else f":{port}")]
    out += [f"{name}: {value}" for name, value in headers if name.lower() not in _HOP_HEADERS]
    out.append("Connection: close")
    return Request(False, host, port, ("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))


async def system_resolver(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


async def system_connector(address: str, port: int):
    return await asyncio.open_connection(address, port)


def _stamp() -> str:
    t = datetime.now(timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


class EgressProxy:
    """`resolver`, `connector` and `permit_loopback` are seams for the test-suite; `main()` uses none of them."""

    def __init__(self, policy_path: str, log_path: str | None = None, *, resolver=None, connector=None,
                 permit_loopback: bool = False, connect_timeout: float = 10.0, idle_timeout: float = 300.0,
                 header_timeout: float = 20.0, header_limit: int = HEADER_LIMIT, max_connections: int = 512,
                 log_max_bytes: int = LOG_MAX_BYTES):
        self.policy_path = str(policy_path)
        self.log_path = str(log_path) if log_path else None
        self.resolver = resolver or system_resolver
        self.connector = connector or system_connector
        self.permit_loopback = permit_loopback
        self.connect_timeout, self.idle_timeout, self.header_timeout = connect_timeout, idle_timeout, header_timeout
        self.header_limit, self.max_connections, self.log_max_bytes = header_limit, max_connections, log_max_bytes
        self._policy = Policy()
        self._policy_stamp: tuple | None = None
        self._active = 0
        self._server: asyncio.AbstractServer | None = None

    # ------------------------------------------------------------------ policy and log
    def policy(self) -> Policy:
        """The policy on disk right now. Missing or unreadable means an empty policy: every request is refused."""
        try:
            st = os.stat(self.policy_path)
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            if stamp != self._policy_stamp:
                with open(self.policy_path, encoding="utf-8") as fh:
                    self._policy = Policy(json.load(fh))
                self._policy_stamp = stamp
        except (OSError, ValueError) as e:
            if self._policy_stamp is not None or self._policy.clients:
                print(f"egress proxy: policy unreadable, refusing everything: {e}", file=sys.stderr, flush=True)
            self._policy, self._policy_stamp = Policy(), None
        return self._policy

    def _log(self, client_ip: str, decision: Decision, raw_host: str, port: int, action: str, reason: str) -> None:
        if not self.log_path:
            return
        client = decision.client
        entry = {"ts": _stamp(), "client": client_ip, "thread_id": client.thread_id if client else None,
                 "sandbox_id": client.sandbox_id if client else None,
                 "host": (decision.host or raw_host)[:255], "port": port if type(port) is int else 0,
                 "action": action, "reason": reason}
        try:
            try:
                if os.path.getsize(self.log_path) > self.log_max_bytes:
                    os.replace(self.log_path, self.log_path + ".1")
            except OSError:
                pass
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=True, separators=(",", ":")) + "\n")
        except OSError as e:
            print(f"egress proxy: cannot write the decision log: {e}", file=sys.stderr, flush=True)

    # ------------------------------------------------------------------ serving
    async def start(self, host: str, port: int) -> asyncio.AbstractServer:
        self._server = await asyncio.start_server(self.handle, host, port, limit=self.header_limit)
        return self._server

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, status: int, phrase: str, body: str, denied: bool = False) -> None:
        data = (body.rstrip("\n") + "\n").encode("utf-8")
        head = (f"HTTP/1.1 {status} {phrase}\r\nContent-Type: text/plain; charset=utf-8\r\n"
                f"Content-Length: {len(data)}\r\nConnection: close\r\n"
                + ("X-Wardroom-Egress: denied\r\n" if denied else "") + "\r\n").encode("ascii")
        try:
            writer.write(head + data)
            await asyncio.wait_for(writer.drain(), 10)
        except (OSError, asyncio.TimeoutError):
            pass

    async def _deny(self, writer, client_ip: str, decision: Decision, raw_host: str, port: int, reason: str) -> None:
        self._log(client_ip, decision, raw_host, port, "deny", reason)
        shown = (decision.host or raw_host)[:255].encode("ascii", "replace").decode("ascii")
        tail = ("Only the user can allow it, in Wardroom's network settings; no agent tool can change this policy."
                if reason in USER_CAN_ALLOW else
                "This rule has no exceptions: no setting and no agent tool lifts it." if reason == "private address" else
                "No agent tool can change the egress policy; if this looks wrong, tell the user.")
        await self._reply(writer, 403, "Forbidden",
                          f"Blocked by the Wardroom egress policy: {shown} (port {port}) cannot be reached from "
                          f"this sandbox, because {EXPLAIN.get(reason, reason)}. {tail}", denied=True)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._active += 1
        try:
            await self._serve(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            pass
        except Exception as e:      # a bug or a hostile client must cost one connection, never the proxy
            print(f"egress proxy: connection failed: {e.__class__.__name__}: {e}", file=sys.stderr, flush=True)
        finally:
            self._active -= 1
            await _close(writer)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._active > self.max_connections:
            return await self._reply(writer, 503, "Service Unavailable", "The egress proxy is at its connection limit.")
        peer = writer.get_extra_info("peername")
        client_ip = str(peer[0]) if peer else ""
        try:
            parsed = ipaddress.ip_address(client_ip.split("%", 1)[0])
            client_ip = str(parsed.ipv4_mapped or parsed) if parsed.version == 6 else str(parsed)
        except ValueError:
            pass
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), self.header_timeout)
        except asyncio.LimitOverrunError:
            return await self._reply(writer, 431, "Request Header Fields Too Large",
                                     f"The request head is larger than {self.header_limit} bytes.")
        except asyncio.TimeoutError:
            return await self._reply(writer, 408, "Request Timeout", "No complete request arrived in time.")
        try:
            if len(head) > self.header_limit:
                raise BadRequest("request head too large")
            req = parse_request(head)
        except BadRequest as e:
            return await self._reply(writer, 400, "Bad Request", f"Bad request: {e}.")

        decision = decide(self.policy(), client_ip, req.host, req.port)
        if not decision.allow:
            return await self._deny(writer, client_ip, decision, req.host, req.port, decision.reason)

        # Resolve once, check every answer, and connect only to an address that was checked.
        if decision.kind == "ip":
            addresses = [decision.host]
        else:
            try:
                addresses = list(await asyncio.wait_for(self.resolver(decision.host), self.connect_timeout))
            except (OSError, asyncio.TimeoutError) as e:
                self._log(client_ip, decision, req.host, req.port, "allow", f"{decision.reason}; name did not resolve")
                return await self._reply(writer, 502, "Bad Gateway",
                                         f"The egress proxy could not resolve {decision.host}: {e or 'timed out'}.")
        if not addresses or len(addresses) > MAX_ADDRESSES or any(
                address_block_reason(str(a), self.permit_loopback) for a in addresses):
            return await self._deny(writer, client_ip, decision, req.host, req.port, "private address")

        upstream = None
        error: BaseException | None = None
        for address in addresses[:4]:
            try:
                upstream = await asyncio.wait_for(self.connector(str(address), req.port), self.connect_timeout)
                break
            except (OSError, asyncio.TimeoutError) as e:
                error = e
        if upstream is None:
            self._log(client_ip, decision, req.host, req.port, "allow", f"{decision.reason}; connection failed")
            timed_out = isinstance(error, asyncio.TimeoutError)
            return await self._reply(writer, 504 if timed_out else 502, "Gateway Timeout" if timed_out else "Bad Gateway",
                                     f"The egress proxy could not connect to {decision.host} port {req.port}: "
                                     f"{error or 'timed out'}.")
        self._log(client_ip, decision, req.host, req.port, "allow", decision.reason)
        up_reader, up_writer = upstream
        try:
            if req.tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            else:
                up_writer.write(req.head)
                await up_writer.drain()
            await self._relay(reader, writer, up_reader, up_writer)
        finally:
            await _close(up_writer)

    async def _relay(self, reader, writer, up_reader, up_writer) -> None:
        """Copy bytes both ways until the upstream closes, both sides finish, or nothing moves for idle_timeout."""
        loop = asyncio.get_running_loop()
        last = loop.time()

        async def pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            nonlocal last
            while data := await src.read(65536):
                dst.write(data)
                await dst.drain()
                last = loop.time()
            try:
                if dst.can_write_eof():
                    dst.write_eof()
            except OSError:
                pass

        up = asyncio.ensure_future(pump(reader, up_writer))
        down = asyncio.ensure_future(pump(up_reader, writer))
        pending = {up, down}
        try:
            while down in pending:
                done, pending = await asyncio.wait(pending, timeout=min(self.idle_timeout, 5.0),
                                                   return_when=asyncio.FIRST_COMPLETED)
                if any(t.exception() for t in done if not t.cancelled()):
                    break
                if not done and loop.time() - last >= self.idle_timeout:
                    break
        finally:
            for task in (up, down):
                task.cancel()
            await asyncio.gather(up, down, return_exceptions=True)


async def _close(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), 5)
    except (OSError, asyncio.TimeoutError, RuntimeError):
        pass


async def _run(args: argparse.Namespace) -> None:
    host, port = split_authority(args.listen, 3128)
    # Note what is absent: none of the test seams are passed. The production proxy has no switch for loopback.
    proxy = EgressProxy(args.policy, args.log, connect_timeout=args.connect_timeout, idle_timeout=args.idle_timeout)
    server = await proxy.start(host.strip("[]"), port)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    print(f"egress proxy: listening on {args.listen}, policy {args.policy}", file=sys.stderr, flush=True)
    async with server:
        await stop.wait()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Wardroom egress proxy")
    ap.add_argument("--listen", default="0.0.0.0:3128", help="address:port to listen on")
    ap.add_argument("--policy", required=True, help="path of policy.json")
    ap.add_argument("--log", default=None, help="path of the JSON-lines decision log")
    ap.add_argument("--connect-timeout", type=float, default=10.0)
    ap.add_argument("--idle-timeout", type=float, default=300.0)
    asyncio.run(_run(ap.parse_args(argv)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
