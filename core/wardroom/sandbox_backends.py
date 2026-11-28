"""The plumbing behind a sandbox, one backend per isolation tier, behind one small interface.

  ContainerBackend   docker / podman command line (tiers `gvisor` and `container`)
  ProcessBackend     one bubblewrap namespace sandbox per command (tier `process`)
  NullBackend        nothing runs (tier `off`)

`sandbox.Sandboxes` owns the records and the lifecycle and calls a backend for the mechanics:

    state(row) -> 'running' | 'stopped' | 'missing'      start(row) -> bool
    exec_argv(row, command, timeout, workdir, shell) -> (argv, env)     # the caller streams its output
    exec_background(row, command, workdir) -> {job, pid, log_path[, note]}
    stop(row)      remove(row)

The functions that build command lines (`run_args`, `bwrap_args`) are pure, so the exact flags are tested
without an engine. Nothing in this file can run a command outside a sandbox: there is no such backend.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from .config import Config

CONTAINER_MODES = ("gvisor", "container")
SYSTEM_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc")
# The whole environment of a command in the process tier. The service's own environment (which may hold API
# credentials) is never passed through.
BWRAP_ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/workspace/.home",
             "LANG": "C.UTF-8", "TERM": "dumb"}
PROCESS_JOB_NOTE = ("Started. Read the log with fs_read. On this machine each command runs in its own process "
                    "namespace, so the job cannot be signalled from another command: it runs until it exits or "
                    "until the sandbox is destroyed with sandbox_destroy.")


class SandboxError(Exception):
    pass


def last_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:300] if lines else ""


def parse_json(text: str) -> object:
    """JSON from a command's output, tolerating warnings printed around it. None if there is none."""
    text = (text or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        for opener, closer in ("{}", "[]"):
            start, end = text.find(opener), text.rfind(closer)
            if 0 <= start < end:
                try:
                    return json.loads(text[start:end + 1])
                except ValueError:
                    pass
        return None


def kill(proc) -> None:
    try:
        if proc.returncode is None:
            proc.kill()
    except (OSError, ProcessLookupError):
        pass


class Engine:
    """The docker or podman command line. Never a shell: every call is an argv list."""

    def __init__(self, binary: str, kind: str = "docker"):
        self.binary, self.kind = binary, kind

    async def run(self, *args: str, timeout: float = 120) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                self.binary, *args, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except FileNotFoundError:
            return 127, "", f"'{self.binary}' is not installed or not on the PATH"
        except (OSError, NotImplementedError, ValueError) as e:
            return 127, "", f"cannot run {self.binary}: {e}"
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            kill(proc)
            return 124, "", f"{self.binary} {args[0]} timed out after {timeout}s"
        except asyncio.CancelledError:
            kill(proc)
            raise
        return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


# ====================================================================== command lines (pure functions)

def host_path(path: Path | str) -> str:
    """A host path as the engine's command line wants it. On Windows that is the ordinary `C:\\dir\\file` form,
    which Docker Desktop and Podman both accept as a bind-mount source (minus the long-path prefix)."""
    text = str(path)
    return text[4:] if text.startswith("\\\\?\\") else text


def container_user(host: str, uid: int) -> str:
    """Linux: the configured uid, which owns the workspace on the host. macOS and Windows: the image's own user
    (1000), because there the engine's file sharing maps ownership and the host uid means nothing inside."""
    return f"{uid}:{uid}" if host == "linux" else "1000:1000"


@dataclass(frozen=True)
class RunSpec:
    engine: str                       # docker | podman
    mode: str                         # gvisor | container
    runtime: str                      # passed as --runtime in the gvisor tier only
    container: str
    hostname: str
    image: str
    default_image: str
    workspace: str
    user: str
    cpus: int
    labels: tuple[str, ...]
    route: str                        # direct | proxy | none
    network: str = ""                 # the engine network for direct and proxy routes
    ip: str = ""                      # fixed address on the proxy network: how the proxy knows who is calling
    dns: tuple[str, ...] = ()
    resolv_conf: str = ""             # host file mounted over /etc/resolv.conf
    env: tuple[str, ...] = ()


def run_args(spec: RunSpec) -> list[str]:
    """Arguments (after the engine binary) that start a sandbox container."""
    if spec.mode not in CONTAINER_MODES:
        raise SandboxError(f"'{spec.mode}' is not a container tier")
    args = ["run", "-d", "--name", spec.container, "--hostname", spec.hostname]
    if spec.mode == "gvisor":
        args += ["--runtime", spec.runtime]
    args += ["--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--pids-limit", "2048", "--memory", "8g", "--cpus", str(spec.cpus),
             "--user", spec.user]
    if spec.engine == "podman":
        args += ["--userns=keep-id"]          # rootless Podman: keep the host user's ownership of the workspace
    args += ["-v", f"{spec.workspace}:/workspace", "-w", "/workspace"]
    for label in spec.labels:
        args += ["--label", label]
    if spec.route == "none":
        args += ["--network", "none"]
    elif spec.route == "direct":
        if not spec.network:
            raise SandboxError("a direct route needs a network")
        args += ["--network", spec.network]
    elif spec.route == "proxy":
        # A proxied sandbox must come up with everything in place or not at all: the internal network, the fixed
        # address the proxy identifies it by, no resolver of its own, and the proxy variables.
        if not (spec.network and spec.ip and spec.dns and spec.resolv_conf and spec.env):
            raise SandboxError("a proxied route needs a network, an address, a resolver setting and the proxy environment")
        args += ["--network", spec.network, "--ip", spec.ip]
    else:
        raise SandboxError(f"unknown network route '{spec.route}'")
    if spec.route != "none":
        for server in spec.dns:
            args += ["--dns", server]
        if spec.resolv_conf:
            args += ["-v", f"{spec.resolv_conf}:/etc/resolv.conf:ro"]
        for item in spec.env:
            args += ["-e", item]
    if spec.image != spec.default_image:
        args += ["-e", "HOME=/workspace/.home"]
    return args + [spec.image, "sleep", "infinity"]


def bwrap_args(bwrap: str, workspace: Path | str, workdir: str = "/workspace",
               exists: Callable[[str], bool] = os.path.exists) -> list[str]:
    """The bubblewrap command line up to (not including) the command to run.

    Every namespace is unshared, the network included, so there is no network at all. System directories are
    read-only; /tmp and /home are empty in-memory filesystems (the user's home directory is not visible); the
    thread workspace is the only thing on disk the command can write.
    """
    args = [bwrap, "--die-with-parent", "--unshare-all", "--new-session"]
    for directory in SYSTEM_DIRS:
        if exists(directory):
            args += ["--ro-bind", directory, directory]
    return args + ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/home",
                   "--bind", str(workspace), "/workspace", "--chdir", workdir,
                   "--setenv", "HOME", "/workspace/.home"]


