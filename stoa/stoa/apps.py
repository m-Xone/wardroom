"""App lifecycle: releases, containers, start/stop/rollback/delete. One lock per app serialises it all."""

from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import RUNTIME_AUTO, RUNTIME_DEFAULT, RUNTIME_GVISOR, Config
from .docker import ContainerInfo, Docker, DockerError, DockerInfo, DockerUnavailable, RunSpec, container_name
from .errors import ApiError
from .manifest import Manifest
from .proxy import Resolver, Target
from .state import AppRecord, ReleaseRecord, Store, utcnow

log = logging.getLogger("stoa.apps")

#: Reports whether ``host:port`` accepts a TCP connection.
Prober = Callable[[str, int], Awaitable[bool]]

CRASH_LOOP_RESTARTS = 3
_DETAIL_LOG_LINES = 30
_DETAIL_MAX_CHARS = 4000


async def tcp_probe(host: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=1.5)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


def choose_runtime(configured: str, info: DockerInfo) -> str | None:
    """The runtime service apps run under right now, or None when they cannot run.

    ``auto`` is gVisor (``runsc``) when the engine has it registered and the engine's default runtime otherwise.
    A runtime configured by name is never substituted: if the engine does not have it, the answer is None.
    The engine's default runtime is reported as ``"default"``.
    """
    if not info.available:
        return None
    if configured == RUNTIME_AUTO:
        return RUNTIME_GVISOR if RUNTIME_GVISOR in info.runtimes else RUNTIME_DEFAULT
    if configured == RUNTIME_DEFAULT or configured in info.runtimes:
        return configured
    return None


def describe_isolation(configured: str, info: DockerInfo) -> str:
    """One sentence, for people, on how service apps are isolated on this host right now."""
    runtime = choose_runtime(configured, info)
    if not info.available:
        return "No container engine is available, so service apps cannot run; static apps are served as usual."
    if runtime is None:
        return f"The configured runtime {configured!r} is not registered with the container engine, so service apps are refused."
    if runtime == RUNTIME_GVISOR:
        return "Service apps run in containers under gVisor (runsc): a user-space kernel stands between each app and the host kernel."
    if runtime == RUNTIME_DEFAULT:
        return (
            "Service apps run in ordinary containers under the engine's default runtime: unprivileged and "
            "resource-limited, but sharing a kernel with the host (or with the engine's Linux VM), which is weaker than gVisor."
        )
    return f"Service apps run in containers under the configured runtime {runtime!r}."


def assess(info: ContainerInfo | None, port_open: bool) -> str:
    """Map an observed container (and whether its port accepts connections) to an app status."""
    if info is None or info.restarting or not info.running:
        return "crashed"
    if port_open:
        return "running"
    return "crashed" if info.restart_count >= CRASH_LOOP_RESTARTS else "starting"


def explain(info: ContainerInfo | None) -> str:
    if info is None:
        return "the container does not exist"
    if info.restarting or info.restart_count:
        return f"the container keeps exiting (exit code {info.exit_code}, {info.restart_count} restarts)"
    return f"the container is {info.status or 'not running'} (exit code {info.exit_code})"


