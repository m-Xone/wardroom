"""The egress proxy (ops/egress/proxy.py), run for real against an upstream server on 127.0.0.1.

The proxy refuses loopback destinations, so these tests construct it with `permit_loopback=True`, a seam that
exists only for them (and which the command line cannot reach: see the last test). Every rule the proxy
enforces has a test here that fails if the rule is removed: the allow/deny decision, the private-address
refusal, and the no-second-resolution (rebinding) guard.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import sys
from pathlib import Path

import pytest

PROXY_PATH = Path(__file__).resolve().parents[2] / "ops" / "egress" / "proxy.py"
_spec = importlib.util.spec_from_file_location("wardroom_egress_proxy", PROXY_PATH)
proxy_mod = importlib.util.module_from_spec(_spec)
sys.modules["wardroom_egress_proxy"] = proxy_mod
_spec.loader.exec_module(proxy_mod)

PUBLIC = "93.184.216.34"
BODY = b"hello from upstream"


class Harness:
    """An upstream HTTP server, a policy file, a resolver that answers from a table, and the proxy under test."""

    def __init__(self, tmp: Path, **proxy_args):
        self.tmp = tmp
        self.policy_path = tmp / "policy.json"
        self.log_path = tmp / "egress.jsonl"
        self.names: dict[str, list[str]] = {"upstream.test": ["127.0.0.1"]}
        self.resolved: list[str] = []
        self.connected: list[tuple[str, int]] = []
        self.requests: list[bytes] = []
        self.proxy_args = {"permit_loopback": True, **proxy_args}
        self.redirect_connections = False

    async def __aenter__(self) -> "Harness":
        self.upstream = await asyncio.start_server(self._upstream, "127.0.0.1", 0)
        self.uport = self.upstream.sockets[0].getsockname()[1]
        self.write_policy()
        self.proxy = proxy_mod.EgressProxy(self.policy_path, self.log_path, resolver=self._resolve,
                                           connector=self._connect, **self.proxy_args)
        self.server = await self.proxy.start("127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        for server in (self.server, self.upstream):
            server.close()
            await server.wait_closed()

    async def _upstream(self, reader, writer) -> None:
        try:
            self.requests.append(await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(BODY) + BODY)
            await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    async def _resolve(self, host: str) -> list[str]:
        self.resolved.append(host)
        if host not in self.names:
            raise socket.gaierror(f"no such host: {host}")
        return self.names[host]

    async def _connect(self, address: str, port: int):
        self.connected.append((address, port))
        if self.redirect_connections:        # lets a test see which "public" address the proxy chose to dial
            return await asyncio.open_connection("127.0.0.1", self.uport)
        return await asyncio.open_connection(address, port)

    def write_policy(self, allow=("upstream.test",), mode="allowlist", client="127.0.0.1", ports=None, raw=None) -> None:
        data = raw if raw is not None else json.dumps({
            "version": 1, "ports": ports if ports is not None else [self.uport],
            "default": {"mode": mode, "allow": list(allow)},
            "clients": {client: {"thread_id": "th_test", "sandbox_id": "sb_test", "mode": mode, "allow": list(allow)}}})
        tmp = self.policy_path.with_suffix(".tmp")
        tmp.write_text(data, encoding="utf-8")
        os.replace(tmp, self.policy_path)

    async def send(self, payload: bytes, then: bytes | None = None) -> bytes:
        """Send a request to the proxy and return everything it answers. For CONNECT, `then` goes down the tunnel."""
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write(payload)
            await writer.drain()
            data = b""
            if then is not None:
                data = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
                if b" 200 " in data.split(b"\r\n", 1)[0]:
                    writer.write(then)
                    await writer.drain()
            return data + await asyncio.wait_for(reader.read(-1), 5)
        finally:
            writer.close()

    async def get(self, host: str, port: int | None = None, path: str = "/") -> bytes:
        return await self.send(f"GET http://{host}:{port or self.uport}{path} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())

    async def connect(self, host: str, port: int | None = None) -> bytes:
        return await self.send(f"CONNECT {host}:{port or self.uport} HTTP/1.1\r\n\r\n".encode(),
                               then=b"GET /tunnelled HTTP/1.1\r\nHost: inner\r\n\r\n")

    def log(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]


def run(tmp_path: Path, scenario, **proxy_args) -> None:
    async def main():
        async with Harness(tmp_path, **proxy_args) as h:
            await scenario(h)
    asyncio.run(main())


def status(response: bytes) -> int:
    return int(response.split(b" ", 2)[1]) if response.startswith(b"HTTP/1.1 ") else 0


# ---------------------------------------------------------------------------------------------- allow

def test_allowed_plain_http_is_forwarded_with_a_rewritten_head(tmp_path):
    async def scenario(h: Harness):
        response = await h.send(f"GET http://upstream.test:{h.uport}/hello?x=1 HTTP/1.1\r\nHost: somewhere-else.example\r\n"
                                "Proxy-Connection: keep-alive\r\nProxy-Authorization: Basic c2VjcmV0\r\n"
                                "X-Kept: yes\r\n\r\n".encode())
        assert status(response) == 200 and response.endswith(BODY)
        seen = h.requests[0].decode().split("\r\n")
        assert seen[0] == "GET /hello?x=1 HTTP/1.1"
        # Host comes from the URL that was checked, not from the header the client sent.
        assert f"Host: upstream.test:{h.uport}" in seen and not any("somewhere-else" in line for line in seen)
        assert "X-Kept: yes" in seen and "Connection: close" in seen
        assert not any(line.lower().startswith("proxy-") for line in seen)
        assert h.connected == [("127.0.0.1", h.uport)]
    run(tmp_path, scenario)


def test_allowed_connect_opens_a_tunnel(tmp_path):
    async def scenario(h: Harness):
        response = await h.connect("upstream.test")
        assert response.startswith(b"HTTP/1.1 200 Connection established\r\n\r\n")
        assert response.endswith(BODY)
        assert h.requests == [b"GET /tunnelled HTTP/1.1\r\nHost: inner\r\n\r\n"]        # bytes pass through untouched
    run(tmp_path, scenario)


def test_host_matching_is_case_insensitive_and_ignores_a_trailing_dot(tmp_path):
    async def scenario(h: Harness):
        assert status(await h.get("UpStream.Test")) == 200
        assert status(await h.get("upstream.test.")) == 200
        assert h.resolved == ["upstream.test", "upstream.test"]
    run(tmp_path, scenario)


# ---------------------------------------------------------------------------------------------- deny

def test_host_not_on_the_allowlist_is_refused_before_anything_is_resolved(tmp_path):
    async def scenario(h: Harness):
        h.names["evil.example"] = ["127.0.0.1"]        # it would resolve and connect if the proxy let it
        for response in (await h.connect("evil.example"), await h.get("evil.example")):
            assert status(response) == 403
            text = response.decode()
            assert "evil.example" in text and "egress policy" in text and "Only the user can allow it" in text
            assert "X-Wardroom-Egress: denied" in text
        assert h.resolved == [] and h.connected == [] and h.requests == []
    run(tmp_path, scenario)


def test_wildcards_match_subdomains_only(tmp_path):
    async def scenario(h: Harness):
        h.write_policy(allow=["*.wild.test"])
        for name in ("a.wild.test", "deep.a.wild.test", "wild.test", "evilwild.test", "wild.test.evil.example",
                     "a.wild.test.evil.example"):
            h.names[name] = ["127.0.0.1"]
        assert status(await h.get("a.wild.test")) == 200
        assert status(await h.get("deep.a.wild.test")) == 200
        for name in ("wild.test", "evilwild.test", "wild.test.evil.example", "a.wild.test.evil.example"):
            assert status(await h.get(name)) == 403, name
        assert len(h.requests) == 2
    run(tmp_path, scenario)


def test_port_rule(tmp_path):
    async def scenario(h: Harness):
        h.write_policy(ports=[443])                    # the upstream's port is not on the list
        response = await h.connect("upstream.test")
        assert status(response) == 403 and "port" in response.decode() and h.connected == []
        h.write_policy(ports=[443, h.uport])
        assert status(await h.connect("upstream.test")) == 200
        # Out-of-range ports never reach the resolver either.
        assert status(await h.send(b"CONNECT upstream.test:0 HTTP/1.1\r\n\r\n")) == 403
        assert status(await h.send(b"CONNECT upstream.test:70000 HTTP/1.1\r\n\r\n")) == 403
        assert len(h.connected) == 1
    run(tmp_path, scenario)


def test_public_mode_allows_any_name_and_any_port_but_not_private_addresses(tmp_path):
    async def scenario(h: Harness):
        h.write_policy(allow=[], mode="public", ports=[443])
        h.names["anything.example"] = ["127.0.0.1"]
        assert status(await h.get("anything.example")) == 200
        h.proxy.permit_loopback = False
        response = await h.get("anything.example")
        assert status(response) == 403 and "private" in response.decode()
        assert len(h.requests) == 1
    run(tmp_path, scenario)


def test_unknown_client_is_refused(tmp_path):
    async def scenario(h: Harness):
        h.write_policy(client="10.87.32.99")           # the policy knows a sandbox, but not the one calling
        response = await h.connect("upstream.test")
        assert status(response) == 403 and "does not know the sandbox" in response.decode()
        assert h.connected == [] and h.resolved == []
        entry = h.log()[-1]
        assert (entry["action"], entry["reason"], entry["thread_id"], entry["client"]) == \
            ("deny", "unknown client", None, "127.0.0.1")
    run(tmp_path, scenario)


def test_ip_literals_are_refused_unless_that_address_is_listed(tmp_path):
    async def scenario(h: Harness):
        for target in ("127.0.0.1", "[::1]", "2130706433", "0x7f.0.0.1", "127.1", "017700000001"):
            response = await h.send(f"CONNECT {target}:{h.uport} HTTP/1.1\r\n\r\n".encode())
            assert status(response) == 403, target
        assert h.connected == [] and h.resolved == []
        h.write_policy(allow=["127.0.0.1"])
        assert status(await h.connect("127.0.0.1")) == 200
        assert h.resolved == []                         # a literal is never looked up
        # Even in public mode a bare address must be listed, however it is spelled.
        h.write_policy(allow=[], mode="public")
        for target in ("127.0.0.1", "[::1]", "2130706433", "0x7f.0.0.1", "127.1", "017700000001"):
            assert status(await h.send(f"CONNECT {target}:{h.uport} HTTP/1.1\r\n\r\n".encode())) == 403, target
            assert status(await h.send(f"GET http://{target}:{h.uport}/ HTTP/1.1\r\n\r\n".encode())) == 403, target
        assert h.resolved == [] and len(h.connected) == 1
    run(tmp_path, scenario)


# ---------------------------------------------------------------------------------------------- private addresses

PRIVATE = ["127.0.0.1", "127.8.9.10", "10.0.0.5", "172.16.0.1", "172.31.255.254", "192.168.1.1", "169.254.169.254",
           "169.254.0.7", "100.64.0.1", "100.100.100.200", "0.0.0.0", "224.0.0.1", "255.255.255.255", "192.0.0.192",
           "198.18.0.1", "168.63.129.16", "::1", "::", "fe80::1", "fd00:ec2::254", "fc00::1", "ff02::1",
           "::ffff:10.0.0.1", "::ffff:127.0.0.1", "64:ff9b::a00:1", "2002:a00:1::1", "2001:db8::1", "fe80::1%eth0",
           "not-an-address"]
PUBLIC_ADDRESSES = [PUBLIC, "1.1.1.1", "8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"]


@pytest.mark.parametrize("address", PRIVATE)
def test_private_addresses_are_blocked(address):
    assert proxy_mod.address_block_reason(address) is not None
    if address not in ("127.0.0.1", "127.8.9.10", "::1", "::ffff:127.0.0.1"):
        # The test-only switch lifts the loopback rule and nothing else.
        assert proxy_mod.address_block_reason(address, permit_loopback=True) is not None


@pytest.mark.parametrize("address", PUBLIC_ADDRESSES)
def test_public_addresses_are_not_blocked(address):
    assert proxy_mod.address_block_reason(address) is None


def test_names_that_resolve_to_private_addresses_are_refused_with_the_test_switch_off(tmp_path):
    async def scenario(h: Harness):
        h.redirect_connections = True
        cases = {f"private{i}.test": [address] for i, address in enumerate(PRIVATE)}
        cases["mixed.test"] = [PUBLIC, "10.0.0.1"]           # ANY private answer refuses the whole name
        cases["mixed6.test"] = ["2606:4700:4700::1111", "fd00:ec2::254"]
        cases["empty.test"] = []
        h.names.update(cases)
        h.write_policy(allow=["*.test"])
        for name in cases:
            for response in (await h.connect(name), await h.get(name)):
                assert status(response) == 403, (name, cases[name])
                assert "private" in response.decode()
        assert h.connected == [] and h.requests == []        # nothing was ever dialled
        assert h.log()[-1]["reason"] == "private address" and h.log()[-1]["action"] == "deny"
        # The same route with a public answer does go through, so the refusals above are the address rule at work.
        h.names["public.test"] = [PUBLIC]
        assert status(await h.connect("public.test")) == 200
        assert h.connected == [(PUBLIC, h.uport)]
    run(tmp_path, scenario, permit_loopback=False)


def test_a_listed_private_address_is_still_refused(tmp_path):
    async def scenario(h: Harness):
        h.write_policy(allow=["127.0.0.1", "10.0.0.5", "169.254.169.254"])
        for target in ("127.0.0.1", "10.0.0.5", "169.254.169.254"):
            assert status(await h.connect(target)) == 403
        assert h.connected == []
    run(tmp_path, scenario, permit_loopback=False)


def test_rebinding_the_proxy_connects_to_the_address_it_checked_and_resolves_once(tmp_path):
    async def scenario(h: Harness):
        h.redirect_connections = True
        answers = [[PUBLIC], ["127.0.0.1"], ["10.0.0.1"]]    # a hostile DNS server changes its answer after the check

        async def rebinding(host: str) -> list[str]:
            h.resolved.append(host)
            return answers[min(len(h.resolved) - 1, len(answers) - 1)]

        h.proxy.resolver = rebinding
        assert status(await h.connect("upstream.test")) == 200
        assert h.resolved == ["upstream.test"]               # one lookup per request ...
        assert h.connected == [(PUBLIC, h.uport)]            # ... and the dial went to the address that was checked
        # The next request gets the rebound (loopback) answer, and that one is refused outright.
        assert status(await h.connect("upstream.test")) == 403
        assert h.connected == [(PUBLIC, h.uport)]
    run(tmp_path, scenario, permit_loopback=False)


# ---------------------------------------------------------------------------------------------- policy file and log

def test_policy_is_reloaded_when_the_file_changes_and_fails_closed(tmp_path):
    async def scenario(h: Harness):
        h.write_policy(allow=["other.test"])
        assert status(await h.connect("upstream.test")) == 403
        h.write_policy(allow=["upstream.test"])
        assert status(await h.connect("upstream.test")) == 200
        h.write_policy(raw="{ this is not json")
        assert status(await h.connect("upstream.test")) == 403
        h.write_policy(allow=["upstream.test"])
        assert status(await h.connect("upstream.test")) == 200
        h.write_policy(raw=json.dumps(["not", "an", "object"]))
        assert status(await h.connect("upstream.test")) == 403
        h.write_policy(allow=["upstream.test"])
        h.policy_path.unlink()
        assert status(await h.connect("upstream.test")) == 403
        assert len(h.requests) == 2
    run(tmp_path, scenario)


def test_a_malformed_policy_can_only_be_stricter():
    policy = proxy_mod.Policy({"ports": [443, "80", True, 70000], "default": {"mode": "public", "allow": ["d.test"]},
                               "clients": {"10.0.0.9": {"mode": "anything", "allow": ["a.test"]},
                                           "10.0.0.10": {"allow": ["a.test", 7, "*.*.test", "*.", "b*.test", "*.w.test"]},
                                           "10.0.0.11": {"mode": "allowlist"},
                                           "bogus": {"mode": "public"}, "10.0.0.12": "public"}})
    assert policy.ports == frozenset({443})
    assert set(policy.clients) == {"10.0.0.9", "10.0.0.10", "10.0.0.11"}
    assert proxy_mod.decide(policy, "10.0.0.9", "a.test", 443).reason == "no policy"      # unknown mode: refuse
    inherited = policy.clients["10.0.0.10"]
    assert inherited.mode == "public" and inherited.exact == {"a.test"} and inherited.suffixes == [".w.test"]
    assert proxy_mod.decide(policy, "10.0.0.11", "d.test", 443).allow            # allow list inherited from default
    assert not proxy_mod.decide(policy, "10.0.0.11", "a.test", 443).allow
    assert not proxy_mod.decide(policy, "10.0.0.12", "a.test", 443).allow
    assert not proxy_mod.decide(proxy_mod.Policy(None), "10.0.0.9", "a.test", 443).allow


def test_decisions_are_logged_one_json_object_per_line(tmp_path):
    async def scenario(h: Harness):
        await h.connect("upstream.test")
        await h.get("evil.example", 8080)
        allow, deny = h.log()
        assert set(allow) == {"ts", "client", "thread_id", "sandbox_id", "host", "port", "action", "reason"}
        assert (allow["action"], allow["reason"], allow["host"], allow["port"]) == ("allow", "listed", "upstream.test", h.uport)
        assert (allow["thread_id"], allow["sandbox_id"], allow["client"]) == ("th_test", "sb_test", "127.0.0.1")
        assert (deny["action"], deny["reason"], deny["host"], deny["port"]) == ("deny", "host not on the allowlist", "evil.example", 8080)
        assert allow["ts"].endswith("Z") and len(allow["ts"]) == 24
    run(tmp_path, scenario)


def test_the_log_is_rotated(tmp_path):
    async def scenario(h: Harness):
        for _ in range(4):
            await h.connect("evil.example")
        assert h.log_path.with_name("egress.jsonl.1").exists() and 1 <= len(h.log()) <= 3
    run(tmp_path, scenario, log_max_bytes=200)


# ---------------------------------------------------------------------------------------------- hostile input

MALFORMED = [
    b"GARBAGE\r\n\r\n",
    b"GET / HTTP/1.1\r\nHost: upstream.test\r\n\r\n",                      # origin-form: this is not a web server
    b"GET https://upstream.test/ HTTP/1.1\r\n\r\n",
    b"GET ftp://upstream.test/ HTTP/1.1\r\n\r\n",
    b"GET http://user:pw@upstream.test/ HTTP/1.1\r\n\r\n",
    b"GET http:///nohost HTTP/1.1\r\n\r\n",
    b"GET http://[::1/ HTTP/1.1\r\n\r\n",
    b"CONNECT upstream.test HTTP/1.1\r\n\r\n",                             # no port
    b"CONNECT a:b:c HTTP/1.1\r\n\r\n",
    b"CONNECT upstream.test:99999999 HTTP/1.1\r\n\r\n",
    b"CONNECT upstream.test:8\xb2 HTTP/1.1\r\n\r\n",
    b"CONNECT upstream.test:443 HTTP/2.0\r\n\r\n",
    b"PRI * HTTP/2.0\r\n\r\n",
    b"CONNECT  upstream.test:443 HTTP/1.1\r\n\r\n",
    b"GET http://upstream.test/ HTTP/1.1\r\nX-A: 1\r\n folded\r\n\r\n",
    b"GET http://upstream.test/ HTTP/1.1\r\nno colon here\r\n\r\n",
    b"GET http://upstream.test/ HTTP/1.1\nHost: x\r\n\r\n",
    b"GET http://upstream.test/\x00 HTTP/1.1\r\n\r\n",
    b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03\xff\xfe\r\n\r\n",
    b"\r\n\r\n",
]


def test_malformed_requests_get_400_and_never_reach_upstream(tmp_path):
    async def scenario(h: Harness):
        h.write_policy(ports=[80, 443, h.uport])
        h.names["upstream.test"] = ["127.0.0.1"]
        for payload in MALFORMED:
            assert status(await h.send(payload)) == 400, payload
        # Clients that hang up early, or half-way through a request.
        for partial in (b"", b"CONNECT upstream.te"):
            reader, writer = await asyncio.open_connection("127.0.0.1", h.port)
            writer.write(partial)
            await writer.drain()
            writer.close()
        await asyncio.sleep(0.1)
        assert h.connected == [] and h.requests == [] and h.log() == []
        assert status(await h.connect("upstream.test")) == 200              # and the proxy is still serving
    run(tmp_path, scenario)


def test_oversized_header_is_refused(tmp_path):
    async def scenario(h: Harness):
        assert proxy_mod.HEADER_LIMIT == 16 * 1024
        big = b"GET http://upstream.test/ HTTP/1.1\r\nX-Pad: " + b"a" * 20_000        # no end of headers in sight
        assert status(await h.send(big)) == 431
        assert status(await h.send(big + b"\r\n\r\n")) == 431
        assert h.requests == []
        assert status(await h.connect("upstream.test")) == 200
    run(tmp_path, scenario)


def test_slow_and_idle_connections_are_dropped(tmp_path):
    async def scenario(h: Harness):
        assert status(await h.send(b"CONNECT upstream.te")) == 408                   # never finishes its request
        # A tunnel that nobody uses is closed after the idle timeout.
        held = []
        blackhole = await asyncio.start_server(lambda r, w: held.append(w), "127.0.0.1", 0)
        port = blackhole.sockets[0].getsockname()[1]
        h.write_policy(ports=[port])
        started = asyncio.get_running_loop().time()
        response = await h.send(f"CONNECT upstream.test:{port} HTTP/1.1\r\n\r\n".encode(), then=b"")
        assert status(response) == 200 and asyncio.get_running_loop().time() - started < 4
        blackhole.close()
    run(tmp_path, scenario, header_timeout=0.3, idle_timeout=0.4)


def test_unreachable_upstream_is_a_gateway_error_not_a_crash(tmp_path):
    async def scenario(h: Harness):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        dead = sock.getsockname()[1]
        sock.close()
        h.write_policy(ports=[dead, h.uport], allow=["upstream.test", "missing.test"])
        assert status(await h.connect("upstream.test", dead)) in (502, 504)
        assert status(await h.connect("missing.test")) == 502                         # does not resolve
        assert [e["action"] for e in h.log()] == ["allow", "allow"] and "failed" in h.log()[0]["reason"]
        assert status(await h.connect("upstream.test")) == 200
    run(tmp_path, scenario, connect_timeout=2)


def test_the_command_line_cannot_permit_loopback(tmp_path):
    import inspect
    for flag in ("--permit-loopback", "--allow-private", "--resolver"):
        with pytest.raises(SystemExit):
            proxy_mod.main(["--policy", str(tmp_path / "p.json"), flag])
    assert "permit_loopback" not in inspect.getsource(proxy_mod._run)
    assert inspect.signature(proxy_mod.EgressProxy).parameters["permit_loopback"].default is False
