"""Persistent state: one JSON document, rewritten atomically on every change."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypedDict

STATE_VERSION = 1


class ReleaseRecord(TypedDict):
    n: int
    created_at: str
    note: str
    manifest: dict[str, Any]


class AppRecord(TypedDict):
    name: str
    kind: str  # kind of the live release: static | service
    release: int  # number of the live release
    next_release: int  # release numbers are never reused
    releases: list[ReleaseRecord]  # ascending by n
    manifest: dict[str, Any]  # manifest of the live release
    desired: str  # running | stopped -- what the user asked for
    status: str  # running | starting | stopped | crashed | failed -- what is observed
    status_detail: str
    created_at: str
    updated_at: str


class PreviewRecord(TypedDict):
    id: str
    container: str
    port: int
    label: str
    created_at: str


def utcnow() -> str:
    """Current time as the contract's ISO-8601 UTC string with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Store:
    """In-memory state mirrored to disk.

    Mutations happen synchronously on the event loop; `save` snapshots the document on the loop and
    writes it in a worker thread, so a save never observes a half-applied change.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = asyncio.Lock()
        self.apps: dict[str, AppRecord] = {}
        self.previews: dict[str, PreviewRecord] = {}

    @classmethod
    def load(cls, path: Path) -> Store:
        store = cls(path)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return store
        try:
            document = json.loads(raw)
            if document["version"] != STATE_VERSION:
                raise ValueError(f"unsupported state version {document['version']!r}")
            store.apps = dict(document["apps"])
            store.previews = dict(document["previews"])
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"{path} is not a valid Stoa state file ({exc}); refusing to overwrite it") from exc
        return store

    async def save(self) -> None:
        payload = json.dumps(
            {"version": STATE_VERSION, "apps": self.apps, "previews": self.previews},
            indent=1,
            sort_keys=True,
        )
        async with self._lock:
            await asyncio.to_thread(_write_atomic, self._path, payload)


def _write_atomic(path: Path, payload: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    if os.name == "posix":  # make the rename itself durable
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