class AppManager:
    def __init__(self, config: Config, store: Store, docker: Docker, resolver: Resolver, prober: Prober) -> None:
        self._config = config
        self._store = store
        self._docker = docker
        self._resolver = resolver
        self._prober = prober
        self._locks: dict[str, asyncio.Lock] = {}
        self._docker_info: tuple[float, DockerInfo] | None = None

    # -- read side ---------------------------------------------------------------------------------

    def lock(self, name: str) -> asyncio.Lock:
        return self._locks.setdefault(name, asyncio.Lock())

    def record(self, name: str) -> AppRecord:
        app = self._store.apps.get(name)
        if app is None:
            raise ApiError(404, f"no app named {name!r}")
        return app

    def describe(self, app: AppRecord) -> dict[str, Any]:
        """The contract's App object."""
        releases = [{"n": r["n"], "created_at": r["created_at"], "note": r["note"]} for r in reversed(app["releases"])]
        return {
            "name": app["name"], "kind": app["kind"], "url": self._config.url_for(app["name"]),
            "status": app["status"], "status_detail": app["status_detail"],
            "release": app["release"], "releases": releases, "manifest": app["manifest"],
            "created_at": app["created_at"], "updated_at": app["updated_at"],
        }  # fmt: skip

    def describe_all(self) -> list[dict[str, Any]]:
        return [self.describe(app) for _, app in sorted(self._store.apps.items())]

    async def docker_status(self, max_age: float = 5.0) -> DockerInfo:
        cached = self._docker_info
        if cached is None or max_age <= 0 or time.monotonic() - cached[0] > max_age:
            cached = (time.monotonic(), await self._docker.info())
            self._docker_info = cached
        return cached[1]

    async def require_docker(self) -> None:
        """Raise a 503 unless service apps can be run right now, under the configured runtime."""
        info = await self.docker_status(max_age=0)
        if not info.available:
            raise ApiError(
                503,
                "Docker is not available on this host (no container engine is installed, or it is not running), "
                "so service apps cannot run (static apps still work)",
            )
        if choose_runtime(self._config.runtime, info) is None:
            raise ApiError(503, f"Docker runtime {self._config.runtime!r} is not registered; refusing to run apps without it")

    async def logs(self, name: str, tail: int) -> str:
        if self.record(name)["kind"] != "service":
            return ""
        try:
            return await self._docker.logs(container_name(name), tail)
        except DockerError as exc:
            raise ApiError(503, f"could not read logs: {exc}") from exc

    # -- lifecycle ---------------------------------------------------------------------------------

    async def deploy(self, name: str, manifest: Manifest, note: str, staged: Path) -> dict[str, Any]:
        """Install the extracted archive `staged` as the next release of `name` and make it live.

        If the new release does not come up, the previous one is restored and the returned App has
        status ``failed`` with the reason and the container's last log lines in ``status_detail``.
        """
        async with self.lock(name):
            if manifest.kind == "service":
                await self.require_docker()
            existing = self._store.apps.get(name)
            now = utcnow()
            app = existing or AppRecord(
                name=name, kind=manifest.kind, release=0, next_release=1, releases=[], manifest={},
                desired="running", status="starting", status_detail="", created_at=now, updated_at=now,
            )  # fmt: skip
            n = app["next_release"]
            await asyncio.to_thread(self._install, name, n, staged)
            previous = (app["release"], app["desired"]) if existing else None
            app["next_release"] = n + 1
            app["releases"].append(ReleaseRecord(n=n, created_at=now, note=note, manifest=manifest.to_json()))
            self._store.apps[name] = app
            failure = await self._activate(app, n)
            if failure is None:
                await self._prune(app)
                await self._store.save()
                log.info("deployed", extra={"app": name, "release": n, "kind": manifest.kind})
                return self.describe(app)
            log.warning("deploy failed", extra={"app": name, "release": n})
            if previous is None:  # first release: keep it (stopped) so it can be inspected and retried
                await self._quietly(self._docker.stop(container_name(name)))
                app.update(desired="stopped", status="failed", status_detail=failure)
                await self._store.save()
                return self.describe(app)
            app["releases"] = [r for r in app["releases"] if r["n"] != n]
            await self._restore(app, *previous)
            await asyncio.to_thread(shutil.rmtree, self._config.release_dir(name, n), True)
            await self._store.save()
            detail = f"release {n} failed to start and was discarded; release {previous[0]} is live again.\n{failure}"
            return {**self.describe(app), "status": "failed", "status_detail": detail}

    async def rollback(self, name: str, release: int | None) -> dict[str, Any]:
        async with self.lock(name):
            app = self.record(name)
            current = app["release"]
            numbers = [r["n"] for r in app["releases"]]
            target = release if release is not None else max((n for n in numbers if n < current), default=None)
            if target is None:
                raise ApiError(409, "there is no earlier release to roll back to")
            if target not in numbers:
                raise ApiError(404, f"release {target} does not exist (available: {numbers})")
            if target == current:
                raise ApiError(409, f"release {target} is already live")
            if self._release(app, target)["manifest"]["kind"] == "service":
                await self.require_docker()
            desired = app["desired"]
            failure = await self._activate(app, target)
            if failure is not None:
                await self._restore(app, current, desired)
            await self._store.save()
            if failure is None:
                return self.describe(app)
            detail = f"release {target} failed to start; release {current} is live again.\n{failure}"
            return {**self.describe(app), "status": "failed", "status_detail": detail}

    async def start(self, name: str, *, restart: bool = False) -> dict[str, Any]:
        async with self.lock(name):
            app = self.record(name)
            if app["kind"] == "static":
                app.update(desired="running", status="running", status_detail="", updated_at=utcnow())
            else:
                await self.require_docker()
                container = container_name(name)
                try:
                    info = None if restart else (await self._docker.inspect(container)).get(container)
                    if info is None or not info.running or app["desired"] != "running":
                        await self.launch(app)
                except DockerError as exc:
                    raise ApiError(502, f"could not start the app: {exc}") from exc
            await self._store.save()
            return self.describe(app)

    async def stop(self, name: str) -> dict[str, Any]:
        async with self.lock(name):
            app = self.record(name)
            if app["kind"] == "service":
                await self._quietly(self._docker.stop(container_name(name)))
                self._resolver.invalidate(container_name(name))
            app.update(desired="stopped", status="stopped", status_detail="", updated_at=utcnow())
            await self._store.save()
            return self.describe(app)

    async def delete(self, name: str) -> None:
        async with self.lock(name):
            app = self.record(name)
            if any(r["manifest"]["kind"] == "service" for r in app["releases"]):
                await self._quietly(self._docker.remove(container_name(name)))
                self._resolver.invalidate(container_name(name))
            del self._store.apps[name]
            await self._store.save()
            await asyncio.to_thread(self._discard_files, name)
            log.info("deleted", extra={"app": name})

    async def launch(self, app: AppRecord) -> None:
        """(Re)create the container for the live release; the app is ``starting`` afterwards."""
        name, manifest = app["name"], app["manifest"]
        container = container_name(name)
        engine = await self.docker_status()
        runtime = choose_runtime(self._config.runtime, engine)
        if runtime is None:
            if not engine.available:
                raise DockerUnavailable(engine.detail or "the container engine is not available")
            raise DockerError(f"runtime {self._config.runtime!r} is not registered with the container engine")
        gvisor = runtime == RUNTIME_GVISOR
        await self._docker.remove(container)
        self._resolver.invalidate(container)
        if not gvisor:
            # A host set up for gVisor has this network from ops/provision.sh, firewall rules included, and is
            # left alone. Anywhere else nothing has created it yet.
            if await self._docker.ensure_network(self._config.network):
                log.warning("created the app network; no host firewall rules cover it", extra={"network": self._config.network})
        await self._docker.run(
            RunSpec(
                app=name, release=app["release"],
                release_dir=self._config.release_dir(name, app["release"]), data_dir=self._config.data_dir(name),
                port=manifest["port"], start=manifest["start"], install=manifest["install"], env=manifest["env"],
                image=self._config.image, runtime=None if runtime == RUNTIME_DEFAULT else runtime,
                network=self._config.network,
                # Only gVisor needs the real resolv.conf (see docker.run_args); other runtimes use the engine's DNS.
                resolv_conf=self._config.resolv_conf_path if gvisor else None,
                publish=self._config.publish,
            )  # fmt: skip
        )
        app.update(desired="running", status="starting", status_detail="", updated_at=utcnow())

    async def observe(self, app: AppRecord, info: ContainerInfo | None) -> str:
        """Status of a service app given its inspected container (probes the app port if it is up)."""
        if info is None or not info.running or info.restarting:
            return assess(info, False)
        port = app["manifest"]["port"]
        if self._config.publish:
            upstream = await self._resolver.resolve(Target(container_name(app["name"]), port, self._config.network))
            return assess(info, upstream is not None and await self._prober(upstream.host, upstream.port))
        ip = info.ips.get(self._config.network)
        return assess(info, bool(ip) and await self._prober(ip, port))

    async def failure_detail(self, name: str, reason: str) -> str:
        """`reason` followed by the container's last log lines, bounded in size."""
        try:
            logs = (await self._docker.logs(container_name(name), _DETAIL_LOG_LINES)).strip()
        except DockerError:
            logs = ""
        detail = f"{reason}\n--- last log lines ---\n{logs}" if logs else reason
        return detail[:_DETAIL_MAX_CHARS]

    # -- internals ---------------------------------------------------------------------------------

    def _release(self, app: AppRecord, n: int) -> ReleaseRecord:
        return next(r for r in app["releases"] if r["n"] == n)

    def _point_at(self, app: AppRecord, n: int) -> dict[str, Any]:
        manifest = self._release(app, n)["manifest"]
        app.update(release=n, kind=manifest["kind"], manifest=manifest, status_detail="", updated_at=utcnow())
        return manifest

    async def _activate(self, app: AppRecord, n: int) -> str | None:
        """Make release `n` live and running. Returns None on success, else why it did not come up."""
        replaces_service = app["release"] != 0 and app["kind"] == "service"
        manifest = self._point_at(app, n)
        app["desired"] = "running"
        if manifest["kind"] == "static":
            if replaces_service:
                await self._quietly(self._docker.remove(container_name(app["name"])))
                self._resolver.invalidate(container_name(app["name"]))
            app["status"] = "running"
            return None
        try:
            await self.launch(app)
            failure = await self._await_healthy(app)
        except DockerError as exc:
            failure = f"docker could not start the container: {exc}"
        if failure is None:
            app["status"] = "running"
        return failure

    async def _restore(self, app: AppRecord, n: int, desired: str) -> None:
        """Go back to release `n` after a failed switch, without waiting for it to become healthy."""
        manifest = self._point_at(app, n)
        app["desired"] = desired
        if manifest["kind"] == "static" or desired == "stopped":
            await self._quietly(self._docker.remove(container_name(app["name"])))
            app["status"] = "running" if desired == "running" else "stopped"
            return
        try:
            await self.launch(app)
        except DockerError as exc:
            app.update(status="crashed", status_detail=f"could not restart release {n}: {exc}")

    async def _await_healthy(self, app: AppRecord) -> str | None:
        name, port = app["name"], app["manifest"]["port"]
        container = container_name(name)
        deadline = time.monotonic() + self._config.health_timeout
        while True:
            info = (await self._docker.inspect(container)).get(container)
            status = await self.observe(app, info)
            if status == "running":
                return None
            if status == "crashed":
                return await self.failure_detail(name, explain(info))
            if time.monotonic() >= deadline:
                reason = f"the app did not accept connections on port {port} within {self._config.health_timeout:g}s"
                return await self.failure_detail(name, reason)
            await asyncio.sleep(self._config.health_interval)

    async def _prune(self, app: AppRecord) -> None:
        """Keep the newest `keep_releases` releases (and always the live one); delete the rest."""
        keep = {r["n"] for r in app["releases"][-self._config.keep_releases :]} | {app["release"]}
        doomed = [r["n"] for r in app["releases"] if r["n"] not in keep]
        app["releases"] = [r for r in app["releases"] if r["n"] in keep]
        for n in doomed:
            await asyncio.to_thread(shutil.rmtree, self._config.release_dir(app["name"], n), True)

    async def _quietly(self, action: Awaitable[None]) -> None:
        """Best-effort container cleanup: a docker failure here must not fail the operation."""
        try:
            await action
        except DockerError as exc:
            log.warning("container cleanup failed", extra={"error": str(exc)})

    def _install(self, name: str, n: int, staged: Path) -> None:
        destination = self._config.release_dir(name, n)
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._config.data_dir(name).mkdir(parents=True, exist_ok=True)
        if destination.exists():  # leftover of a release that was never recorded
            shutil.rmtree(destination)
        staged.rename(destination)

    def _discard_files(self, name: str) -> None:
        """Move the app's directory out of the way atomically, then delete it."""
        directory = self._config.app_dir(name)
        if not directory.exists():
            return
        trash = self._config.tmp_dir / f"trash-{name}-{secrets.token_hex(4)}"
        directory.rename(trash)
        shutil.rmtree(trash, ignore_errors=True)