def timeout_argv(timeout: int, shell: str, command: str) -> list[str]:
    # `timeout` runs inside the sandbox so that the whole process tree is killed there, not just our client.
    return ["timeout", "--signal=TERM", "--kill-after=10", str(timeout), shell, "-c", command]


def background_script(workdir: str, command: str, log: str, detach: bool) -> str:
    start = f"mkdir -p /workspace/.wardroom/jobs && cd {shlex.quote(workdir)} && "
    if detach:
        return start + f"nohup sh -c {shlex.quote(command)} > /workspace/{log} 2>&1 & echo $!"
    return start + f"exec nohup sh -c {shlex.quote(command)} > /workspace/{log} 2>&1"


# ====================================================================== backends

class ContainerBackend:
    def __init__(self, engine: Engine):
        self.engine = engine

    async def state(self, row: dict) -> str:
        rc, out, _ = await self.engine.run("inspect", "-f", "{{.State.Running}}", row["container"], timeout=20)
        if rc != 0:
            return "missing"
        return "running" if out.strip() == "true" else "stopped"

    async def start(self, row: dict) -> bool:
        rc, _, _ = await self.engine.run("start", row["container"], timeout=90)
        return rc == 0

    def exec_argv(self, row: dict, command: str, timeout: int, workdir: str, shell: str) -> tuple[list[str], dict | None]:
        return [self.engine.binary, "exec", "-w", workdir, row["container"], *timeout_argv(timeout, shell, command)], None

    async def exec_background(self, row: dict, command: str, workdir: str) -> dict:
        job = secrets.token_hex(4)
        log = f".wardroom/jobs/{job}.log"
        rc, out, err = await self.engine.run("exec", row["container"], "sh", "-c",
                                             background_script(workdir, command, log, detach=True), timeout=30)
        if rc != 0:
            raise SandboxError(f"could not start background job: {err.strip()[-500:]}")
        return {"job": job, "pid": out.strip(), "log_path": log}

    async def stop(self, row: dict) -> None:
        await self.engine.run("stop", "-t", "3", row["container"], timeout=60)

    async def remove(self, row: dict) -> None:
        await self.engine.run("rm", "-f", row["container"], timeout=60)


