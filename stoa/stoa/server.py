"""Application factory and Host-based routing.

Every request is routed by its ``Host`` header first, before any path is looked at:

* admin hosts -> the admin API and the index page; app content is never served here;
* ``<app>.localhost`` -> that app; ``p-<id>.localhost`` -> that preview; ``/api`` means nothing special here;
* anything else -> 404.

On an install that people sign in to (`Config.guarded`) apps and previews are at ``<name>.<host of apps_url>`` instead, and the
gate comes before all of them (gate.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from typing import AsyncIterator

from aiohttp import web
from aiohttp.http import SERVER_SOFTWARE

from . import pages
from .api import AdminApi
from .apps import AppManager, Prober, remove_all, tcp_probe
from .config import Config, ensure_resolv_conf, load_or_create_token
from .docker import Docker, container_name
from .gate import ENTER, GUARDED, OURS, SCHEME, Ask, Gate, Visit, harden
from .manifest import NAME_RE, PREVIEW_PREFIX
from .monitor import Monitor
from .previews import ID_RE, Previews
from .proxy import DockerResolver, Proxy, Resolver, Target, UpstreamError
from .state import Store
from .static import html_response, serve_static

log = logging.getLogger("stoa.server")

ADMIN_HOSTS = frozenset({"localhost", "127.0.0.1", "stoa.localhost"})
APP_SUFFIX = ".localhost"
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_PORT_RE = re.compile(r"^[0-9]{1,5}$")
_INDEX_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
#: Header limits for the server: the base64 manifest travels in a request header.
SERVER_LIMITS = {"max_field_size": 64 * 1024, "max_line_size": 16 * 1024}

MONITOR = web.AppKey("monitor", Monitor)
STORE = web.AppKey("store", Store)
TOKEN = web.AppKey("token", str)
GATE = web.AppKey("gate", Gate)


def split_host(header: str) -> tuple[str, str] | None:
    """Split a ``Host`` header into (lower-cased hostname, public host as sent) or None if malformed."""
    value = header.strip(" \t").lower() if header.isascii() else ""  # other letters could become ASCII ones here
    name, separator, port = value.rpartition(":")
    if not separator:
        name, port = value, ""
    elif not _PORT_RE.fullmatch(port):
        return None
    name = name.removesuffix(".")
    if not _HOST_RE.fullmatch(name):
        return None
    return name, f"{name}:{port}" if port else name


class Router:
    """The single request handler: dispatches on the Host header."""

    def __init__(
        self, config: Config, store: Store, api: AdminApi, manager: AppManager, previews: Previews, proxy: Proxy, gate: Gate
    ) -> None:
        self._config = config
        self._store = store
        self._api = api
        self._manager = manager
        self._previews = previews
        self._proxy = proxy
        self._gate = gate
        self._scheme, _, apps = config.apps_url.partition("://")
        self._apps_suffix = "." + apps.partition(":")[0]

    async def handle(self, request: web.Request) -> web.StreamResponse:
        hosts = request.headers.getall("Host", [])
        parsed = split_host(hosts[0]) if len(hosts) == 1 else None
        if parsed is None or not request.raw_path.startswith("/"):
            return html_response(pages.bad_request_page("Missing or malformed Host header or request target."), 400)
        host, public_host = parsed
        if host in ADMIN_HOSTS:
            return await self._admin(request, host)
        if self._config.guarded:
            return await self._guarded(request, host)
        label = host.removesuffix(APP_SUFFIX) if host.endswith(APP_SUFFIX) else ""
        if label.startswith(PREVIEW_PREFIX) and ID_RE.fullmatch(label.removeprefix(PREVIEW_PREFIX)):
            return await self._preview(request, label.removeprefix(PREVIEW_PREFIX), public_host)
        if NAME_RE.fullmatch(label) and label in self._store.apps:
            return await self._app(request, label, public_host)
        return html_response(pages.not_found_page(host), 404)

    async def _guarded(self, request: web.Request, host: str) -> web.StreamResponse:
        """Apps where people sign in. Until the gate has let somebody in, nothing here looks at whether there is such an app."""
        request[GUARDED] = request[OURS] = True
        request[SCHEME] = self._scheme
        label = host.removesuffix(self._apps_suffix) if self._config.apps_url and host.endswith(self._apps_suffix) else ""
        if not (ID_RE.fullmatch(label.removeprefix(PREVIEW_PREFIX)) if label.startswith(PREVIEW_PREFIX) else NAME_RE.fullmatch(label)):
            return html_response(pages.not_found_page(host), 404)
        if label == ENTER:
            return self._gate.pass_on(request)
        visit = await self._gate.admit(request, label)
        if isinstance(visit, web.Response):
            return visit
        public_host = self._config.url_for(label).partition("://")[2].rstrip("/")
        if label.startswith(PREVIEW_PREFIX):
            serving = self._preview(request, label.removeprefix(PREVIEW_PREFIX), public_host, visit)
        else:
            serving = self._app(request, label, public_host, visit)
        return await self._gate.attend(request, label, visit, serving)

    async def _admin(self, request: web.Request, host: str) -> web.StreamResponse:
        path = request.path
        if path == "/api" or path.startswith("/api/"):
            return await self._api.handle(request)
        if path != "/":
            return html_response(pages.not_found_page(host), 404)
        if request.method not in ("GET", "HEAD"):
            return html_response(pages.bad_request_page("Method not allowed."), 405, {"Allow": "GET, HEAD"})
        if self._config.guarded:  # who asks is not known here
            return html_response(pages.not_found_page(host), 404)
        headers = {"Content-Security-Policy": _INDEX_CSP, "X-Frame-Options": "DENY"}
        return html_response(pages.index_page(self._manager.describe_all()), 200, headers)

    async def _app(self, request: web.Request, name: str, public_host: str, visit: Visit | None = None) -> web.StreamResponse:
        app = self._store.apps.get(name)
        if app is None or not self._manager.here(app):
            return html_response(pages.not_found_page(public_host), 404)
        status, detail = app["status"], app["status_detail"]
        if visit is not None:  # its name says nothing, and what went wrong in it is for those whose app it is
            name, detail = "This app", ""
            if app["asleep"]:
                self._manager.wake(app["name"])
                if app["status_detail"]:  # it was tried already, and refused
                    page = pages.unavailable_page("This app cannot be started now", "Its people can see why in Wardroom. This page tries again by itself.", refresh=15)
                    return html_response(page, 503, {"Retry-After": "15"})
                return html_response(pages.starting_page(name), 503, {"Retry-After": "2"})
        if app["desired"] != "running":
            if status == "failed":
                return _unavailable(f"{name} failed to start", "Its last deploy did not come up.", detail)
            return _unavailable(f"{name} is stopped", "Start it again from Wardroom to bring it back.")
        if app["kind"] == "static":
            return await serve_static(
                request, self._config.release_dir(app["name"], app["release"]), spa=bool(app["manifest"].get("spa"))
            )
        if status == "crashed":
            return _unavailable(f"{name} has crashed", "The app is not running.", detail)
        target = Target(container_name(app["name"]), app["manifest"]["port"], self._config.network)
        try:
            return await self._proxy.handle(request, target, public_host, visit)
        except UpstreamError as exc:
            if app["status"] == "starting":
                return html_response(pages.starting_page(name), 503, {"Retry-After": "2"})
            page = pages.unavailable_page(f"{name} is not responding", f"Stoa could not reach the app: {exc}.", refresh=5)
            return html_response(page, exc.status, {"Retry-After": "5"})

    async def _preview(self, request: web.Request, preview_id: str, public_host: str, visit: Visit | None = None) -> web.StreamResponse:
        preview = self._previews.get(preview_id)
        if preview is None:
            return html_response(pages.not_found_page(public_host), 404)
        try:
            return await self._proxy.handle(request, Target(preview["container"], preview["port"]), public_host, visit)
        except UpstreamError as exc:
            message = f"Nothing is answering on port {preview['port']} of the sandbox yet ({exc})."
            page = pages.unavailable_page("Preview is not reachable", message, refresh=3)
            return html_response(page, 502, {"Retry-After": "3"})


def _unavailable(title: str, message: str, detail: str = "") -> web.Response:
    return html_response(pages.unavailable_page(title, message, detail), 503)


async def _brand(request: web.Request, response: web.StreamResponse) -> None:
    """Do not advertise the Python/aiohttp versions; an upstream's own Server header is left alone."""
    if response.headers.get("Server", SERVER_SOFTWARE) == SERVER_SOFTWARE:
        response.headers["Server"] = "stoa"
    if GUARDED in request:
        harden(response.headers, request[OURS])


