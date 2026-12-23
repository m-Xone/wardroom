"""Shared test doubles and builders. Nothing here needs Docker."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import tarfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, AsyncIterator

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDictProxy
from yarl import URL

from stoa import walls
from stoa.config import Config
from stoa.docker import ContainerInfo, DockerError, DockerInfo, DockerUnavailable, Network, RunSpec, container_name
from stoa.proxy import Target, Upstream
from stoa.server import SERVER_LIMITS, TOKEN, create_app

ADMIN = "localhost:7800"


async def _not_refused() -> bool:
    return False


walls._refused_here = _not_refused  # no test goes to the network, and none waits for it


class FakeDocker:
    """In-memory stand-in for `stoa.docker.Docker` that records every call."""

    def __init__(self, *, available: bool = True, runtimes: tuple[str, ...] = ("runc", "runsc")) -> None:
        self.available = available
        self.runtimes = runtimes
        self.containers: dict[str, ContainerInfo] = {}
        self.specs: dict[str, RunSpec] = {}
        self.calls: list[tuple[str, str]] = []
        self.silent_releases: set[int] = set()  # start but never open their port
        self.crashing_releases: set[int] = set()  # exit immediately, restart forever
        self.log_text = "Error: something broke\n"
        self.networks: set[str] = {"stoa-apps"}
        self.published: dict[str, int] = {}  # container -> loopback host port (containers run with publish=True)
        self.connected: set[str] = set()  # networks whose containers can reach each other
        self.answers: dict[str, str] = {}  # what a trial on the apps' network gets, by address (walls.py); the rest is silent
        self.trials = 0
        self.uses: dict[str, tuple[int, float, int]] = {}
        self._next_ip = 2

    def _check(self) -> None:
        if not self.available:
            raise DockerUnavailable("Cannot connect to the Docker daemon")

    async def info(self) -> DockerInfo:
        return DockerInfo(self.available, frozenset(self.runtimes) if self.available else frozenset())

    async def run(self, spec: RunSpec) -> str:
        self._check()
        name = container_name(spec.app)
        self.calls.append(("run", name))
        if name in self.containers:
            raise DockerError(f"Conflict. The container name {name} is already in use")
        crashing = spec.release in self.crashing_releases
        self.containers[name] = ContainerInfo(
            name=name, status="restarting" if crashing else "running", running=True, restarting=crashing,
            restart_count=4 if crashing else 0, exit_code=1 if crashing else 0, started_at=f"t{len(self.calls)}",
            ips={spec.network: spec.address or f"10.87.16.{self._next_ip}"},
            labels={"stoa.app": spec.app, "stoa.release": str(spec.release)},
        )  # fmt: skip
        self.specs[name] = spec
        if spec.publish:
            self.published[name] = 49000 + self._next_ip
        self._next_ip += 1
        return "c0ffee"

    async def ensure_network(self, name: str) -> bool:
        self._check()
        self.calls.append(("ensure_network", name))
        created = name not in self.networks
        self.networks.add(name)
        return created

    async def network(self, name: str) -> Network | None:
        self._check()
        return Network(name not in self.connected, False, "10.87.16.0/20", "10.87.16.1") if name in self.networks else None

    async def try_out(self, network: str, address: str, runtime: str | None, image: str, script: str, argument: str) -> str:
        self._check()
        self.trials += 1
        said = {"192.0.2.87": "refused", **self.answers}
        return json.dumps({f"{host}:{port}": said.get(f"{host}:{port}", said.get(host, "silent")) for host, port in json.loads(argument)})

    async def usage(self, *names: str) -> dict[str, tuple[int, float, int]]:
        self._check()
        return {name: self.uses.get(name, (50_000_000, 1.5, 0)) for name in names if name in self.containers}

    async def published_port(self, name: str, port: int) -> int | None:
        self._check()
        spec = self.specs.get(name)
        if name not in self.containers or spec is None or spec.port != port:
            return None
        return self.published.get(name)

    async def inspect(self, *names: str) -> dict[str, ContainerInfo]:
        self._check()
        return {name: self.containers[name] for name in names if name in self.containers}

    async def remove(self, name: str) -> None:
        self._check()
        self.calls.append(("rm", name))
        self.containers.pop(name, None)
        self.published.pop(name, None)

    async def stop(self, name: str, *, grace: int = 10) -> None:
        self._check()
        self.calls.append(("stop", name))
        if name in self.containers:
            self.containers[name] = replace(self.containers[name], status="exited", running=False, restarting=False)

    async def logs(self, name: str, tail: int) -> str:
        self._check()
        return self.log_text if name in self.containers else ""

    async def list_names(self, filter_expr: str) -> list[str]:
        self._check()
        prefix = "wardroom-sbx-" if filter_expr.startswith("name=") else "stoa-app-"
        return [name for name in self.containers if name.startswith(prefix)]

    async def probe(self, host: str, port: int) -> bool:
        """The injected prober: a container's port is open unless its release is marked silent."""
        for name, info in self.containers.items():
            if host in info.ips.values():
                return self.specs[name].release not in self.silent_releases and self.specs[name].port == port
            if host == "127.0.0.1" and self.published.get(name) == port:  # reached through its published port
                return self.specs[name].release not in self.silent_releases
        return False

    def release_of(self, app: str) -> int | None:
        spec = self.specs.get(container_name(app))
        return spec.release if spec and container_name(app) in self.containers else None


