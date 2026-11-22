"""Serving a static app straight from its live release directory, strictly confined to it."""

from __future__ import annotations

import asyncio
import mimetypes
import os
from pathlib import Path
from urllib.parse import quote

from aiohttp import web

from . import pages

# Types that matter for web apps, independent of the host's mime database.
_TYPES = {
    ".html": "text/html", ".htm": "text/html", ".css": "text/css", ".js": "text/javascript",
    ".mjs": "text/javascript", ".json": "application/json", ".map": "application/json",
    ".webmanifest": "application/manifest+json", ".wasm": "application/wasm", ".svg": "image/svg+xml",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".avif": "image/avif", ".ico": "image/x-icon", ".txt": "text/plain",
    ".xml": "application/xml", ".csv": "text/csv", ".md": "text/markdown", ".pdf": "application/pdf",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".otf": "font/otf",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mp3": "audio/mpeg", ".wav": "audio/wav",
}  # fmt: skip
_UTF8_TYPES = frozenset({"application/json", "application/manifest+json", "application/xml", "image/svg+xml"})
_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache"}


def content_type(path: Path) -> str:
    kind = _TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if kind.startswith("text/") or kind in _UTF8_TYPES:
        return f"{kind}; charset=utf-8"
    return kind


def html_response(body: str, status: int, headers: dict[str, str] | None = None) -> web.Response:
    """An HTML page that must never be cached or sniffed."""
    response = web.Response(text=body, status=status, content_type="text/html", charset="utf-8")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    response.headers.update(headers or {})
    return response


async def serve_static(request: web.Request, root: Path, *, spa: bool) -> web.StreamResponse:
    """Answer `request` from the files under `root` (GET and HEAD only)."""
    if request.method not in ("GET", "HEAD"):
        return html_response(pages.bad_request_page("This app only serves GET and HEAD."), 405, {"Allow": "GET, HEAD"})
    segments = _segments(request.path)
    if segments is None:
        return _not_found()
    found = await asyncio.to_thread(_locate, root, segments)
    if found is not None and found.is_dir():
        if not request.path.endswith("/"):
            # Built from the validated segments, so the target can never be scheme-relative ("//host").
            location = "/" + "/".join(quote(segment) for segment in segments) + "/"
            if request.query_string:
                location += "?" + request.query_string
            raise web.HTTPMovedPermanently(location, headers={"Cache-Control": "no-cache"})
        found = await asyncio.to_thread(_locate, root, [*segments, "index.html"])
    if (found is None or not found.is_file()) and spa and _wants_page(request, segments):
        found = await asyncio.to_thread(_locate, root, ["index.html"])
    if found is None or not found.is_file():
        return _not_found()
    return web.FileResponse(found, headers={**_HEADERS, "Content-Type": content_type(found)})


def _segments(path: str) -> list[str] | None:
    """Decoded request path as components, or None if it is not a servable path.

    Refuses ``..``, NUL and backslashes, and hidden files (dotfiles) other than ``.well-known``.
    """
    if "\x00" in path or "\\" in path:
        return None
    segments = [segment for segment in path.split("/") if segment not in ("", ".")]
    for segment in segments:
        if segment == ".." or (segment.startswith(".") and segment != ".well-known"):
            return None
    return segments


def _locate(root: Path, segments: list[str]) -> Path | None:
    """Resolve the path fully (following symlinks) and return it only if it still lies inside `root`."""
    real_root = os.path.realpath(root)
    try:
        resolved = os.path.realpath(os.path.join(real_root, *segments), strict=True)
    except (OSError, ValueError):
        return None
    if resolved != real_root and not resolved.startswith(real_root + os.sep):
        return None
    return Path(resolved)


def _wants_page(request: web.Request, segments: list[str]) -> bool:
    """SPA fallback applies to navigations: extension-less paths, or clients that ask for HTML."""
    last = segments[-1] if segments else ""
    return "." not in last or "text/html" in request.headers.get("Accept", "")


def _not_found() -> web.Response:
    return html_response(pages.file_not_found_page(), 404)
