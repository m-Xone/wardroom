"""Preview routes: ``p-<id>.localhost`` -> a port inside a running agent sandbox container."""

from __future__ import annotations

import re
import secrets
import string
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import Config
from .errors import ApiError
from .manifest import PREVIEW_PREFIX
from .state import PreviewRecord, Store, utcnow

SANDBOX_NAME_RE = re.compile(r"^wardroom-sbx-[a-z0-9_-]+$")
SANDBOX_FILTER = "name=wardroom-sbx-"
ID_RE = re.compile(r"^[a-z0-9]{6,8}$")
_ID_ALPHABET = string.ascii_lowercase + string.digits
_ID_LENGTH = 8
_MAX_LABEL_CHARS = 200
MAX_PER_SANDBOX = 20  # guarded
#: A preview younger than this is never garbage-collected (its sandbox may still be coming up).
GC_GRACE = timedelta(seconds=60)


class Previews:
    def __init__(self, config: Config, store: Store) -> None:
        self._config = config
        self._store = store

    def get(self, preview_id: str) -> PreviewRecord | None:
        record = self._store.previews.get(preview_id)
        return record if record is not None and record["guarded"] == self._config.guarded else None

    def describe(self, record: PreviewRecord) -> dict[str, Any]:
        return {"id": record["id"], "url": self._config.url_for(PREVIEW_PREFIX + record["id"])}

    async def register(self, body: dict[str, Any]) -> dict[str, Any]:
        """Create the route for (container, port), or return the existing one."""
        container, port, label = body.get("container"), body.get("port"), body.get("label")
        if not isinstance(container, str) or not SANDBOX_NAME_RE.fullmatch(container) or len(container) > 128:
            raise ApiError(400, "'container' must be the name of a Wardroom sandbox container (wardroom-sbx-...)")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ApiError(400, "'port' must be an integer in 1-65535")
        if label is not None and (not isinstance(label, str) or len(label) > _MAX_LABEL_CHARS):
            raise ApiError(400, f"'label' must be a string of at most {_MAX_LABEL_CHARS} characters")
        record = next(
            (r for r in self._store.previews.values()
             if r["container"] == container and r["port"] == port and r["guarded"] == self._config.guarded), None
        )  # fmt: skip
        if record is None:
            if self._config.guarded and sum(r["container"] == container for r in self._store.previews.values()) >= MAX_PER_SANDBOX:
                raise ApiError(409, f"a sandbox can have {MAX_PER_SANDBOX} previews at a time")
            preview_id = _new_id(self._store.previews)
            record = PreviewRecord(id=preview_id, container=container, port=port, label=label or "", created_at=utcnow(),
                                   guarded=self._config.guarded)  # fmt: skip
            self._store.previews[preview_id] = record
        elif label is not None:
            record["label"] = label
        await self._store.save()
        return self.describe(record)

    async def remove(self, preview_id: str) -> None:
        """Delete a route. Removing one that is already gone is not an error."""
        if self._store.previews.pop(preview_id, None) is not None:
            await self._store.save()

    async def collect(self, existing_containers: set[str]) -> list[str]:
        """Drop routes whose sandbox container no longer exists; returns the removed ids."""
        cutoff = (datetime.now(timezone.utc) - GC_GRACE).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        stale = [
            record["id"]
            for record in self._store.previews.values()
            if record["container"] not in existing_containers and record["created_at"] < cutoff
        ]
        for preview_id in stale:
            del self._store.previews[preview_id]
        if stale:
            await self._store.save()
        return stale


def _new_id(taken: dict[str, PreviewRecord]) -> str:
    while True:
        candidate = "".join(secrets.choice(_ID_ALPHABET) for _ in range(_ID_LENGTH))
        if candidate not in taken:
            return candidate
