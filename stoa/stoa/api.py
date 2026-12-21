"""The admin API (``/api/*`` on the admin hosts): authentication, routing and handlers."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiohttp import web

from .apps import AppManager, choose_runtime, describe_isolation
from .archive import extract_archive
from .config import Config
from .errors import ApiError
from .gate import FRESH_SECONDS, in_time, sign, signed
from .manifest import parse_manifest_header, validate_name
from .previews import ID_RE, Previews
from .state import Store

log = logging.getLogger("stoa.api")

Handler = Callable[[web.Request, "re.Match[str]"], Awaitable[web.Response]]
_NAME = r"(?P<name>[^/]{1,128})"
_UPLOAD_CHUNK = 1024 * 1024
_MAX_LOG_TAIL = 5000
_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store", "Cross-Origin-Resource-Policy": "same-origin"}
#: The answer to ``POST /api/previews`` on hosts that cannot reach container addresses (``Config.publish``).
PREVIEWS_UNSUPPORTED = (
    "Previews of sandbox ports need a Linux host and are not available on this one: here containers are only "
    "reachable through ports published when they are created (as on macOS and Windows, where they run inside the "
    "engine's VM), and a port cannot be added to a sandbox that is already running. "
    "Deploy the app instead; deployed apps work on every host."
)


MISMATCH = (
    "The app host (Stoa) was started with other settings than Wardroom: one of them is set up for people who sign in, and the other is not. "
    "Start both with the same WARDROOM_ variables."
)
#: What an administrator may let each app use, on an install that people share.
_LIMITS = {"memory_mb": (64, 65_536), "disk_mb": (50, 1_048_576), "idle_minutes": (0, 43_200), "max_running": (0, 10_000)}
#: Headers that a proxy in front adds. What came through one is a browser, or somebody outside.
_VIA_PROXY = ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP", "Via")


def json_response(payload: Any, status: int = 200, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response(payload, status=status, headers={**_HEADERS, **(headers or {})})


class AdminApi:
    def __init__(self, config: Config, token: str, manager: AppManager, previews: Previews, store: Store) -> None:
        self._config = config
        self._store = store
        self._nonces: dict[str, float] = {}  # of signed calls, until those are too old anyway
        self._token = token.encode("utf-8")
        self._manager = manager
        self._previews = previews
        self._routes: list[tuple[str, re.Pattern[str], Handler]] = [
            ("GET", re.compile(r"/api/health"), self._health),
            ("GET", re.compile(r"/api/apps"), self._list_apps),
            ("GET", re.compile(rf"/api/apps/{_NAME}"), self._get_app),
            ("DELETE", re.compile(rf"/api/apps/{_NAME}"), self._delete_app),
            ("PUT", re.compile(rf"/api/apps/{_NAME}/releases"), self._deploy),
            ("POST", re.compile(rf"/api/apps/{_NAME}/(?P<action>start|stop|restart|sleep)"), self._lifecycle),
            ("POST", re.compile(rf"/api/apps/{_NAME}/rollback"), self._rollback),
            ("GET", re.compile(rf"/api/apps/{_NAME}/logs"), self._logs),
            ("PUT", re.compile(r"/api/limits"), self._set_limits),
            ("POST", re.compile(r"/api/previews"), self._create_preview),
            ("DELETE", re.compile(r"/api/previews/(?P<id>[A-Za-z0-9_-]{1,64})"), self._delete_preview),
        ]

    async def handle(self, request: web.Request) -> web.Response:
        """Serve one ``/api/*`` request. Every failure becomes ``{"error": ...}`` with a non-2xx status."""
        if self._config.guarded and any(name in request.headers for name in _VIA_PROXY):
            return json_response({"error": "not found"}, 404)
        response = await self._handle(request)
        nonce = request.headers.get("X-Stoa-Nonce")
        if nonce and isinstance(response.body, bytes):  # so that whoever asked knows it was this service that answered
            response.headers["X-Stoa-Sign"] = sign(self._token, "answer", nonce, f"{request.raw_path} {response.status}", response.body)
        return response

    async def _handle(self, request: web.Request) -> web.Response:
        try:
            return await self._dispatch(request)
        except ApiError as exc:
            return json_response({"error": exc.message}, exc.status)
        except web.HTTPException as exc:
            return json_response({"error": exc.reason}, exc.status)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("unhandled error", extra={"method": request.method, "path": request.path})
            return json_response({"error": "internal error"}, 500)

    async def _dispatch(self, request: web.Request) -> web.Response:
        path = request.path
        if not (request.method == "GET" and path == "/api/health") and not self._authorized(request):
            return json_response({"error": "missing or invalid bearer token"}, 401, {"WWW-Authenticate": "Bearer"})
        if path != "/api/health" and (request.headers.get("X-Stoa-Guarded") == "1") != self._config.guarded:
            # Otherwise an app meant for a few could be put where everybody can open it.
            return json_response({"error": MISMATCH}, 503)
        allowed: list[str] = []
        for method, pattern, handler in self._routes:
            match = pattern.fullmatch(path)
            if match is None:
                continue
            if method == request.method:
                return await handler(request, match)
            allowed.append(method)
        if allowed:
            return json_response({"error": "method not allowed"}, 405, {"Allow": ", ".join(sorted(set(allowed)))})
        return json_response({"error": "not found"}, 404)

    def _authorized(self, request: web.Request) -> bool:
        """The token, or something signed with it. Wardroom signs: if another program is on this port, it does not get the token."""
        if "X-Stoa-Sign" in request.headers:
            return self._signed(request)
        scheme, _, credentials = request.headers.get("Authorization", "").partition(" ")
        supplied = credentials.strip().encode("utf-8")
        return scheme.lower() == "bearer" and hmac.compare_digest(supplied, self._token)

    def _signed(self, request: web.Request) -> bool:
        nonce, at, body, manifest, guarded, signature = (request.headers.get(f"X-Stoa-{name}", "") for name in ("Nonce", "Time", "Body", "Manifest", "Guarded", "Sign"))
        about = f"{at} {request.method} {request.raw_path} {body} {manifest} {guarded}"
        if not nonce or not in_time(at) or not signed(self._token, "call", nonce, about, b"", signature):
            return False
        now = time.monotonic()
        self._nonces = {n: until for n, until in self._nonces.items() if until > now}
        if nonce in self._nonces:  # once is all it is good for
            return False
        self._nonces[nonce] = now + 3 * FRESH_SECONDS
        return True

    # -- handlers ----------------------------------------------------------------------------------

    async def _health(self, request: web.Request, match: re.Match[str]) -> web.Response:
        info = await self._manager.docker_status()
        return json_response(
            {
                "ok": True,
                "docker": info.available,
                # "runsc", another configured runtime, "default" (the engine's own), or null when service apps cannot run
                "runtime": choose_runtime(self._config.runtime, info),
                "isolation": describe_isolation(self._config.runtime, info),
                **({"apps_url": self._config.apps_url, "services": self._manager.no_services()} if self._config.guarded else {}),
            }
        )

    async def _list_apps(self, request: web.Request, match: re.Match[str]) -> web.Response:
        return json_response(self._manager.describe_all())

    async def _get_app(self, request: web.Request, match: re.Match[str]) -> web.Response:
        return json_response(self._manager.describe(self._manager.record(match["name"])))

    async def _delete_app(self, request: web.Request, match: re.Match[str]) -> web.Response:
        await self._manager.delete(match["name"])
        return json_response({"ok": True})

    async def _lifecycle(self, request: web.Request, match: re.Match[str]) -> web.Response:
        name, action = match["name"], match["action"]
        if action == "stop":
            return json_response(await self._manager.stop(name))
        if action == "sleep":
            return json_response(await self._manager.sleep(name))
        return json_response(await self._manager.start(name, restart=action == "restart"))

    async def _rollback(self, request: web.Request, match: re.Match[str]) -> web.Response:
        release = (await _json_object(request)).get("release")
        if release is not None and (isinstance(release, bool) or not isinstance(release, int) or release < 1):
            raise ApiError(400, "'release' must be a positive integer")
        return json_response(await self._manager.rollback(match["name"], release))

    async def _logs(self, request: web.Request, match: re.Match[str]) -> web.Response:
        raw = request.query.get("tail", "200")
        if not raw.isascii() or not raw.isdigit():
            raise ApiError(400, "'tail' must be a non-negative integer")
        tail = min(int(raw), _MAX_LOG_TAIL)
        return json_response({"text": await self._manager.logs(match["name"], tail)})

    async def _set_limits(self, request: web.Request, match: re.Match[str]) -> web.Response:
        """What each app may use, for all guarded ones. Memory counts from an app's next start."""
        body = await _json_object(request)
        for key, (low, high) in _LIMITS.items():
            value = body.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ApiError(400, f"'{key}' must be an integer in {low}-{high}")
        wanted = {key: body[key] for key in _LIMITS}
        if wanted != self._store.limits:
            self._store.limits = wanted
            await self._store.save()
        return json_response(wanted)

    async def _create_preview(self, request: web.Request, match: re.Match[str]) -> web.Response:
        if self._config.publish:
            # Here app ports are reached through ports published when the container is created; a sandbox that is
            # already running cannot have one added, so there is nothing a preview could be routed to.
            raise ApiError(501, PREVIEWS_UNSUPPORTED)
        return json_response(await self._previews.register(await _json_object(request)))

    async def _delete_preview(self, request: web.Request, match: re.Match[str]) -> web.Response:
        if ID_RE.fullmatch(match["id"]):
            await self._previews.remove(match["id"])
        return json_response({"ok": True})

    async def _deploy(self, request: web.Request, match: re.Match[str]) -> web.Response:
        name = validate_name(match["name"])
        manifest, note = parse_manifest_header(request.headers.get("X-Stoa-Manifest"))
        if manifest.kind == "service":
            await self._manager.require_docker()  # fail before accepting a large upload
        limit, room = self._config.max_upload_bytes, self._config.max_extract_bytes
        if self._config.guarded:
            if not self._config.apps_url:
                raise ApiError(503, "this install has no address for apps (WARDROOM_APPS_URL)")
            limit, room = (min(size, self._store.limits["disk_mb"] * 1_048_576) for size in (limit, room))
        if request.content_length is not None and request.content_length > limit:
            raise ApiError(413, f"upload is larger than the {limit // (1024 * 1024)} MB limit")
        scratch = self._config.tmp_dir
        scratch.mkdir(parents=True, exist_ok=True)
        tag = secrets.token_hex(8)
        upload, staged = scratch / f"upload-{tag}.tar.gz", scratch / f"release-{tag}"
        try:
            await _receive(request, upload, limit)
            await asyncio.to_thread(
                extract_archive, upload, staged, max_bytes=room, max_files=self._config.max_files
            )
            return json_response(await self._manager.deploy(name, manifest, note, staged))
        finally:
            await asyncio.to_thread(_cleanup, upload, staged)


def _as_signed(request: web.Request, digest: str) -> None:
    if "X-Stoa-Sign" in request.headers and request.headers.get("X-Stoa-Body") != digest:
        raise ApiError(400, "the request body is not the one that was signed")


async def _receive(request: web.Request, destination: Path, limit: int) -> None:
    """Stream the request body to `destination`, refusing to read more than `limit` bytes."""
    loop = asyncio.get_running_loop()
    received, digest = 0, hashlib.sha256()
    with open(destination, "wb") as handle:
        async for chunk in request.content.iter_chunked(_UPLOAD_CHUNK):
            received += len(chunk)
            digest.update(chunk)
            if received > limit:
                raise ApiError(413, f"upload is larger than the {limit // (1024 * 1024)} MB limit")
            await loop.run_in_executor(None, handle.write, chunk)
    _as_signed(request, digest.hexdigest())
    if received == 0:
        raise ApiError(400, "request body is empty; expected a gzip tarball of the app directory")


def _cleanup(upload: Path, staged: Path) -> None:
    upload.unlink(missing_ok=True)
    shutil.rmtree(staged, ignore_errors=True)


async def _json_object(request: web.Request) -> dict[str, Any]:
    """The request body as a JSON object; an empty body counts as ``{}``."""
    raw = await request.read()
    _as_signed(request, hashlib.sha256(raw).hexdigest())
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "request body is not valid JSON") from None
    if not isinstance(body, dict):
        raise ApiError(400, "request body must be a JSON object")
    return body
