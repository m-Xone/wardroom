"""Thin async wrapper around the docker CLI (or Podman's compatible one). Never a shell: every call is an argv list."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

CONTAINER_PREFIX = "stoa-app-"
TRIAL = "stoa-walls"  # the container of walls.py
INSTALL_FAILED_EXIT = 70
_DAEMON_DOWN = (
    "cannot connect to the docker daemon",
    "error during connect",
    "permission denied while trying to connect",
    "cannot connect to podman",
)
_NO_SUCH_NETWORK = ("not found", "no such network")


class DockerError(RuntimeError):
    """A docker command failed."""


class Refused(DockerError):
    """Nothing went wrong: it is not to be started, and the message says why. `status` is for the API."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


class DockerUnavailable(DockerError):
    """The docker binary is missing or the daemon cannot be reached."""


@dataclass(frozen=True)
class DockerInfo:
    available: bool
    runtimes: frozenset[str] = frozenset()
    detail: str = ""


@dataclass(frozen=True)
class ContainerInfo:
    name: str
    status: str  # created | running | restarting | exited | paused | dead
    running: bool
    restarting: bool
    restart_count: int
    exit_code: int
    started_at: str
    ips: dict[str, str] = field(default_factory=dict)  # network name -> IPv4 address
    labels: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Network:
    apart: bool  # its containers cannot reach each other
    ipv6: bool
    subnet: str
    gateway: str

    def addresses(self) -> range:
        """The addresses for apps, as numbers: without the first few, which the engine gives out, and the last, for trials."""
        net = ipaddress.ip_network(self.subnet)
        return range(int(net.network_address) + 16, int(net.broadcast_address) - 16)

    def last(self, n: int) -> str:
        return str(ipaddress.ip_network(self.subnet).broadcast_address - n)


@dataclass(frozen=True)
class RunSpec:
    app: str
    release: int
    release_dir: Path
    data_dir: Path
    port: int
    start: str
    install: str | None
    env: Mapping[str, str]
    image: str
    runtime: str | None  # None: the engine's default runtime (no --runtime argument)
    network: str
    resolv_conf: Path | None = None  # mounted read-only over /etc/resolv.conf when set
    publish: bool = False  # also publish `port` on a random loopback port of the host
    address: str = ""  # a fixed one on `network`, which no other app ever has
    memory_mb: int | None = None  # None: an install for one user, with room to spare


def container_name(app: str) -> str:
    return CONTAINER_PREFIX + app


def build_script(install: str | None, start: str) -> str:
    """The ``sh -c`` script for an app container: optional install (fail fast), then start."""
    if not install:
        return start
    return (
        f"(\nset -e\n{install}\n)\n"
        f'[ "$?" -eq 0 ] || {{ echo "stoa: install command failed" >&2; exit {INSTALL_FAILED_EXIT}; }}\n'
        f"{start}"
    )


def run_args(spec: RunSpec) -> list[str]:
    """Arguments (after the docker binary) that launch the app container."""
    args = [
        "run", "-d",
        "--name", container_name(spec.app),
        *(("--runtime", spec.runtime) if spec.runtime else ()),
        "--network", spec.network,
        *(("--ip", spec.address) if spec.address else ()),
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "512",
        *(("--memory", "2g", "--cpus", "2") if spec.memory_mb is None else _share(spec.memory_mb)),
        "--restart", "unless-stopped",
        "--label", f"stoa.app={spec.app}",
        "--label", f"stoa.release={spec.release}",
        "-v", f"{spec.release_dir}:/app",
        "-v", f"{spec.data_dir}:/data",
        "-w", "/app",
        "-e", f"PORT={spec.port}",
        "-e", f"STOA_APP={spec.app}",
        "-e", "STOA_DATA_DIR=/data",
    ]  # fmt: skip
    if spec.resolv_conf is not None:
        # Docker points containers on user-defined networks at its embedded DNS (127.0.0.11), which gVisor's
        # network stack cannot reach, and `--dns` only changes what that resolver forwards to. Mounting a real
        # resolv.conf is what actually gives the sandbox name resolution.
        args += ["-v", f"{spec.resolv_conf}:/etc/resolv.conf:ro"]
    if spec.publish:
        # Where container addresses are not reachable from the host (macOS, Windows, rootless engines) the app
        # port is published on a host port the engine picks, bound to loopback only; `docker port` reports it.
        args += ["-p", f"127.0.0.1::{spec.port}"]
    for key, value in spec.env.items():
        args += ["-e", f"{key}={value}"]
    args += [spec.image, "sh", "-c", build_script(spec.install, spec.start)]
    return args


def _share(memory_mb: int) -> tuple[str, ...]:
    """What one app gets of a machine that many people use. What it prints is kept by the engine, on the engine's disk."""
    return ("--memory", f"{memory_mb}m", "--memory-swap", f"{memory_mb}m", "--cpus", "1", "--log-driver", "json-file", "--log-opt", "max-size=10m")


