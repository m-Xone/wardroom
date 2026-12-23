"""Background monitor: keeps each app's reported status true to what docker and the app port say."""

from __future__ import annotations

import asyncio
import logging
import time

from .apps import AppManager, explain, size_of
from .config import Config
from .docker import CONTAINER_PREFIX, ContainerInfo, Docker, DockerError, Refused, container_name
from .previews import SANDBOX_FILTER, Previews
from .proxy import Resolver
from .state import AppRecord, Store, utcnow

log = logging.getLogger("stoa.monitor")

_PREVIEW_GC_EVERY = 6  # ticks
_SHARE_EVERY = 6  # ticks
_WALLS_RECHECK = 120.0  # seconds before what was wrong with the apps' network is looked at again, if nobody starts anything
_DOCKER_RECHECK = 30.0  # seconds between `docker info` calls while docker is healthy


class Monitor:
    def __init__(
        self, config: Config, store: Store, docker: Docker, manager: AppManager, previews: Previews, resolver: Resolver
    ) -> None:
        self._config = config
        self._store = store
        self._docker = docker
        self._manager = manager
        self._previews = previews
        self._resolver = resolver
        self._reconciled = False
        self._ticks = 0
        self._seen: dict[str, tuple[str, str, int, int, str]] = {}  # app -> what the last pass observed

    async def run(self) -> None:
        """Tick forever (until cancelled)."""
        while True:
            try:
                await self.tick()
            except Exception:  # the monitor must survive anything a single pass throws
                log.exception("monitor tick failed")
            await asyncio.sleep(self._config.monitor_interval)

    async def tick(self) -> None:
        self._ticks += 1
        info = await self._manager.docker_status(max_age=_DOCKER_RECHECK if self._reconciled else 0)
        services = [app for app in self._store.apps.values() if self._runs(app)]
        if not info.available:
            self._reconciled = False
            await self._mark_docker_down(services)
            if self._config.guarded and self._ticks % _SHARE_EVERY == 1:
                await self._share([])  # static apps are there all the same
            return
        try:
            if not self._reconciled:
                await self.reconcile()
                self._reconciled = True
            await self._refresh(services)
            if self._config.guarded and self._ticks % _SHARE_EVERY == 1:
                await self._share(services)
            if self._ticks % _PREVIEW_GC_EVERY == 0 and self._store.previews:
                removed = await self._previews.collect(set(await self._docker.list_names(SANDBOX_FILTER)))
                for preview_id in removed:
                    log.info("preview collected", extra={"preview": preview_id})
        except DockerError as exc:
            log.warning("docker failed during monitor pass", extra={"error": str(exc)})
            self._reconciled = False  # reconcile again once docker answers
            if not (await self._manager.docker_status(max_age=0)).available:
                await self._mark_docker_down(services)

    def _runs(self, app: AppRecord) -> bool:
        """Whether there should be a container for it."""
        return app["kind"] == "service" and app["desired"] == "running" and not app["asleep"] and self._manager.here(app)

    async def _share(self, services: list[AppRecord]) -> None:
        """Where many people share the machine: what each app uses, and what is not used or uses too much is stopped."""
        if self._manager.touched:
            self._manager.touched = False
            await self._store.save()
        if not self._config.publish and (await self._manager.docker_status(max_age=_DOCKER_RECHECK)).available:
            problem, _ = await self._manager.check_walls(patience=_WALLS_RECHECK)
            if problem and self._manager.walls.open:  # not merely that it could not be looked at
                for app in [a for a in services if not self._manager.lock(a["name"]).locked()]:
                    await self._manager.sleep(app["name"], problem)
        idle = self._store.limits["idle_minutes"] * 60
        for app in services:
            if idle and time.time() - app["used_at"] > idle and app["status"] != "starting" and not self._manager.lock(app["name"]).locked():
                await self._manager.sleep(app["name"])
        used = await self._docker.usage(*(container_name(app["name"]) for app in services if not app["asleep"]))
        for app in [a for a in self._store.apps.values() if self._manager.here(a)]:
            memory, cpu, written = used.get(container_name(app["name"]), (0, 0.0, 0))
            disk = await asyncio.to_thread(size_of, self._config.app_dir(app["name"]), self._store.limits["disk_mb"] * 3 * 1_048_576)
            self._manager.usage[app["name"]] = {"memory_bytes": memory, "cpu_percent": cpu, "disk_bytes": disk + written, "kept_bytes": disk, "measured_at": utcnow()}
            if not self._manager.lock(app["name"]).locked():  # or everything else would wait for a deploy
                await self._manager.stop_over_disk(app["name"])

    async def reconcile(self) -> None:
        """Make docker match the desired state: remove orphan containers, recreate missing ones."""
        for container in await self._docker.list_names("label=stoa.app"):
            app = self._store.apps.get(container.removeprefix(CONTAINER_PREFIX))
            if container.startswith(CONTAINER_PREFIX) and (app is None or app["kind"] != "service" or not self._manager.here(app)):
                log.info("removing orphan container", extra={"container": container})
                await self._docker.remove(container)
        for app in list(self._store.apps.values()):
            if not self._runs(app) or self._manager.lock(app["name"]).locked():
                continue
            async with self._manager.lock(app["name"]):
                container = container_name(app["name"])
                info = (await self._docker.inspect(container)).get(container)
                if info is not None and info.labels.get("stoa.release") == str(app["release"]):
                    continue
                log.info("recreating container", extra={"app": app["name"], "release": app["release"]})
                try:
                    await self._manager.launch(app)
                except Refused as exc:
                    app.update(status="asleep", asleep=True, status_detail=str(exc))
                except DockerError as exc:
                    app.update(status="crashed", status_detail=f"could not start the container: {exc}")
        await self._store.save()

    async def _mark_docker_down(self, services: list[AppRecord]) -> None:
        changed = False
        for app in services:
            if self._manager.lock(app["name"]).locked() or app["status_detail"] == "Docker is unavailable":
                continue
            app.update(status="crashed", status_detail="Docker is unavailable")
            self._resolver.invalidate(container_name(app["name"]))
            changed = True
        if changed:
            await self._store.save()

    async def _refresh(self, services: list[AppRecord]) -> None:
        services = [app for app in services if not self._manager.lock(app["name"]).locked()]
        if not services:
            return
        infos = await self._docker.inspect(*(container_name(app["name"]) for app in services))
        observed = await asyncio.gather(
            *(self._manager.observe(app, infos.get(container_name(app["name"]))) for app in services)
        )
        changed = False
        for app, status in zip(services, observed):
            changed |= await self._apply(app, status, infos.get(container_name(app["name"])))
        if changed:
            await self._store.save()

    async def _apply(self, app: AppRecord, status: str, info: ContainerInfo | None) -> bool:
        name = app["name"]
        release = app["release"]
        signature = (status, "", -1, 0, "") if info is None else (
            status, info.status, info.restart_count, info.exit_code, info.started_at)  # fmt: skip
        previous = self._seen.get(name)
        if previous is not None and previous[-1] != signature[-1]:
            self._resolver.invalidate(container_name(name))  # the container restarted: its address may differ
        if previous == signature and app["status"] == status:
            return False
        detail = await self._manager.failure_detail(name, explain(info)) if status == "crashed" else ""
        # The awaits above may have let a deploy or a stop in: only report on what we actually looked at.
        current = self._store.apps.get(name)
        if current is not app or app["release"] != release or app["desired"] != "running" or app["asleep"]:
            return False
        if self._manager.lock(name).locked():
            return False
        self._seen[name] = signature
        if app["status"] == status and app["status_detail"] == detail:
            return False
        if status != "running":
            self._resolver.invalidate(container_name(name))
        log.info("status changed", extra={"app": name, "from": app["status"], "to": status})
        app.update(status=status, status_detail=detail)
        return True