def create_app(
    config: Config,
    *,
    docker: Docker | None = None,
    resolver: Resolver | None = None,
    prober: Prober = tcp_probe,
    run_monitor: bool = True,
    ask: Ask | None = None,
) -> web.Application:
    """Build the Stoa application. `docker`, `resolver`, `prober` and `ask` are injection points for tests."""
    token = load_or_create_token(config)
    key = load_or_create_token(config, config.gate_key_path).encode() if config.guarded else b""
    ensure_resolv_conf(config)
    for directory in (config.apps_dir, config.tmp_dir):
        directory.mkdir(parents=True, exist_ok=True)
    for leftover in config.tmp_dir.iterdir():  # uploads and trash from a previous run
        if leftover.is_dir():
            remove_all(leftover)
        else:
            leftover.unlink(missing_ok=True)
    store = Store.load(config.state_path)
    docker = docker or Docker([config.docker_bin])
    resolver = resolver or DockerResolver(docker, publish=config.publish, sandbox_ttl=1.0 if config.guarded else None)
    manager = AppManager(config, store, docker, resolver, prober)
    previews = Previews(config, store)
    monitor = Monitor(config, store, docker, manager, previews, resolver)
    proxy = Proxy(resolver, keep=not config.guarded)
    gate = Gate(config, key, manager.used, ask)
    router = Router(config, store, AdminApi(config, token, manager, previews, store), manager, previews, proxy, gate)

    app = web.Application()
    app[MONITOR], app[STORE], app[TOKEN], app[GATE] = monitor, store, token, gate
    app.router.add_route("*", "/{tail:.*}", router.handle)

    async def lifespan(app: web.Application) -> AsyncIterator[None]:
        await proxy.start()
        task = asyncio.create_task(monitor.run()) if run_monitor else None
        log.info(
            "stoa ready",
            extra={"home": str(config.home), "bind": config.bind, "port": config.port, "engine": config.docker_bin,
                   "runtime": config.runtime, "publish": config.publish, "guarded": config.guarded,
                   **({"open": gate.most} if config.guarded else {})},
        )  # fmt: skip
        yield
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await gate.close()
        await proxy.close()

    app.cleanup_ctx.append(lifespan)
    app.on_response_prepare.append(_brand)
    return app