_SIZE = re.compile(r"^([0-9.]+)\s*([kKMGT]?i?)B")
_UNIT = {"": 1, "k": 1000, "K": 1000, "Ki": 1024, "ki": 1024, "M": 1000**2, "Mi": 1024**2, "G": 1000**3, "Gi": 1024**3, "T": 1000**4, "Ti": 1024**4}


class Docker:
    """Runs docker CLI commands. `command` is the argv prefix, normally ``[docker_bin]``."""

    def __init__(self, command: Sequence[str], *, timeout: float = 60.0) -> None:
        self._command = list(command)
        self._timeout = timeout

    async def info(self) -> DockerInfo:
        """Whether the engine is reachable, and which runtimes it has registered."""
        try:
            out = await self._exec("info", "--format", "{{json .Runtimes}}", timeout=15.0)
            runtimes = json.loads(out)
            if not isinstance(runtimes, (dict, list)) and runtimes is not None:
                raise ValueError("not a list of runtimes")
        except DockerUnavailable as exc:
            return DockerInfo(available=False, detail=str(exc))
        except (DockerError, ValueError) as exc:
            # An engine whose `info` has no runtime list (Podman) still counts when a plain `info` succeeds;
            # it then has no named runtimes, so only its default one is used.
            return await self._plain_info(str(exc) or "unexpected output from docker info")
        return DockerInfo(available=True, runtimes=frozenset(runtimes or ()))

    async def _plain_info(self, first_failure: str) -> DockerInfo:
        try:
            out = await self._exec("info", timeout=15.0, merge_stderr=True)
        except DockerError as exc:
            return DockerInfo(available=False, detail=str(exc) or first_failure)
        if any(marker in out.lower() for marker in _DAEMON_DOWN):
            return DockerInfo(available=False, detail=first_failure)
        return DockerInfo(available=True, detail="the engine does not list its runtimes")

    async def run(self, spec: RunSpec) -> str:
        """Start the app container detached; returns the container id."""
        return (await self._exec(*run_args(spec))).strip()

    async def published_port(self, name: str, port: int) -> int | None:
        """The loopback host port that container port `port` is published on, or None if there is none."""
        try:
            out = await self._exec("port", name, f"{port}/tcp", missing_ok=True)
        except DockerUnavailable:
            raise
        except DockerError:  # the container exists but does not publish that port
            return None
        for line in out.splitlines():  # e.g. "127.0.0.1:49153"; never trust anything but a port number
            host_port = line.strip().rpartition(":")[2]
            if host_port.isascii() and host_port.isdigit() and 1 <= int(host_port) <= 65535:
                return int(host_port)
        return None

    async def ensure_network(self, name: str) -> bool:
        """Create the bridge network `name` if the engine does not have it; True when it was created."""
        try:
            await self._exec("network", "inspect", "--format", "{{.Name}}", name)
            return False
        except DockerUnavailable:
            raise
        except DockerError as exc:
            if not any(marker in str(exc).lower() for marker in _NO_SUCH_NETWORK):
                raise
        try:  # containers on it should not reach each other; engines without that option get a plain bridge
            await self._exec("network", "create", "--driver", "bridge", "-o", "com.docker.network.bridge.enable_icc=false", name)
        except DockerUnavailable:
            raise
        except DockerError:
            try:
                await self._exec("network", "create", name)
            except DockerUnavailable:
                raise
            except DockerError as exc:
                if "already exists" not in str(exc).lower():  # lost a race with another launch: it is there now
                    raise
                return False
        return True

    async def network(self, name: str) -> Network | None:
        """What there is to know about a network, or None if there is none of that name."""
        try:
            found = json.loads(await self._exec("network", "inspect", "--format", "{{json .}}", name))
        except DockerUnavailable:
            raise
        except DockerError as exc:
            if any(marker in str(exc).lower() for marker in _NO_SUCH_NETWORK):
                return None
            raise
        except ValueError:
            raise DockerError("unexpected output from docker network inspect") from None
        ranges = [r for r in ((found.get("IPAM") or {}).get("Config") or []) if ":" not in str(r.get("Subnet") or ":")]
        first = ranges[0] if ranges else {}
        return Network(
            apart=str((found.get("Options") or {}).get("com.docker.network.bridge.enable_icc")).lower() == "false",
            ipv6=bool(found.get("EnableIPv6")), subnet=str(first.get("Subnet") or ""), gateway=str(first.get("Gateway") or ""),
        )  # fmt: skip

    async def try_out(self, network: str, address: str, runtime: str | None, image: str, script: str, argument: str) -> str:
        """Run a few lines of Python in a container on `network`, and return what they print, with line ends as on Linux whatever the host."""
        await self._exec("rm", "-f", TRIAL, missing_ok=True)
        return (await self._exec("run", "--rm", "--name", TRIAL, *(("--runtime", runtime) if runtime else ()), "--network", network, "--ip", address,
                                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "64", "--memory", "256m", "--read-only",
                                image, "python3", "-c", script, argument)).replace("\r", "")  # fmt: skip  (a pipe on Windows may even make \r\r\n of it)

    async def usage(self, *names: str) -> dict[str, tuple[int, float, int]]:
        """What running containers use: bytes of memory, percent of one processor, and bytes written outside their volumes."""
        if not names:
            return {}
        out = await self._exec("stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}", *names, missing_ok=True)
        used = {}
        for line in out.splitlines():
            name, _, rest = line.partition("\t")
            memory, _, cpu = rest.partition("\t")
            size = _SIZE.match(memory.strip())
            if name in names and size:
                percent = cpu.strip().rstrip("%")
                used[name] = (int(float(size[1]) * _UNIT.get(size[2], 1)), float(percent) if percent.replace(".", "", 1).isdigit() else 0.0)
        written = json.loads(await self._exec("inspect", "--size", "--type", "container", *names, missing_ok=True) or "[]")
        sizes = {str(d.get("Name", "")).lstrip("/"): int(d.get("SizeRw") or 0) for d in written}
        return {name: (*what, sizes.get(name, 0)) for name, what in used.items()}

    async def inspect(self, *names: str) -> dict[str, ContainerInfo]:
        """Inspect containers by name. Containers that do not exist are absent from the result."""
        if not names:
            return {}
        out = await self._exec("inspect", "--type", "container", *names, missing_ok=True)
        try:
            documents = json.loads(out or "[]")
        except ValueError:
            raise DockerError("unexpected output from docker inspect") from None
        infos = (_container_info(document) for document in documents)
        return {info.name: info for info in infos}

    async def remove(self, name: str) -> None:
        """Force-remove a container; a missing container is not an error."""
        await self._exec("rm", "-f", name, missing_ok=True)

    async def stop(self, name: str, *, grace: int = 10) -> None:
        """Stop a container, keeping it (and its logs); a missing container is not an error."""
        await self._exec("stop", "-t", str(grace), name, timeout=grace + 30.0, missing_ok=True)

    async def logs(self, name: str, tail: int) -> str:
        """Last `tail` lines of the container's stdout and stderr; empty if the container is gone."""
        return await self._exec("logs", "--tail", str(tail), name, merge_stderr=True, missing_ok=True)

    async def list_names(self, filter_expr: str) -> list[str]:
        """Names of all containers (running or not) matching one ``docker ps --filter`` expression."""
        out = await self._exec("ps", "-a", "--filter", filter_expr, "--format", "{{.Names}}")
        return [line.strip() for line in out.splitlines() if line.strip()]

    async def _exec(
        self, *args: str, timeout: float | None = None, merge_stderr: bool = False, missing_ok: bool = False
    ) -> str:
        try:
            process = await asyncio.create_subprocess_exec(
                *self._command,
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise DockerUnavailable(f"cannot run {self._command[0]}: {exc.strerror or exc}") from exc
        try:
            out_bytes, err_bytes = await asyncio.wait_for(process.communicate(), timeout or self._timeout)
        except BaseException as exc:  # timeout or cancellation: do not leave the child behind
            if process.returncode is None:
                process.kill()
                await process.wait()
            if isinstance(exc, asyncio.TimeoutError):
                raise DockerError(f"docker {args[0]} timed out") from None
            raise
        out = out_bytes.decode("utf-8", "replace")
        if process.returncode == 0:
            return out
        message = (out if merge_stderr else err_bytes.decode("utf-8", "replace")).strip()
        lowered = message.lower()
        if any(marker in lowered for marker in _DAEMON_DOWN):
            raise DockerUnavailable(message)
        errors = [line for line in lowered.splitlines() if line.strip()]
        if missing_ok and errors and all("no such" in line for line in errors):
            return "" if merge_stderr else out
        raise DockerError(message or f"docker {args[0]} exited with status {process.returncode}")


def _container_info(document: dict[str, Any]) -> ContainerInfo:
    state = document.get("State") or {}
    networks = (document.get("NetworkSettings") or {}).get("Networks") or {}
    return ContainerInfo(
        name=str(document.get("Name", "")).lstrip("/"),
        status=str(state.get("Status", "")),
        running=bool(state.get("Running")),
        restarting=bool(state.get("Restarting")),
        restart_count=int(document.get("RestartCount") or 0),
        exit_code=int(state.get("ExitCode") or 0),
        started_at=str(state.get("StartedAt", "")),
        ips={name: net["IPAddress"] for name, net in networks.items() if net and net.get("IPAddress")},
        labels=dict((document.get("Config") or {}).get("Labels") or {}),
    )
