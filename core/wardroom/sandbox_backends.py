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
import re
import secrets
import shlex
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .procenv import child_env

if TYPE_CHECKING:
    from .config import Config

CONTAINER_MODES = ("gvisor", "container")
SYSTEM_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc")
# A read-only sandbox (the one review roles run in) mounts the workspace read-only and gets this path to write in:
# an in-memory filesystem in a container, a directory of its own in the process tier.
SCRATCH = "/scratch"
SCRATCH_TMPFS = f"{SCRATCH}:rw,exec,nosuid,nodev,size=2g,mode=1777"
# The whole environment of a command in the process tier. The service's own environment (which may hold API
# credentials) is never passed through.
BWRAP_ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/workspace/.home",
             "LANG": "C.UTF-8", "TERM": "dumb"}
PROCESS_JOB_LIFETIME = ("On this machine each command runs in its own process "
                        "namespace, so the job cannot be signalled from another command: it runs until it exits or "
                        "until the sandbox is destroyed with sandbox_destroy.")
PROCESS_JOB_NOTE = "Started. Read the log with fs_read. " + PROCESS_JOB_LIFETIME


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
            # With the environment the service was started with: variables the user set in Settings (which may be
            # credentials, or a proxy that Podman would copy into every container) are not handed to the engine.
            proc = await asyncio.create_subprocess_exec(
                self.binary, *args, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=child_env())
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
    read_only: bool = False           # mount the workspace read-only and give the sandbox /scratch to write in


IMAGE = re.compile(r"[a-z0-9][A-Za-z0-9._/:@-]{0,254}")


def check_image(image: str) -> str:
    """An image reference, and nothing the engine's command line could take for an option."""
    if not IMAGE.fullmatch(image or ""):
        raise SandboxError("that is not a container image name, such as python:3.13 or ghcr.io/owner/name:tag")
    return image


def run_args(spec: RunSpec) -> list[str]:
    """Arguments (after the engine binary) that start a sandbox container."""
    check_image(spec.image)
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
    if spec.read_only:
        # Nothing run here can change the work: the workspace is mounted read-only, and the only place to write is
        # the sandbox's own in-memory /scratch.
        args += ["-v", f"{spec.workspace}:/workspace:ro", "-w", "/workspace", "--tmpfs", SCRATCH_TMPFS]
    else:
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
        args += ["-e", f"HOME={SCRATCH}" if spec.read_only else "HOME=/workspace/.home"]
    return args + [spec.image, "sleep", "infinity"]


def bwrap_args(bwrap: str, workspace: Path | str, workdir: str = "/workspace",
               exists: Callable[[str], bool] = os.path.exists, scratch: Path | str | None = None) -> list[str]:
    """The bubblewrap command line up to (not including) the command to run.

    Every namespace is unshared, the network included, so there is no network at all. System directories are
    read-only; /tmp and /home are empty in-memory filesystems (the user's home directory is not visible); the
    thread workspace is the only thing on disk the command can write.

    With `scratch` (a host directory belonging to one sandbox) the sandbox is a read-only one: the workspace is
    bound read-only as well, and that directory, at /scratch, is the only thing on disk the command can write.
    """
    args = [bwrap, "--die-with-parent", "--unshare-all", "--new-session"]
    for directory in SYSTEM_DIRS:
        if exists(directory):
            args += ["--ro-bind", directory, directory]
    args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/home"]
    if scratch is None:
        return args + ["--bind", str(workspace), "/workspace", "--chdir", workdir, "--setenv", "HOME", "/workspace/.home"]
    return args + ["--ro-bind", str(workspace), "/workspace", "--bind", str(scratch), SCRATCH,
                   "--chdir", workdir, "--setenv", "HOME", SCRATCH]


def timeout_argv(timeout: int, shell: str, command: str) -> list[str]:
    # `timeout` runs inside the sandbox so that the whole process tree is killed there, not just our client.
    return ["timeout", "--signal=TERM", "--kill-after=10", str(timeout), shell, "-c", command]


