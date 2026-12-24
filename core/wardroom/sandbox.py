"""Sandboxed execution environments.

A sandbox is where agents run code: one or more per thread, with the thread workspace at /workspace. How it is
isolated depends on what the machine offers (`sandbox_detect`): a container under gVisor, an ordinary container,
a bubblewrap process sandbox, or nothing at all. The tier in force is always reported as it is (`probe()`), and
there is no mode that runs agent code directly on the host.

What a sandbox can reach on the network is the user's egress policy (`egress`). A container sandbox is wired in
one of three ways, recorded on its row: `none` (no network), `direct` (the firewalled bridge of a provisioned
Linux host, public internet only) or `proxy` (an internal network whose only exit is Wardroom's allowlist proxy).
When the tier or the route that the policy calls for changes, `ensure()` replaces the sandbox; the workspace is
not touched. If the proxy route cannot be set up the sandbox is not created: it never falls back to `direct`.

This module owns the records and the lifecycle; the mechanics of each tier live in `sandbox_backends`.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from . import basic
from .db import EVERYONE, dumps, new_id, now, parse_ts
from .egress import INT_NETWORK, PROXY_IP, Egress, proxy_env
from .procenv import child_env
from .sandbox_backends import (check_image, CONTAINER_MODES, ContainerBackend, Engine, NullBackend, ProcessBackend, RunSpec,
                               SandboxError, container_user, host_path, kill, read_only as row_read_only, run_args)
from .sandbox_detect import Detection, detect, no_sandbox, report

if TYPE_CHECKING:
    from .app import App

OUTPUT_KEEP = 400_000        # characters of command output kept in memory (head + tail)
RESULT_LIMIT = 24_000        # characters returned to the model
IDLE_STOP_SECONDS = 2 * 3600
REVIEW_IDLE_SECONDS = 600     # how long the sandbox of a reviewer that is not at work is kept
# Every agent of a review role has a sandbox of its own, and so has every run of the system's checks, so that nothing one
# of them leaves in /scratch or running can reach the verdict of another. Whatever asks for a sandbox with one of these names gets a
# read-only one: the thread workspace mounted read-only, and /scratch to write in.
REVIEW_SANDBOX = "review"


def review_sandbox(owner: str) -> str:
    """The name of the sandbox of one reviewer, by its agent id, or of one run of the checks."""
    return f"{REVIEW_SANDBOX}-{owner}"


def is_review_sandbox(name: str) -> bool:
    return name == REVIEW_SANDBOX or name.startswith(f"{REVIEW_SANDBOX}-")


def clip(text: str, limit: int = RESULT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    head, tail = limit // 3, limit - limit // 3
    return f"{text[:head]}\n\n… [{len(text) - limit} characters omitted] …\n\n{text[-tail:]}"


class Sandboxes:
    def __init__(self, app: "App"):
        self.app = app
        self.cfg = app.cfg
        self._probe: tuple[float, Detection] | None = None
        self._probe_lock = asyncio.Lock()
        self._locks: dict[str, asyncio.Lock] = {}
        self._busy: dict[str, int] = {}       # sandbox -> commands it is running to completion now
        self._process: ProcessBackend | None = None
        self._basic: tuple[basic.Ready, object] | None = None
        self.egress = Egress(app, self)

    # ------------------------------------------------------------------ what this machine offers
    async def detection(self, force: bool = False) -> Detection:
        """The isolation tier in force, cached for a minute (ten seconds while nothing works). Never raises."""
        async with self._probe_lock:
            if self._probe and not force:
                if time.monotonic() - self._probe[0] < (60 if self._probe[1].available else 10):
                    return self._probe[1]
            while True:
                wanted = self.basic_on()
                try:
                    d = await detect(self.cfg, basic_on=wanted)
                except Exception as e:
                    self.app.log.exception("sandbox probe failed")
                    d = no_sandbox(self.cfg.sandbox_mode, "linux", f"The sandbox probe failed ({e.__class__.__name__}: {e}).", "")
                if wanted == self.basic_on():
                    break                    # else it was turned on or off meanwhile, and what was found is about before
            if self.app.store.shared and d.mode in ("process", "basic"):       # there, commands can read what the service can under /etc
                d = no_sandbox(self.cfg.sandbox_mode, "linux", "A shared install runs code in containers only, and there is no container engine here.",
                               "Install Docker or Podman.")
            self._probe = (time.monotonic(), d)
            try:
                self.egress.write_policy()       # the platform default (public or allowlist) depends on the probe
            except Exception:
                self.app.log.exception("could not write the egress policy")
            return d

    def basic_on(self) -> bool:
        """Whether the person whose machine this is has turned on basic protection. Never where several people share an install."""
        return not self.app.store.shared and self.app.db.get_setting(basic.SETTING, False) is True

    def turn_basic(self, on) -> None:
        """PATCH /api/settings {sandbox: {basic: true | false}}."""
        if not isinstance(on, bool):
            raise ValueError("'basic' must be true or false")
        if on and self.app.store.shared:
            raise ValueError("an install that several people share runs code in containers only")
        if on == self.basic_on():
            return
        self.app.db.set_setting(basic.SETTING, on)
        self._probe = None                    # looked at again before anything else runs
        self.app.events.emit("settings.changed", {}, to=EVERYONE)
        if not on and self._basic:
            asyncio.get_running_loop().create_task(self.reconcile())
        for t in self.app.db.all("SELECT lead_agent_id FROM threads WHERE archived=0"):
            if self.app.db.val("SELECT COUNT(*) FROM transcript WHERE agent_id=?", t["lead_agent_id"]):
                self.app.store.add_system_note(t["lead_agent_id"], f"Operator update: the user turned basic protection {'on' if on else 'off'}, so "
                                               + ("code can now be run on this machine if it passes its check. `sandbox_exec` says how." if on else "code may no longer run on this machine."))

    def cached(self) -> Detection | None:
        return self._probe[1] if self._probe else None

    async def start(self) -> None:
        """Probe once before the first agent turn, so that agents are told what this machine offers. An engine
        that hangs must not hold up the service: after a while we go on, and the probe is retried on first use."""
        system = basic.SYSTEMS.get(sys.platform)
        if system and system.clean:
            try:                              # before anything new runs, and also if basic protection is off by now
                await asyncio.to_thread(system.clean, self.cfg)
            except Exception:
                self.app.log.exception("could not end what basic protection had left running")
        try:
            await asyncio.wait_for(self.detection(), 25)
        except asyncio.TimeoutError:
            self.app.log.warning("the sandbox probe is slow; starting without its result")

    async def probe(self, force: bool = False) -> dict:
        """The `sandbox` object of GET /api/settings (and of `python -m wardroom.sandbox_probe`)."""
        d = await self.detection(force)
        return report(d, self.cfg.sandbox_image, self.egress.facts(d))

    @staticmethod
    def cannot_run(d: Detection) -> str:
        return (f"This machine cannot run code: no sandbox is available. {d.detail} Do not guess at what the code "
                "would do or report results you have not produced: say in your result that it could not be run "
                "here, and why. File tools, web tools and everything else still work.")

    async def require(self) -> Detection:
        d = await self.detection()
        if not d.available:
            raise SandboxError(self.cannot_run(d))
        return d

    def context_line(self, thread_id: str | None = None) -> str:
        """One line for an agent's session context: the tier, the network policy in force, what is unavailable."""
        d = self.cached()
        if d is None:
            return "Sandbox on this machine: not checked yet; `sandbox_exec` reports whether and how code can run here."
        if not d.available:
            line = (f"Sandbox on this machine: none. Code cannot be run here ({d.detail}), so every sandbox tool returns "
                    "an error; say so in your result instead of guessing at outcomes. File tools, web tools and "
                    "everything else work.")
        elif d.mode == "process":
            line = ("Sandbox on this machine: a bubblewrap process sandbox, not a container. Commands use the programs "
                    "installed on this machine (there is no Wardroom image, so check which tools exist), see the system "
                    "read-only and can write only /workspace. Network: none at all, so installs and downloads from a "
                    "sandbox, sandbox_expose previews and other container images are unavailable.")
        elif d.mode == "basic":
            has = ", ".join(f"{n} {v}".strip() for n, v in d.basic.tools.items())
            shell = "PowerShell, not bash" if d.basic.shell == "powershell" else "sh"
            line = (f"Sandbox on this machine: basic protection, the sandbox of the operating system ({d.basic.runtime}), not a container. Write commands for {shell}. "
                    f"Programs there: {has or 'only those of the system'}. Commands can write only /workspace, and cannot see the user's other files. {d.basic.limits} "
                    "Network: none, so installs and downloads from a sandbox, sandbox_expose previews and container images are unavailable.")
        else:
            kind = d.engine.kind if d.engine else "engine"
            tier = (f"{kind} containers under the {d.runtime} runtime" + (" (gVisor)" if "runsc" in d.runtime else "")
                    if d.mode == "gvisor" else f"ordinary {kind} containers (no gVisor on this machine)")
            line = f"Sandbox on this machine: {tier}, image {self.cfg.sandbox_image}. " + self._network_line(d, thread_id)
        return " ".join(line.split())

    def _network_line(self, d: Detection, thread_id: str | None) -> str:
        facts, s = self.egress.facts(d), self.egress.settings()
        proxied = ("through a proxy that carries HTTP and HTTPS only (proxy variables are set; SSH, raw sockets and "
                   "programs that ignore proxy settings cannot connect)")
        if facts["enforced_by"] == "firewall":
            return "Network: any public internet host; this machine and private networks are blocked."
        if facts["mode"] == "public":
            return f"Network: any public host, {proxied}; this machine and private networks are blocked."
        extra = list(dict.fromkeys(s["allow"] + self.egress.thread_allow(thread_id)))
        parts = (["the common package registries (PyPI, npm, GitHub, crates.io, Go modules)"] if s["use_defaults"] else []) + \
                ([", ".join(extra[:12]) + (f" and {len(extra) - 12} more" if len(extra) > 12 else "")] if extra else [])
        return (f"Network: an allowlist the user controls. Sandboxes reach only {' and '.join(parts) or 'nothing (the list is empty)'}, "
                f"on ports {', '.join(map(str, s['ports']))}, {proxied}. Anything else is refused with a 403 naming the "
                "host; only the user can allow a host, so report which one you needed.")

    # ------------------------------------------------------------------ backends
    def _backend(self, d: Detection):
        if d.mode in CONTAINER_MODES and d.engine:
            return ContainerBackend(d.engine)
        if d.mode == "process" and d.bwrap:
            if self._process is None or self._process.bwrap != d.bwrap:
                jobs = self._process.jobs if self._process else {}
                self._process = ProcessBackend(d.bwrap, self.cfg)
                self._process.jobs = jobs
            return self._process
        if d.mode == "basic" and d.basic:
            if self._basic is None or self._basic[0] != d.basic:
                self._basic = (d.basic, basic.SYSTEMS[d.host].backend(self.cfg, d.basic))
            return self._basic[1]
        return NullBackend(self.cannot_run(d))

    def _backend_for(self, row: dict, d: Detection | None):
        """The backend that can act on an existing sandbox, whatever tier is in force now."""
        mode = self.row_mode(row)
        if mode in CONTAINER_MODES:
            return ContainerBackend(d.engine if d and d.engine else Engine(self.cfg.docker))
        if mode == "process" and self._process is None and d and d.mode == "process":
            self._backend(d)          # a sandbox just created: nothing has asked for its backend yet
        if mode == "process" and self._process:
            return self._process
        if mode == "basic" and (self._basic or d and d.mode == "basic"):
            return self._backend(d) if d and d.mode == "basic" else self._basic[1]
        return NullBackend("this sandbox belongs to a sandbox tier that is not available on this machine any more")

    async def _docker(self, *args: str, timeout: float = 120) -> tuple[int, str, str]:
        d = self.cached()
        return await (d.engine if d and d.engine else Engine(self.cfg.docker)).run(*args, timeout=timeout)

    # ------------------------------------------------------------------ records
    @staticmethod
    def row_mode(row: dict) -> str:
        return row.get("mode") or "gvisor"          # rows from before tiers existed were gVisor containers

    @staticmethod
    def row_route(row: dict) -> str:
        return row.get("egress") or ("none" if row["network"] == "none" else "direct")

    @classmethod
    def obj(cls, row: dict) -> dict:
        return {"id": row["id"], "thread_id": row["thread_id"], "name": row["name"], "image": row["image"],
                "runtime": row["runtime"], "network": row["network"], "status": row["status"],
                "created_by": row["created_by"], "created_at": row["created_at"], "last_used_at": row["last_used_at"],
                "previews": json.loads(row["previews"]), "mode": cls.row_mode(row), "egress": cls.row_route(row),
                "read_only": row_read_only(row)}

    def row(self, sandbox_id: str) -> dict:
        row = self.app.db.one("SELECT * FROM sandboxes WHERE id=?", sandbox_id)
        if not row:
            raise SandboxError(f"sandbox {sandbox_id} not found")
        return row

    def _set(self, sandbox_id: str, **fields) -> dict:
        self.app.db.update("sandboxes", sandbox_id, **fields)
        row = self.row(sandbox_id)
        self.app.events.emit("sandbox.updated", {"sandbox": self.obj(row)}, row["thread_id"])
        if "status" in fields and row.get("egress") == "proxy":
            try:
                self.egress.write_policy()           # the set of sandboxes the proxy should know has changed
            except SandboxError:
                self.app.log.exception("could not write the egress policy")
        return row

    def list(self, thread_id: str) -> list[dict]:
        return self.app.db.all("SELECT * FROM sandboxes WHERE thread_id=? AND status != 'destroyed' ORDER BY created_at", thread_id)

    # ------------------------------------------------------------------ lifecycle
    async def ensure(self, thread_id: str, name: str = "main", created_by: str | None = None,
                     image: str | None = None, network: str = "egress", read_only: bool = False) -> dict:
        """Return a running sandbox with this name for the thread, creating, restarting or replacing it as needed.
        `read_only` asks for one that cannot change the workspace. The names reserved for reviewers always get one,
        and a sandbox of the other kind found under a name is replaced, never reused."""
        read_only = read_only or is_review_sandbox(name)
        if not name.replace("-", "").replace("_", "").isalnum() or len(name) > 40:
            raise SandboxError("sandbox name must be 1-40 characters of letters, digits, '-' or '_'")
        if image:
            check_image(image)
            if self.app.store.shared and image not in (self.cfg.sandbox_image, *self.cfg.sandbox_images):
                allowed = ", ".join(self.cfg.sandbox_images)
                raise SandboxError("an administrator decides which images can be used here. " + (f"Besides the default: {allowed}" if allowed else "Only the default is allowed"))
        d = await self.require()
        lock = self._locks.setdefault(f"{thread_id}/{name}", asyncio.Lock())
        async with lock:
            row = self.app.db.one("SELECT * FROM sandboxes WHERE thread_id=? AND name=? AND status != 'destroyed'",
                                  thread_id, name)
            if row:
                if self.row_mode(row) == d.mode and self.row_route(row) == self.egress.route(d, row["network"]) \
                        and row_read_only(row) == read_only:
                    backend = self._backend(d)
                    state = await backend.state(row)
                    if state != "missing" and self.row_route(row) == "proxy":
                        await self.egress.ensure_proxy(d)        # its only way out must be up, or we say so
                    if state == "running":
                        return row if row["status"] == "running" else self._set(row["id"], status="running")
                    self.app.jobs.lost(row["id"], "its sandbox was not running any more")
                    if state == "stopped" and await backend.start(row):
                        return self._set(row["id"], status="running", last_used_at=now())
                # The sandbox is gone (engine restart, manual cleanup), or it was built for an isolation tier or a
                # network route that is no longer the one in force, or it mounts the workspace the other way from
                # what is asked for: replace it over the same workspace.
                await self._retire(row, d, "destroyed")
                image, network = image or row["image"], row["network"]
            return await self._create(d, thread_id, name, created_by, image or self.cfg.sandbox_image, network, read_only)

    async def _retire(self, row: dict, d: Detection | None, status: str) -> dict:
        await self._backend_for(row, d).remove(row)
        self.app.jobs.lost(row["id"], "its sandbox was replaced or destroyed")
        for p in json.loads(row["previews"]):
            await self.app.stoa.delete_preview(p.get("id", ""))
        return self._set(row["id"], status=status, previews="[]")

    async def _create(self, d: Detection, thread_id: str, name: str, created_by: str | None, image: str, network: str,
                      read_only: bool = False) -> dict:
        if network not in ("egress", "none"):
            raise SandboxError("network must be 'egress' or 'none'")
        if d.mode not in (*CONTAINER_MODES, "process", "basic"):
            raise SandboxError(self.cannot_run(d))       # no tier, no sandbox: there is nothing weaker to create
        if d.mode in ("process", "basic"):
            network, image = "none", ""              # no network and no image in this tier, whatever was asked for
        workspace = self.cfg.workspace(thread_id)
        workspace.mkdir(parents=True, exist_ok=True)
        route = self.egress.route(d, network)
        sid = new_id("sb")
        container = f"wardroom-sbx-{sid[3:]}" if d.mode in CONTAINER_MODES else ""
        ts = now()
        # The address is chosen and the row inserted without yielding, so two sandboxes cannot be given the same one.
        address = self.egress.next_address() if route == "proxy" else ""
        self.app.db.insert("sandboxes", {"id": sid, "thread_id": thread_id, "name": name, "image": image,
                                         "runtime": d.runtime, "network": network, "status": "creating",
                                         "container": container, "created_by": created_by, "created_at": ts,
                                         "last_used_at": ts, "mode": d.mode, "egress": route, "ip": address,
                                         "ro": 1 if read_only else 0})
        self.app.events.emit("sandbox.updated", {"sandbox": self.obj(self.row(sid))}, thread_id)
        try:
            if d.mode in CONTAINER_MODES:
                await self._run_container(d, sid, name, container, image, workspace, thread_id, route, address, read_only)
            elif not read_only:
                (workspace / ".home").mkdir(exist_ok=True)
            if d.mode == "basic":
                self._backend(d)                     # known from here on, so that it can be taken down whatever becomes of the tier
        except BaseException:
            try:
                self._set(sid, status="error")       # also takes its address back out of the proxy's policy
            except Exception:
                pass                                 # the thread was deleted while its sandbox was starting
            raise
        return self._set(sid, status="running")

    async def _run_container(self, d: Detection, sid: str, name: str, container: str, image: str, workspace: Path,
                             thread_id: str, route: str, address: str, read_only: bool = False) -> None:
        wiring: dict = {}
        if route == "proxy":
            # The proxy must know this sandbox's address, and be running, before the sandbox exists. If either
            # step fails the sandbox is not started. There is no fallback to a direct route.
            self.egress.write_policy()
            await self.egress.ensure_proxy(d)
            wiring = {"network": INT_NETWORK, "ip": address, "dns": (PROXY_IP,), "env": proxy_env(),
                      "resolv_conf": host_path(self.egress.resolv_stub())}
        elif route == "direct":
            wiring = {"network": self.cfg.sandbox_network}
            if d.mode == "gvisor" and d.runtime.rsplit("/", 1)[-1].startswith("runsc"):
                # Docker points containers on user-defined networks at its embedded DNS (127.0.0.11), which gVisor's
                # network stack cannot reach, and `--dns` only changes what that resolver forwards to. Mounting a
                # real resolv.conf is what actually gives the sandbox name resolution.
                wiring["resolv_conf"] = host_path(self._resolv_conf())
            else:
                # Other runtimes can use the embedded resolver, but it must forward to public servers: the host's
                # own resolver is usually a private address, which the bridge's firewall drops.
                wiring["dns"] = tuple(self._dns_servers())
        spec = RunSpec(engine=d.engine.kind, mode=d.mode, runtime=d.runtime, container=container,
                       hostname=f"sbx-{name}"[:60], image=image, default_image=self.cfg.sandbox_image,
                       workspace=host_path(workspace), user=container_user(d.host, self.cfg.sandbox_uid), cpus=d.cpus,
                       labels=(f"wardroom.thread={thread_id}", f"wardroom.sandbox={sid}"), route=route,
                       read_only=read_only, **wiring)
        rc, _, err = await d.engine.run(*run_args(spec), timeout=300)
        if rc != 0:
            await d.engine.run("rm", "-f", container, timeout=60)
            raise SandboxError(f"could not start sandbox: {err.strip()[-800:]}")

    @staticmethod
    def _dns_servers() -> list[str]:
        return [s.strip() for s in os.environ.get("WARDROOM_SANDBOX_DNS", "1.1.1.1,8.8.8.8").split(",") if s.strip()]

    def _resolv_conf(self) -> Path:
        text = "".join(f"nameserver {s}\n" for s in self._dns_servers()) + "options timeout:2 attempts:2\n"
        path = self.cfg.home / "resolv.conf"
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8", newline="\n")
            path.chmod(0o644)
        return path

    async def stop(self, sandbox_id: str) -> dict:
        row = self.row(sandbox_id)
        await self._backend_for(row, self.cached()).stop(row)
        self.app.jobs.lost(row["id"], "its sandbox was stopped")
        return self._set(sandbox_id, status="stopped")

    async def destroy(self, sandbox_id: str) -> dict:
        return await self._retire(self.row(sandbox_id), self.cached(), "destroyed")

    async def remove_left(self, row: dict) -> bool:
        """One whose thread is gone from the database already. Whether there is nothing left of it."""
        return await self._backend_for(row, self.cached()).remove(row) is not False

    async def destroy_thread(self, thread_id: str) -> None:
        for row in self.list(thread_id):
            try:
                await self.destroy(row["id"])
            except Exception:
                pass
        self.egress.forget_thread(thread_id)

    async def reap_idle(self) -> None:
        cutoff = time.time() - IDLE_STOP_SECONDS
        for row in self.app.db.all("SELECT * FROM sandboxes WHERE status='running'"):
            if parse_ts(row["last_used_at"]).timestamp() < cutoff and row["id"] not in self._busy and not self.app.jobs.keeps_alive(row["id"]):
                await self.stop(row["id"])
        await self._reap_reviews()
        await self.reconcile()

    async def _reap_reviews(self) -> None:
        """Remove the sandboxes of reviewers that are not at work. There is one for each, and a reviewer woken again gets a new one."""
        cutoff, d = time.time() - REVIEW_IDLE_SECONDS, await self.detection()
        for row in self.app.db.all("SELECT s.* FROM sandboxes s LEFT JOIN agents a ON a.id=s.created_by WHERE s.ro=1 "
                                   "AND s.status IN ('running','stopped') AND (a.id IS NULL OR a.status NOT IN ('running','queued'))"):
            if not is_review_sandbox(row["name"]) or parse_ts(row["last_used_at"]).timestamp() >= cutoff:
                continue
            async with self._locks.setdefault(f"{row['thread_id']}/{row['name']}", asyncio.Lock()):
                fresh = self.app.db.one("SELECT * FROM sandboxes WHERE id=? AND status IN ('running','stopped')", row["id"])
                if fresh and fresh["last_used_at"] == row["last_used_at"] and row["id"] not in self._busy and not self.app.jobs.keeps_alive(row["id"]):
                    try:
                        await self._retire(fresh, d, "destroyed")
                    except Exception:
                        self.app.log.exception("the sandbox %s of a reviewer could not be removed", row["id"])      # tried again at the next sweep

    async def reconcile(self) -> None:
        """Take down sandboxes that are wired for a network route the policy no longer calls for. Runs when the
        policy changes and on the periodic sweep; `ensure()` rebuilds each one, on the right route, when it is
        next used. Until then it has no container, so a tightened policy does not wait for the next tool call."""
        d = await self.detection()
        if d.mode != "basic":
            for row in self.app.db.all("SELECT * FROM sandboxes WHERE status='running' AND mode='basic'"):      # turned off, or it no longer holds
                await self._retire(row, d, "stopped")
        if d.mode not in CONTAINER_MODES:
            return
        for row in self.app.db.all("SELECT * FROM sandboxes WHERE status IN ('running','stopped')"):
            if self.row_mode(row) not in CONTAINER_MODES or self.row_route(row) == self.egress.route(d, row["network"]):
                continue
            async with self._locks.setdefault(f"{row['thread_id']}/{row['name']}", asyncio.Lock()):
                fresh = self.app.db.one("SELECT * FROM sandboxes WHERE id=? AND status IN ('running','stopped')", row["id"])
                if fresh and self.row_route(fresh) != self.egress.route(d, fresh["network"]):
                    await self._retire(fresh, d, "stopped")      # the row stays, so its image and name are kept

    def tick(self) -> None:
        """From the supervisor loop: pull new egress decisions out of the proxy's log."""
        self.egress.tick()

    # ------------------------------------------------------------------ execution
    @staticmethod
    def _workdir(workdir: str | None) -> str:
        if not workdir:
            return "/workspace"
        return workdir if workdir.startswith("/") else "/workspace/" + workdir.lstrip("./")

    async def exec(self, row: dict, command: str, timeout: int = 180, workdir: str | None = None,
                   agent_id: str | None = None) -> dict:
        """Run a shell command to completion, streaming combined output to the live view."""
        self._busy[row["id"]] = self._busy.get(row["id"], 0) + 1
        try:
            return await self._exec(row, command, timeout, workdir, agent_id)
        finally:
            self._busy[row["id"]] -= 1
            if not self._busy[row["id"]]:
                del self._busy[row["id"]]

    async def _exec(self, row: dict, command: str, timeout: int, workdir: str | None, agent_id: str | None) -> dict:
        timeout = max(1, min(int(timeout), 3600))
        exec_id = secrets.token_hex(4)
        shell = "bash" if row["image"] == self.cfg.sandbox_image else "sh"
        argv, env = self._backend_for(row, self.cached()).exec_argv(row, command, timeout, self._workdir(workdir), shell)
        emit = self.app.events.emit
        emit("sandbox.output", {"sandbox_id": row["id"], "exec_id": exec_id, "agent_id": agent_id,
                                "command": command, "text": ""}, row["thread_id"], agent_id)
        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                env=env if env is not None else child_env())      # never the variables set in Settings (procenv.py)
        except (OSError, NotImplementedError, ValueError) as e:
            raise SandboxError(f"cannot run the sandbox command: {e}") from e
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
            kill(proc)
            rc = 124
        except asyncio.CancelledError:
            kill(proc)
            raise
        output = head if not tail else f"{head}\n… [{total - len(head) - len(tail)} characters omitted] …\n{tail}"
        emit("sandbox.output", {"sandbox_id": row["id"], "exec_id": exec_id, "agent_id": agent_id, "text": "",
                                "done": True, "exit_code": rc}, row["thread_id"], agent_id)
        self._set(row["id"], last_used_at=now())
        return {"exit_code": rc, "timed_out": rc in (124, 137), "output": output,
                "duration_s": round(time.monotonic() - started, 2)}

    async def exec_background(self, row: dict, command: str, workdir: str | None = None) -> dict:
        """Start a long-running process (a dev server, a training run) and return immediately."""
        job = await self._backend_for(row, self.cached()).exec_background(row, command, self._workdir(workdir))
        self._set(row["id"], last_used_at=now())
        return job

    async def job_state(self, row: dict, job: dict) -> tuple[str, int | None, str]:
        """(running | done | lost | unknown, exit code, end of the log) of a background job."""
        return await self._backend_for(row, self.cached()).job_state(row, job)

    async def expose(self, row: dict, port: int) -> str:
        if self.row_mode(row) not in CONTAINER_MODES:
            raise SandboxError("previews are not available on this machine: its sandbox tier has no network, so "
                               "nothing running in a sandbox can be reached from a browser")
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