class FakeResolver:
    """Points registered container names at local test servers."""

    def __init__(self, upstreams: dict[str, Upstream] | None = None) -> None:
        self.upstreams = dict(upstreams or {})
        self.invalidated: list[str] = []

    async def resolve(self, target: Target) -> Upstream | None:
        upstream = self.upstreams.get(target.container)
        return Upstream(upstream.host, upstream.port) if upstream else None

    def invalidate(self, container: str) -> None:
        self.invalidated.append(container)


def tarball(files: dict[str, bytes | str]) -> bytes:
    """A gzip tarball with the given files, rooted like ``tar -czf - -C appdir .``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, content in files.items():
            data = content.encode() if isinstance(content, str) else content
            info = tarfile.TarInfo(f"./{name}")
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def manifest_header(manifest: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(manifest).encode()).decode().rstrip("=")


SERVICE = {"kind": "service", "start": "node server.js", "port": 3000}
STATIC = {"kind": "static"}


@dataclass
class Harness:
    client: TestClient
    config: Config
    docker: FakeDocker
    resolver: FakeResolver
    app: web.Application
    token: str

    def auth(self, host: str = ADMIN) -> dict[str, str]:
        guarded = {"X-Stoa-Guarded": "1"} if self.config.guarded else {}
        return {"Host": host, "Authorization": f"Bearer {self.token}", **guarded}

    async def api(self, method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        headers = {**self.auth(), **kwargs.pop("headers", {})}
        async with self.client.request(method, path, headers=headers, **kwargs) as response:
            return response.status, await response.json()

    async def deploy(self, name: str, manifest: dict[str, Any], files: dict[str, bytes | str] | None = None) -> tuple[int, Any]:
        headers = {"X-Stoa-Manifest": manifest_header(manifest), "Content-Type": "application/gzip"}
        body = tarball(files if files is not None else {"index.html": "<h1>hi</h1>"})
        return await self.api("PUT", f"/api/apps/{name}/releases", data=body, headers=headers)

    def url(self, raw_path: str) -> URL:
        """Absolute URL for a raw (already encoded) request target, sent exactly as written."""
        return URL(str(self.client.make_url("/")).rstrip("/") + raw_path, encoded=True)

    async def get(self, host: str, path: str = "/", **kwargs: Any) -> tuple[int, CIMultiDictProxy[str], bytes]:
        headers = {"Host": host, **kwargs.pop("headers", {})}
        async with self.client.session.get(self.url(path), headers=headers, allow_redirects=False, **kwargs) as response:
            return response.status, response.headers, await response.read()


@contextlib.asynccontextmanager
async def running(home: Path, *, docker: FakeDocker | None = None, resolver: FakeResolver | None = None,
                  ask: Any = None, **overrides: Any) -> AsyncIterator[Harness]:  # fmt: skip
    """A Stoa server on an ephemeral local port, with fakes for docker and upstream resolution."""
    config = Config(home=home, **{"health_timeout": 0.2, "health_interval": 0.01, **overrides})
    docker = docker or FakeDocker()
    resolver = resolver or FakeResolver()
    app = create_app(config, docker=docker, resolver=resolver, prober=docker.probe, run_monitor=False, ask=ask)  # type: ignore[arg-type]
    server = TestServer(app)
    await server.start_server(**SERVER_LIMITS)
    client = TestClient(server)
    try:
        yield Harness(client, config, docker, resolver, app, app[TOKEN])
    finally:
        await client.close()