def background_script(workdir: str, command: str, log: str, detach: bool, base: str = "/workspace") -> str:
    """`base` is where the job's log goes: the workspace, or /scratch in a sandbox that cannot write the workspace."""
    start = f"mkdir -p {base}/.wardroom/jobs && cd {shlex.quote(workdir)} && "
    # An outer shell records the exit code next to the log, whatever the command itself does with its own shell, and
    # passes a `kill` on to the command.
    run = f"nohup sh -c 'sh -c \"$1\" & p=$!; trap \"kill $p\" TERM INT; wait $p; c=$?; echo $c > \"$2\"; exit $c' job {shlex.quote(command)} {base}/{log}.exit > {base}/{log} 2>&1"
    return start + (f"{run} & echo $!" if detach else f"exec {run}")


def job_probe(log: str, pid: str) -> str:
    """Prints `done <code>`, `running` or `lost`, then the end of the log. The exit file is read again after the
    process is found gone: it is written last, so a job can end between the two looks."""
    q = shlex.quote
    seen = f"[ -s {q(log)}.exit ] && echo done $(cat {q(log)}.exit)"
    return f"{{ {seen}; }} || {{ kill -0 {int(pid)} 2>/dev/null && echo running; }} || {{ {seen}; }} || echo lost; tail -c 3000 {q(log)} 2>/dev/null"


def parse_job(out: str) -> tuple[str, int | None, str]:
    first, _, tail = out.partition("\n")
    words = first.split()
    if words[:1] == ["done"]:
        code = words[1] if len(words) > 1 else ""
        return "done", int(code) if code.lstrip("-").isdigit() and len(code) < 8 else None, tail
    return (words[0], None, tail) if words and words[0] in ("running", "lost") else ("unknown", None, "")


def read_only(row: dict) -> bool:
    """Whether a sandbox row is a read-only one (the workspace cannot be changed from inside it)."""
    return bool(row.get("ro"))


def job_paths(row: dict, job: str) -> tuple[str, str, dict]:
    """Where a background job's log goes: (base directory in the sandbox, log path under it, what to tell the agent)."""
    log = f".wardroom/jobs/{job}.log"
    if not read_only(row):
        return "/workspace", log, {"log_path": log}
    return SCRATCH, log, {"log_path": f"{SCRATCH}/{log}",
                          "note": "Started. The workspace is read-only in this sandbox, so the log is in its scratch "
                                  f"space: read it with sandbox_exec (`cat {SCRATCH}/{log}`), not fs_read."}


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
        base, log, told = job_paths(row, job)
        rc, out, err = await self.engine.run("exec", row["container"], "sh", "-c",
                                             background_script(workdir, command, log, detach=True, base=base), timeout=30)
        if rc != 0:
            raise SandboxError(f"could not start background job: {err.strip()[-500:]}")
        return {"job": job, "pid": out.strip(), **told}

    async def job_state(self, row: dict, job: dict) -> tuple[str, int | None, str]:
        log = job["log_path"] if job["log_path"].startswith("/") else f"/workspace/{job['log_path']}"
        rc, out, _ = await self.engine.run("exec", row["container"], "sh", "-c", job_probe(log, job["pid"]), timeout=20)
        return parse_job(out) if rc == 0 or out else ("unknown", None, "")

    async def stop(self, row: dict) -> None:
        await self.engine.run("stop", "-t", "3", row["container"], timeout=60)

    async def remove(self, row: dict) -> bool:
        rc, _, err = await self.engine.run("rm", "-f", row["container"], timeout=60)
        return rc == 0 or "no such container" in err.lower()


