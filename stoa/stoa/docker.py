"""Thin async wrapper around the docker CLI. Never a shell: every call is an argv list."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

CONTAINER_PREFIX = "stoa-app-"
INSTALL_FAILED_EXIT = 70
_DAEMON_DOWN = ("cannot connect to the docker daemon", "error during connect", "permission denied while trying to connect")


class DockerError(RuntimeError):
    """A docker command failed."""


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
    runtime: str
    network: str
    resolv_conf: Path | None = None  # mounted read-only over /etc/resolv.conf when set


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
        "--runtime", spec.runtime,
        "--network", spec.network,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "512",
        "--memory", "2g",
        "--cpus", "2",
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
    for key, value in spec.env.items():
        args += ["-e", f"{key}={value}"]
    args += [spec.image, "sh", "-c", build_script(spec.install, spec.start)]
    return args


class Docker:
    """Runs docker CLI commands. `command` is the argv prefix, normally ``[docker_bin]``."""

    def __init__(self, command: Sequence[str], *, timeout: float = 60.0) -> None:
        self._command = list(command)
        self._timeout = timeout

    async def info(self) -> DockerInfo:
        """Whether the daemon is reachable, and which runtimes it has registered."""
        try:
            out = await self._exec("info", "--format", "{{json .Runtimes}}", timeout=15.0)
            runtimes = json.loads(out)
        except DockerError as exc:
            return DockerInfo(available=False, detail=str(exc))
        except ValueError:
            return DockerInfo(available=False, detail="unexpected output from docker info")
        return DockerInfo(available=True, runtimes=frozenset(runtimes or ()))

    async def run(self, spec: RunSpec) -> str:
        """Start the app container detached; returns the container id."""
        return (await self._exec(*run_args(spec))).strip()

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
