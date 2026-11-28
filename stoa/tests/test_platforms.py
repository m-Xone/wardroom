"""Running on hosts that are not a provisioned Linux box: runtime fallback, published ports, Podman, data paths."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from helpers import SERVICE, STATIC, FakeDocker, running
from stoa.apps import choose_runtime, describe_isolation
from stoa.config import Config, ConfigError, default_home, default_publish, resolve_engine
from stoa.docker import Docker, DockerError, DockerInfo, DockerUnavailable, RunSpec, run_args
from stoa.proxy import DockerResolver, Target, Upstream
from stoa.server import STORE

FAKE = Path(__file__).with_name("fake_docker.py")
SANDBOX = "wardroom-sbx-th_1-main"


def fake(tmp_path: Path, replies: dict[str, dict[str, Any]] | None = None) -> tuple[Docker, Path]:
    record = tmp_path / "record.jsonl"
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"record": str(record), "replies": replies or {}}), encoding="utf-8")
    return Docker([sys.executable, str(FAKE), str(scenario)]), record


def recorded(record: Path) -> list[list[str]]:
    return [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]


# -- runtime selection -----------------------------------------------------------------------------


def test_choose_runtime() -> None:
    gvisor = DockerInfo(True, frozenset({"runc", "runsc"}))
    plain = DockerInfo(True, frozenset({"runc"}))
    podman = DockerInfo(True, frozenset())  # an engine that does not list runtimes
    down = DockerInfo(False)
    assert [choose_runtime("auto", info) for info in (gvisor, plain, podman, down)] == ["runsc", "default", "default", None]
    assert [choose_runtime("runsc", info) for info in (gvisor, plain, podman, down)] == ["runsc", None, None, None]
    assert [choose_runtime("runc", info) for info in (gvisor, plain, podman, down)] == ["runc", "runc", None, None]
    assert [choose_runtime("default", info) for info in (gvisor, plain, down)] == ["default", "default", None]
    assert "gVisor" in describe_isolation("auto", gvisor)
    assert "ordinary containers" in describe_isolation("auto", plain) and "weaker" in describe_isolation("auto", plain)
    assert "'runsc' is not registered" in describe_isolation("runsc", plain)
    assert "'kata-fc'" in describe_isolation("kata-fc", DockerInfo(True, frozenset({"kata-fc"})))
    assert "No container engine" in describe_isolation("auto", down)


async def test_auto_runtime_uses_gvisor_when_the_engine_has_it(tmp_path: Path) -> None:
    async with running(tmp_path) as stoa:  # the default: STOA_RUNTIME=auto, fake engine with runc and runsc
        assert stoa.config.runtime == "auto"
        status, health = await stoa.api("GET", "/api/health")
        assert (status, health["docker"], health["runtime"]) == (200, True, "runsc") and "gVisor" in health["isolation"]
        assert (await stoa.deploy("svc", SERVICE))[1]["status"] == "running"
        spec = stoa.docker.specs["stoa-app-svc"]
        assert spec.runtime == "runsc" and spec.resolv_conf == stoa.config.resolv_conf_path and spec.publish is False
        # A host set up for gVisor is provisioned; its network is never touched.
        assert not [call for call in stoa.docker.calls if call[0] == "ensure_network"]


async def test_auto_runtime_falls_back_to_the_engines_default(tmp_path: Path) -> None:
    docker = FakeDocker(runtimes=("runc",))
    docker.networks.clear()
    async with running(tmp_path, docker=docker) as stoa:
        status, health = await stoa.api("GET", "/api/health")
        assert (status, health["docker"], health["runtime"]) == (200, True, "default")
        assert "ordinary containers" in health["isolation"]
        status, body = await stoa.deploy("svc", SERVICE)
        assert (status, body["status"]) == (200, "running")
        spec = stoa.docker.specs["stoa-app-svc"]
        assert spec.runtime is None  # no --runtime argument at all
        assert spec.resolv_conf is None  # the resolv.conf mount is a gVisor workaround only
        assert ("ensure_network", "stoa-apps") in stoa.docker.calls and "stoa-apps" in stoa.docker.networks
        assert "--runtime" not in run_args(spec) and "/etc/resolv.conf" not in " ".join(run_args(spec))


async def test_runtime_named_default_is_accepted(tmp_path: Path) -> None:
    async with running(tmp_path, runtime="default") as stoa:  # even though the engine has runsc
        assert (await stoa.api("GET", "/api/health"))[1]["runtime"] == "default"
        assert (await stoa.deploy("svc", SERVICE))[1]["status"] == "running"
        assert stoa.docker.specs["stoa-app-svc"].runtime is None


def test_run_args_without_runtime_and_with_a_published_port() -> None:
    spec = RunSpec(
        app="demo", release=1, release_dir=Path("/srv/r/1"), data_dir=Path("/srv/d"), port=8080, start="./run",
        install=None, env={"A": "b"}, image="wardroom-sandbox:latest", runtime=None, network="stoa-apps", publish=True,
    )  # fmt: skip
    assert run_args(spec) == [
        "run", "-d",
        "--name", "stoa-app-demo",
        "--network", "stoa-apps",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "512",
        "--memory", "2g",
        "--cpus", "2",
        "--restart", "unless-stopped",
        "--label", "stoa.app=demo",
        "--label", "stoa.release=1",
        "-v", f"{Path('/srv/r/1')}:/app",
        "-v", f"{Path('/srv/d')}:/data",
        "-w", "/app",
        "-e", "PORT=8080",
        "-e", "STOA_APP=demo",
        "-e", "STOA_DATA_DIR=/data",
        "-p", "127.0.0.1::8080",
        "-e", "A=b",
        "wardroom-sandbox:latest", "sh", "-c", "./run",
    ]  # fmt: skip


# -- published ports (hosts that cannot reach container addresses) ----------------------------------


async def test_published_port_is_what_gets_probed_and_proxied(tmp_path: Path) -> None:
    async def hello(request: web.Request) -> web.Response:
        return web.json_response({"host": request.headers["Host"], "path": request.raw_path})

    upstream = web.Application()
    upstream.router.add_get("/{tail:.*}", hello)
    server = TestServer(upstream)
    await server.start_server()
    try:
        docker = FakeDocker(runtimes=("runc",))
        resolver = DockerResolver(docker, publish=True)  # type: ignore[arg-type]
        async with running(tmp_path, docker=docker, resolver=resolver, publish=True) as stoa:  # type: ignore[arg-type]
            status, body = await stoa.deploy("svc", SERVICE)
            assert (status, body["status"]) == (200, "running")  # health came from the published port
            spec = docker.specs["stoa-app-svc"]
            assert spec.publish is True and "127.0.0.1::3000" in run_args(spec)
            assert await resolver.resolve(Target("stoa-app-svc", 3000, "stoa-apps")) == Upstream("127.0.0.1", docker.published["stoa-app-svc"])
            docker.published["stoa-app-svc"] = server.port  # where the engine "published" it
            resolver.invalidate("stoa-app-svc")
            status, _, raw = await stoa.get("svc.localhost:7800", "/x?y=1")
            assert status == 200 and json.loads(raw) == {"host": "svc.localhost:7800", "path": "/x?y=1"}
            # A restart publishes a new port; the stale one is dropped and looked up again.
            assert (await stoa.api("POST", "/api/apps/svc/restart"))[0] == 200
            assert await resolver.resolve(Target("stoa-app-svc", 3000, "stoa-apps")) == Upstream("127.0.0.1", docker.published["stoa-app-svc"])
    finally:
        await server.close()


async def test_a_silent_app_fails_its_deploy_in_publish_mode_too(tmp_path: Path) -> None:
    docker = FakeDocker(runtimes=("runc",))
    docker.silent_releases.add(1)
    resolver = DockerResolver(docker, publish=True)  # type: ignore[arg-type]
    async with running(tmp_path, docker=docker, resolver=resolver, publish=True) as stoa:  # type: ignore[arg-type]
        status, body = await stoa.deploy("svc", SERVICE)
        assert (status, body["status"]) == (200, "failed") and "did not accept connections" in body["status_detail"]


async def test_previews_are_refused_where_ports_must_be_published(tmp_path: Path) -> None:
    async with running(tmp_path, publish=True) as stoa:
        status, body = await stoa.api("POST", "/api/previews", json={"container": SANDBOX, "port": 3000})
        assert status == 501 and "need a Linux host" in body["error"] and "Deploy the app instead" in body["error"]
        assert stoa.app[STORE].previews == {}
        assert (await stoa.deploy("site", STATIC))[1]["status"] == "running"  # everything else is unaffected
    async with running(tmp_path) as stoa:  # the same request on a host that reaches containers directly
        assert (await stoa.api("POST", "/api/previews", json={"container": SANDBOX, "port": 3000}))[0] == 200


async def test_published_port_lookup_through_the_cli(tmp_path: Path) -> None:
    docker, record = fake(tmp_path, {"port": {"stdout": "127.0.0.1:49153\n"}})
    assert await docker.published_port("stoa-app-demo", 3000) == 49153
    assert recorded(record) == [["port", "stoa-app-demo", "3000/tcp"]]
    for stdout, expected in (("0.0.0.0:32768\n[::]:32768\n", 32768), ("[::1]:40000\n", 40000), ("", None),
                             ("garbage\n", None), ("127.0.0.1:99999\n", None)):  # fmt: skip
        docker, _ = fake(tmp_path, {"port": {"stdout": stdout}})
        assert await docker.published_port("stoa-app-demo", 3000) == expected
    for stderr in ("Error: No public port '3000/tcp' published for stoa-app-demo\n",
                   "Error response from daemon: No such container: stoa-app-demo\n"):  # fmt: skip
        docker, _ = fake(tmp_path, {"port": {"stderr": stderr, "code": 1}})
        assert await docker.published_port("stoa-app-demo", 3000) is None
    docker, _ = fake(tmp_path, {"port": {"stderr": "Cannot connect to the Docker daemon at unix:///x.\n", "code": 1}})
    with pytest.raises(DockerUnavailable):
        await docker.published_port("stoa-app-demo", 3000)


async def test_published_resolver_caches_misses_briefly_and_survives_engine_errors() -> None:
    class Ports:
        def __init__(self) -> None:
            self.calls = 0
            self.answer: int | None | Exception = 40001

        async def published_port(self, name: str, port: int) -> int | None:
            self.calls += 1
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    docker = Ports()
    resolver = DockerResolver(docker, publish=True)  # type: ignore[arg-type]
    target = Target("c", 3000, "stoa-apps")
    assert await resolver.resolve(target) == Upstream("127.0.0.1", 40001)
    assert await resolver.resolve(target) == Upstream("127.0.0.1", 40001) and docker.calls == 1  # cached
    assert await resolver.resolve(Target("c", 8080)) == Upstream("127.0.0.1", 40001) and docker.calls == 2  # per port
    resolver.invalidate("c")
    docker.answer = None
    assert await resolver.resolve(target) is None and docker.calls == 3
    resolver.invalidate("c")
    docker.answer = DockerError("boom")
    assert await resolver.resolve(target) is None and docker.calls == 4


# -- the app network on hosts nobody provisioned ---------------------------------------------------

INSPECT = ["network", "inspect", "--format", "{{.Name}}", "stoa-apps"]
CREATE_ISOLATED = ["network", "create", "--driver", "bridge", "-o", "com.docker.network.bridge.enable_icc=false", "stoa-apps"]
CREATE_PLAIN = ["network", "create", "stoa-apps"]
MISSING = {"stderr": "Error response from daemon: network stoa-apps not found\n", "code": 1}


async def test_ensure_network_creates_it_only_when_missing(tmp_path: Path) -> None:
    docker, record = fake(tmp_path, {"network inspect": {"stdout": "stoa-apps\n"}})
    assert await docker.ensure_network("stoa-apps") is False
    assert recorded(record) == [INSPECT]

    record.unlink()
    docker, record = fake(tmp_path, {"network inspect": MISSING, "network create": {"stdout": "0123abcd\n"}})
    assert await docker.ensure_network("stoa-apps") is True
    assert recorded(record) == [INSPECT, CREATE_ISOLATED]


async def test_ensure_network_falls_back_to_a_plain_bridge(tmp_path: Path) -> None:
    # An engine that does not know Docker's bridge options (Podman) gets a plain network.
    replies = {
        "network inspect": {"stderr": "Error: network stoa-apps: unable to find network with name or ID stoa-apps: network not found\n", "code": 125},
        "network create --driver": {"stderr": "Error: unsupported bridge network option com.docker.network.bridge.enable_icc\n", "code": 125},
        "network create": {"stdout": "stoa-apps\n"},
    }
    docker, record = fake(tmp_path, replies)
    assert await docker.ensure_network("stoa-apps") is True
    assert recorded(record) == [INSPECT, CREATE_ISOLATED, CREATE_PLAIN]

    exists = {"stderr": "Error response from daemon: network with name stoa-apps already exists\n", "code": 1}
    docker, _ = fake(tmp_path, {"network inspect": MISSING, "network create": exists})
    assert await docker.ensure_network("stoa-apps") is False  # another launch created it meanwhile

    docker, _ = fake(tmp_path, {"network inspect": MISSING, "network create": {"stderr": "Error: no space left\n", "code": 1}})
    with pytest.raises(DockerError, match="no space left"):
        await docker.ensure_network("stoa-apps")


async def test_ensure_network_does_not_mistake_other_failures_for_a_missing_network(tmp_path: Path) -> None:
    docker, record = fake(tmp_path, {"network": {"stderr": "Cannot connect to the Docker daemon at unix:///x.\n", "code": 1}})
    with pytest.raises(DockerUnavailable):
        await docker.ensure_network("stoa-apps")
    assert recorded(record) == [INSPECT]
    record.unlink()
    docker, record = fake(tmp_path, {"network": {"stderr": "Error response from daemon: something else broke\n", "code": 1}})
    with pytest.raises(DockerError, match="something else"):
        await docker.ensure_network("stoa-apps")
    assert recorded(record) == [INSPECT]


# -- engines: Docker first, Podman when it is the only one ------------------------------------------


def test_engine_binary_falls_back_to_podman_only_for_the_default() -> None:
    def which(*present: str):
        return lambda name: f"/usr/bin/{name}" if name in present else None

    assert resolve_engine(None, which("docker", "podman")) == "docker"
    assert resolve_engine(None, which("docker")) == "docker"
    assert resolve_engine(None, which("podman")) == "podman"
    assert resolve_engine("", which("podman")) == "podman"
    assert resolve_engine(None, which()) == "docker"  # neither: keep the name the error messages talk about
    assert resolve_engine("/opt/bin/nerdctl", which("podman")) == "/opt/bin/nerdctl"  # an explicit choice is never replaced
    assert resolve_engine("docker", which("podman")) == "docker"


async def test_an_engine_without_a_runtime_list_is_still_available(tmp_path: Path) -> None:
    template_error = {"stderr": "Error: template: info:1:7: executing \"info\" at <.Runtimes>: can't evaluate field Runtimes\n", "code": 125}
    docker, record = fake(tmp_path, {"info --format": template_error, "info": {"stdout": "host:\n  arch: arm64\n"}})
    info = await docker.info()
    assert info.available and info.runtimes == frozenset()
    assert recorded(record) == [["info", "--format", "{{json .Runtimes}}"], ["info"]]
    assert choose_runtime("auto", info) == "default" and choose_runtime("runsc", info) is None

    docker, _ = fake(tmp_path, {"info": template_error})  # the plain call fails as well: not available
    assert (await docker.info()).available is False
    docker, _ = fake(tmp_path, {"info --format": template_error, "info": {"stdout": "Client:\nServer:\nERROR: Cannot connect to the Docker daemon at unix:///x\n"}})
    assert (await docker.info()).available is False  # an old CLI that exits 0 while its daemon is down
    docker, _ = fake(tmp_path, {"info": {"stderr": "Cannot connect to Podman. Please verify your connection to the Linux system\n", "code": 125}})
    assert (await docker.info()).available is False
    docker, _ = fake(tmp_path, {"info --format": {"stdout": "not json\n"}, "info": {"stdout": "ok\n"}})
    assert (await docker.info()).available is True


# -- configuration ---------------------------------------------------------------------------------


def test_publish_defaults_follow_the_host_and_the_engine(tmp_path: Path) -> None:
    assert [default_publish(platform, "docker") for platform in ("linux", "darwin", "win32")] == [False, True, True]
    assert default_publish("linux", "podman") and default_publish("linux", "/usr/bin/podman")
    assert default_publish("linux", r"C:\Program Files\RedHat\Podman\podman.exe")
    assert not default_publish("linux", "/usr/bin/docker")
    base = {"STOA_HOME": str(tmp_path), "STOA_DOCKER": "docker"}
    assert Config.from_env(base).publish is (sys.platform in ("darwin", "win32"))
    assert Config.from_env({**base, "STOA_PUBLISH": "1"}).publish is True
    assert Config.from_env({**base, "STOA_PUBLISH": "0"}).publish is False
    assert Config.from_env({**base, "STOA_DOCKER": "podman", "STOA_PUBLISH": "0"}).publish is False
    assert Config.from_env({**base, "STOA_DOCKER": "podman"}).publish is True
    assert Config.from_env(base).runtime == "auto" and Config.from_env(base).docker_bin == "docker"
    with pytest.raises(ConfigError, match="STOA_PUBLISH"):
        Config.from_env({**base, "STOA_PUBLISH": "maybe"})


def test_default_home_per_platform(tmp_path: Path) -> None:
    home = tmp_path / "u"
    assert default_home("stoa", platform="linux", env={}, home=home) == home / ".local" / "share" / "stoa"
    assert default_home("stoa", platform="darwin", env={}, home=home) == home / "Library" / "Application Support" / "Stoa"
    local = tmp_path / "local"
    assert default_home("stoa", platform="win32", env={"LOCALAPPDATA": str(local)}, home=home) == local / "Stoa"
    assert default_home("stoa", platform="win32", env={}, home=home) == home / "AppData" / "Local" / "Stoa"
    assert default_home("stoa", platform="freebsd14", env={}, home=home) == home / ".local" / "share" / "stoa"
    assert Config.from_env({"STOA_HOME": str(tmp_path / "x")}).home == tmp_path / "x"  # the variable always wins