class ProcessBackend:
    """No container: a sandbox in this tier is a record plus the workspace, and each command gets its own
    bubblewrap sandbox. Background jobs are bwrap processes we hold on to, so that stop and destroy can kill
    them; `--die-with-parent` ends them if the core itself goes away."""

    def __init__(self, bwrap: str, cfg: "Config"):
        self.bwrap, self.cfg = bwrap, cfg
        self.jobs: dict[str, list] = {}

    def _workspace(self, row: dict) -> Path:
        workspace = self.cfg.workspace(row["thread_id"])
        (workspace / ".home").mkdir(parents=True, exist_ok=True)
        return workspace

    async def state(self, row: dict) -> str:
        return "running" if row["status"] == "running" else "stopped"

    async def start(self, row: dict) -> bool:
        return True

    def exec_argv(self, row: dict, command: str, timeout: int, workdir: str, shell: str) -> tuple[list[str], dict | None]:
        shell = "bash" if os.path.exists("/bin/bash") or os.path.exists("/usr/bin/bash") else "sh"
        return bwrap_args(self.bwrap, self._workspace(row), workdir) + timeout_argv(timeout, shell, command), dict(BWRAP_ENV)

    async def exec_background(self, row: dict, command: str, workdir: str) -> dict:
        job = secrets.token_hex(4)
        log = f".wardroom/jobs/{job}.log"
        argv = bwrap_args(self.bwrap, self._workspace(row)) + ["sh", "-c", background_script(workdir, command, log, detach=False)]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL, env=dict(BWRAP_ENV))
        except (OSError, NotImplementedError, ValueError) as e:
            raise SandboxError(f"could not start background job: {e}") from e
        jobs = self.jobs.setdefault(row["id"], [])
        jobs.append(proc)

        async def reap() -> None:
            await proc.wait()
            if proc in jobs:
                jobs.remove(proc)

        asyncio.ensure_future(reap())
        return {"job": job, "pid": str(proc.pid), "log_path": log, "note": PROCESS_JOB_NOTE}

    async def stop(self, row: dict) -> None:
        for proc in self.jobs.pop(row["id"], []):
            kill(proc)          # killing bwrap takes the whole namespace, and every process in it, with it

    async def remove(self, row: dict) -> None:
        await self.stop(row)


class NullBackend:
    """Tier `off`, and the stand-in for a row whose tier this machine can no longer drive."""

    def __init__(self, reason: str):
        self.reason = reason

    async def state(self, row: dict) -> str:
        return "missing"

    async def start(self, row: dict) -> bool:
        return False

    def exec_argv(self, row: dict, command: str, timeout: int, workdir: str, shell: str) -> tuple[list[str], dict | None]:
        raise SandboxError(self.reason)

    async def exec_background(self, row: dict, command: str, workdir: str) -> dict:
        raise SandboxError(self.reason)

    async def stop(self, row: dict) -> None:
        return None

    async def remove(self, row: dict) -> None:
        return None
