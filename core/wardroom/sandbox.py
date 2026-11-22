"""Sandboxed execution environments.

A sandbox is a long-lived container, one or more per thread, started under gVisor (`--runtime=runsc`): the
container's syscalls are served by gVisor's user-space kernel instead of the host kernel. On top of that each
container runs unprivileged, with every capability dropped, no-new-privileges, resource limits, and a network
that can reach the internet but not this host, its neighbours, or the LAN (see ops/firewall.sh).

The runtime is a config value. A microVM runtime registered with Docker (Kata Containers with Firecracker or
Cloud Hypervisor) is a drop-in replacement: set WARDROOM_SANDBOX_RUNTIME=kata-fc. Nothing else here changes.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import shlex
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .db import dumps, new_id, now, parse_ts

if TYPE_CHECKING:
    from .app import App

OUTPUT_KEEP = 400_000        # characters of command output kept in memory (head + tail)
RESULT_LIMIT = 24_000        # characters returned to the model
IDLE_STOP_SECONDS = 2 * 3600


class SandboxError(Exception):
    pass


def clip(text: str, limit: int = RESULT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    head, tail = limit // 3, limit - limit // 3
    return f"{text[:head]}\n\n… [{len(text) - limit} characters omitted] …\n\n{text[-tail:]}"


class Sandboxes:
    def __init__(self, app: "App"):
        self.app = app
        self.cfg = app.cfg
        self._probe: tuple[float, dict] | None = None
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------ docker plumbing
    async def _docker(self, *args: str, timeout: float = 120) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                self.cfg.docker, *args, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except (FileNotFoundError, PermissionError, NotImplementedError) as e:
            return 127, "", f"cannot run docker: {e}"
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return 124, "", f"docker {args[0]} timed out after {timeout}s"
        return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    async def probe(self, force: bool = False) -> dict:
        if self._probe and not force and time.monotonic() - self._probe[0] < 60:
            return self._probe[1]
        info = {"available": False, "runtime": self.cfg.sandbox_runtime, "image": self.cfg.sandbox_image, "detail": ""}
        rc, out, err = await self._docker("info", "--format", "{{json .Runtimes}}", timeout=15)
        if rc != 0:
            info["detail"] = (err.strip() or "docker is not available").splitlines()[-1] + \
                " Run ops/provision.sh to install Docker and gVisor."
        elif self.cfg.sandbox_runtime not in out:
            info["detail"] = f"Docker is running but the '{self.cfg.sandbox_runtime}' runtime is not registered. Run ops/provision.sh."
        else:
            rc, _, _ = await self._docker("image", "inspect", self.cfg.sandbox_image, "--format", "{{.Id}}", timeout=15)
            if rc != 0:
                info["detail"] = f"Sandbox image {self.cfg.sandbox_image} is missing. Run ops/provision.sh to build it."
            else:
                info["available"] = True
                info["detail"] = f"Docker with {self.cfg.sandbox_runtime}; image {self.cfg.sandbox_image}"
        self._probe = (time.monotonic(), info)
        return info

    # ------------------------------------------------------------------ records
    @staticmethod
    def obj(row: dict) -> dict:
        return {"id": row["id"], "thread_id": row["thread_id"], "name": row["name"], "image": row["image"],
                "runtime": row["runtime"], "network": row["network"], "status": row["status"],
                "created_by": row["created_by"], "created_at": row["created_at"], "last_used_at": row["last_used_at"],
                "previews": json.loads(row["previews"])}

    def row(self, sandbox_id: str) -> dict:
        row = self.app.db.one("SELECT * FROM sandboxes WHERE id=?", sandbox_id)
        if not row:
            raise SandboxError(f"sandbox {sandbox_id} not found")
        return row

    def _set(self, sandbox_id: str, **fields) -> dict:
        self.app.db.update("sandboxes", sandbox_id, **fields)
        row = self.row(sandbox_id)
        self.app.events.emit("sandbox.updated", {"sandbox": self.obj(row)}, row["thread_id"])
        return row

    def list(self, thread_id: str) -> list[dict]:
        return self.app.db.all("SELECT * FROM sandboxes WHERE thread_id=? AND status != 'destroyed' ORDER BY created_at", thread_id)

    # ------------------------------------------------------------------ lifecycle
    async def ensure(self, thread_id: str, name: str = "main", created_by: str | None = None,
                     image: str | None = None, network: str = "egress") -> dict:
        """Return a running sandbox with this name for the thread, creating or restarting it as needed."""
        if not name.replace("-", "").replace("_", "").isalnum() or len(name) > 40:
            raise SandboxError("sandbox name must be 1-40 characters of letters, digits, '-' or '_'")
        lock = self._locks.setdefault(f"{thread_id}/{name}", asyncio.Lock())
        async with lock:
            row = self.app.db.one("SELECT * FROM sandboxes WHERE thread_id=? AND name=? AND status != 'destroyed'",
                                  thread_id, name)
            if row:
                rc, out, _ = await self._docker("inspect", "-f", "{{.State.Running}}", row["container"], timeout=20)
                if rc == 0 and out.strip() == "true":
                    return row if row["status"] == "running" else self._set(row["id"], status="running")
                if rc == 0:
                    rc, _, err = await self._docker("start", row["container"], timeout=90)
                    if rc == 0:
                        return self._set(row["id"], status="running", last_used_at=now())
                # The container is gone (docker restart, manual cleanup): recreate it over the same workspace.
                self._set(row["id"], status="destroyed")
                image, network = image or row["image"], row["network"]
            return await self._create(thread_id, name, created_by, image or self.cfg.sandbox_image, network)

    async def _create(self, thread_id: str, name: str, created_by: str | None, image: str, network: str) -> dict:
        info = await self.probe()
        if not info["available"]:
            raise SandboxError(f"Sandbox runtime unavailable: {info['detail']}")
        if network not in ("egress", "none"):
            raise SandboxError("network must be 'egress' or 'none'")
        workspace = self.cfg.workspace(thread_id)
        workspace.mkdir(parents=True, exist_ok=True)
        sid = new_id("sb")
        container = f"wardroom-sbx-{sid[3:]}"
        ts = now()
        self.app.db.insert("sandboxes", {"id": sid, "thread_id": thread_id, "name": name, "image": image,
                                         "runtime": self.cfg.sandbox_runtime, "network": network, "status": "creating",
                                         "container": container, "created_by": created_by, "created_at": ts,
                                         "last_used_at": ts})
        self.app.events.emit("sandbox.updated", {"sandbox": self.obj(self.row(sid))}, thread_id)
        uid = str(self.cfg.sandbox_uid)
        args = ["run", "-d", "--name", container, "--hostname", f"sbx-{name}"[:60],
                "--runtime", self.cfg.sandbox_runtime,
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--pids-limit", "2048", "--memory", "8g", "--cpus", "4",
                "--user", f"{uid}:{uid}",
                "-v", f"{workspace}:/workspace", "-w", "/workspace",
                "--label", f"wardroom.thread={thread_id}", "--label", f"wardroom.sandbox={sid}"]
        if network == "none":
            args += ["--network", "none"]
        else:
            # Docker points containers on user-defined networks at its embedded DNS (127.0.0.11), which gVisor's
            # network stack cannot reach, and `--dns` only changes what that resolver forwards to. Mounting a
            # real resolv.conf is what actually gives the sandbox name resolution.
            args += ["--network", self.cfg.sandbox_network, "-v", f"{self._resolv_conf()}:/etc/resolv.conf:ro"]
        if image != self.cfg.sandbox_image:
            args += ["-e", "HOME=/workspace/.home"]
        args += [image, "sleep", "infinity"]
        rc, _, err = await self._docker(*args, timeout=300)
        if rc != 0:
            self._set(sid, status="error")
            raise SandboxError(f"could not start sandbox: {err.strip()[-800:]}")
        return self._set(sid, status="running")

    def _resolv_conf(self) -> Path:
        servers = [s.strip() for s in os.environ.get("WARDROOM_SANDBOX_DNS", "1.1.1.1,8.8.8.8").split(",") if s.strip()]
        text = "".join(f"nameserver {s}\n" for s in servers) + "options timeout:2 attempts:2\n"
        path = self.cfg.home / "resolv.conf"
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8", newline="\n")
            path.chmod(0o644)
        return path

    async def stop(self, sandbox_id: str) -> dict:
        row = self.row(sandbox_id)
        await self._docker("stop", "-t", "3", row["container"], timeout=60)
        return self._set(sandbox_id, status="stopped")

    async def destroy(self, sandbox_id: str) -> dict:
        row = self.row(sandbox_id)
        await self._docker("rm", "-f", row["container"], timeout=60)
        for p in json.loads(row["previews"]):
            await self.app.stoa.delete_preview(p.get("id", ""))
        return self._set(sandbox_id, status="destroyed", previews="[]")

    async def destroy_thread(self, thread_id: str) -> None:
        for row in self.list(thread_id):
            try:
                await self.destroy(row["id"])
            except Exception:
                pass

    async def reap_idle(self) -> None:
        cutoff = time.time() - IDLE_STOP_SECONDS
        for row in self.app.db.all("SELECT * FROM sandboxes WHERE status='running'"):
            if parse_ts(row["last_used_at"]).timestamp() < cutoff:
                await self.stop(row["id"])

    # ------------------------------------------------------------------ execution
    @staticmethod
    def _workdir(workdir: str | None) -> str:
        if not workdir:
            return "/workspace"
        return workdir if workdir.startswith("/") else "/workspace/" + workdir.lstrip("./")

    async def exec(self, row: dict, command: str, timeout: int = 180, workdir: str | None = None,
                   agent_id: str | None = None) -> dict:
        """Run a shell command to completion, streaming combined output to the live view."""
        timeout = max(1, min(int(timeout), 3600))
        exec_id = secrets.token_hex(4)
        shell = "bash" if row["image"] == self.cfg.sandbox_image else "sh"
        # `timeout` runs inside the container so the whole process tree is killed there, not just our client.
        args = ["exec", "-w", self._workdir(workdir), row["container"],
                "timeout", "--signal=TERM", "--kill-after=10", str(timeout), shell, "-c", command]
        emit = self.app.events.emit
        emit("sandbox.output", {"sandbox_id": row["id"], "exec_id": exec_id, "agent_id": agent_id,
                                "command": command, "text": ""}, row["thread_id"], agent_id)
        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                self.cfg.docker, *args, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        except (FileNotFoundError, PermissionError, NotImplementedError) as e:
            raise SandboxError(f"cannot run docker: {e}") from e
        head, tail, total = "", "", 0

        async def pump() -> None:
            nonlocal head, tail, total
            assert proc.stdout
            while chunk := await proc.stdout.read(8192):
                text = chunk.decode("utf-8", "replace")
                total += len(text)
                if len(head) < OUTPUT_KEEP // 2:
                    head += text
                else:
                    tail = (tail + text)[-OUTPUT_KEEP // 2:]
                emit("sandbox.output", {"sandbox_id": row["id"], "exec_id": exec_id, "agent_id": agent_id,
                                        "text": text}, row["thread_id"], agent_id)

        try:
            await asyncio.wait_for(pump(), timeout + 30)
            rc = await asyncio.wait_for(proc.wait(), 30)
        except asyncio.TimeoutError:
            proc.kill()
            rc = 124
        except asyncio.CancelledError:
            proc.kill()
            raise
        output = head if not tail else f"{head}\n… [{total - len(head) - len(tail)} characters omitted] …\n{tail}"
        emit("sandbox.output", {"sandbox_id": row["id"], "exec_id": exec_id, "agent_id": agent_id, "text": "",
                                "done": True, "exit_code": rc}, row["thread_id"], agent_id)
        self._set(row["id"], last_used_at=now())
        return {"exit_code": rc, "timed_out": rc in (124, 137), "output": output,
                "duration_s": round(time.monotonic() - started, 2)}

    async def exec_background(self, row: dict, command: str, workdir: str | None = None) -> dict:
        """Start a long-running process (a dev server, a training run) and return immediately."""
        job = secrets.token_hex(4)
        log = f".wardroom/jobs/{job}.log"
        script = (f"mkdir -p /workspace/.wardroom/jobs && cd {shlex.quote(self._workdir(workdir))} && "
                  f"nohup sh -c {shlex.quote(command)} > /workspace/{log} 2>&1 & echo $!")
        rc, out, err = await self._docker("exec", row["container"], "sh", "-c", script, timeout=30)
        if rc != 0:
            raise SandboxError(f"could not start background job: {err.strip()[-500:]}")
        self._set(row["id"], last_used_at=now())
        return {"job": job, "pid": out.strip(), "log_path": log}

    async def expose(self, row: dict, port: int) -> str:
        if row["network"] == "none":
            raise SandboxError("this sandbox has no network; create one with network='egress' to expose a port")
        previews = json.loads(row["previews"])
        for p in previews:
            if p["port"] == port:
                return p["url"]
        result = await self.app.stoa.create_preview(row["container"], port, f"{row['name']}:{port}")
        previews.append({"port": port, "url": result["url"], "id": result["id"]})
        self._set(row["id"], previews=dumps(previews))
        return result["url"]


def confine(root: Path, relative: str) -> Path:
    """Resolve a workspace-relative path and refuse anything that escapes the workspace (.., absolute, symlinks)."""
    rel = (relative or ".").replace("\\", "/")
    if rel.startswith("/workspace"):
        rel = rel[len("/workspace"):]
    rel = rel.lstrip("/")
    root = root.resolve()
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise SandboxError(f"path escapes the workspace: {relative}")
    return target