class ProcessBackend:
    """No container: a sandbox in this tier is a record plus the workspace, and each command gets its own
    bubblewrap sandbox. Background jobs are bwrap processes we hold on to, so that stop and destroy can kill
    them; `--die-with-parent` ends them if the core itself goes away."""

    def __init__(self, bwrap: str, cfg: "Config"):
        self.bwrap, self.cfg = bwrap, cfg
        self.jobs: dict[str, list] = {}
        self.by_job: dict[str, object] = {}

    def _workspace(self, row: dict) -> Path:
        workspace = self.cfg.workspace(row["thread_id"])
        if read_only(row):
            workspace.mkdir(parents=True, exist_ok=True)      # nothing is created inside it on a reviewer's behalf
        else:
            (workspace / ".home").mkdir(parents=True, exist_ok=True)
        return workspace

    def scratch(self, row: dict) -> Path | None:
        """The host directory a read-only sandbox may write, at /scratch; None for an ordinary sandbox. It is
        beside the thread's workspace, never inside it, and goes when the sandbox is destroyed."""
        if not read_only(row):
            return None
        path = self.cfg.threads_dir / row["thread_id"] / "scratch" / row["id"]
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _env(self, row: dict) -> dict:
        return {**BWRAP_ENV, "HOME": SCRATCH} if read_only(row) else dict(BWRAP_ENV)

    async def state(self, row: dict) -> str:
        return "running" if row["status"] == "running" else "stopped"

    async def start(self, row: dict) -> bool:
        return True

    def exec_argv(self, row: dict, command: str, timeout: int, workdir: str, shell: str) -> tuple[list[str], dict | None]:
        shell = "bash" if os.path.exists("/bin/bash") or os.path.exists("/usr/bin/bash") else "sh"
        return (bwrap_args(self.bwrap, self._workspace(row), workdir, scratch=self.scratch(row))
                + timeout_argv(timeout, shell, command), self._env(row))

    async def exec_background(self, row: dict, command: str, workdir: str) -> dict:
        job = secrets.token_hex(4)
        base, log, told = job_paths(row, job)
        argv = bwrap_args(self.bwrap, self._workspace(row), scratch=self.scratch(row)) + [
            "sh", "-c", background_script(workdir, command, log, detach=False, base=base)]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL, env=self._env(row))
        except (OSError, NotImplementedError, ValueError) as e:
            raise SandboxError(f"could not start background job: {e}") from e
        jobs = self.jobs.setdefault(row["id"], [])
        jobs.append(proc)
        self.by_job[job] = proc

        async def reap() -> None:
            await proc.wait()
            if proc in jobs:
                jobs.remove(proc)

        asyncio.ensure_future(reap())
        note = f"{told['note']} {PROCESS_JOB_LIFETIME}" if "note" in told else PROCESS_JOB_NOTE
        return {"job": job, "pid": str(proc.pid), **told, "note": note}

    async def job_state(self, row: dict, job: dict) -> tuple[str, int | None, str]:
        proc = self.by_job.get(job["id"])
        if proc is None:
            return "lost", None, "Wardroom restarted, and in this sandbox tier background jobs end with it"
        tail = ""
        try:       # read inside the sandbox's own view, so that a link left in place of the log leads nowhere
            argv, env = self.exec_argv(row, f"tail -c 3000 {shlex.quote(job['log_path'])}", 10, "/workspace", "sh")
            p = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.DEVNULL, env=env)
            tail = (await asyncio.wait_for(p.communicate(), 15))[0].decode("utf-8", "replace")
        except (OSError, asyncio.TimeoutError):
            pass
        if proc.returncode is None:
            return "running", None, tail
        self.by_job.pop(job["id"], None)
        return "done", proc.returncode, tail

    async def stop(self, row: dict) -> None:
        for proc in self.jobs.pop(row["id"], []):
            kill(proc)          # killing bwrap takes the whole namespace, and every process in it, with it

    async def remove(self, row: dict) -> None:
        await self.stop(row)
        if read_only(row):
            shutil.rmtree(self.cfg.threads_dir / row["thread_id"] / "scratch" / row["id"], ignore_errors=True)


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

    async def job_state(self, row: dict, job: dict) -> tuple[str, int | None, str]:
        return "unknown", None, ""

    async def stop(self, row: dict) -> None:
        return None

    async def remove(self, row: dict) -> None:
        return None
