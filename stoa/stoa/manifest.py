"""App names and release manifests: strict validation of everything a deploy declares."""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from typing import Any

from .errors import ApiError

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,38}[a-z0-9]$")
RESERVED_NAMES = frozenset({"stoa", "www", "api", "localhost"})
PREVIEW_PREFIX = "p-"

ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: Variables Stoa sets itself; a manifest may not override them.
RESERVED_ENV = frozenset({"PORT", "STOA_APP", "STOA_DATA_DIR"})

MAX_MANIFEST_BYTES = 32 * 1024
MAX_COMMAND_CHARS = 4096
MAX_ENV_VARS = 64
MAX_ENV_KEY_CHARS = 128
MAX_ENV_VALUE_CHARS = 8192
MAX_DESCRIPTION_CHARS = 2000
MAX_NOTE_CHARS = 500
MAX_THREAD_ID_CHARS = 128

_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")
_FIELDS = frozenset({"kind", "start", "install", "port", "env", "spa", "description", "thread_id", "note"})
_SERVICE_ONLY = ("start", "install", "port", "env")


class ManifestError(ApiError):
    def __init__(self, message: str) -> None:
        super().__init__(400, message)


@dataclass(frozen=True)
class Manifest:
    kind: str
    start: str | None = None
    install: str | None = None
    port: int | None = None
    env: dict[str, str] = field(default_factory=dict)
    spa: bool = False
    description: str = ""
    thread_id: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "start": self.start,
            "install": self.install,
            "port": self.port,
            "env": dict(self.env),
            "spa": self.spa,
            "description": self.description,
            "thread_id": self.thread_id,
        }


def validate_name(name: str) -> str:
    """Return `name` if it is an acceptable app name, else raise `ManifestError`."""
    if not NAME_RE.fullmatch(name):
        raise ManifestError(
            "invalid app name: use 3-40 characters, lowercase letters, digits and '-', "
            "starting with a letter and ending with a letter or digit"
        )
    if name in RESERVED_NAMES or name.startswith(PREVIEW_PREFIX):
        raise ManifestError(f"app name {name!r} is reserved")
    return name


def parse_manifest_header(value: str | None) -> tuple[Manifest, str]:
    """Decode the ``X-Stoa-Manifest`` header (base64url of a JSON object) into a manifest and a release note."""
    if not value:
        raise ManifestError("missing X-Stoa-Manifest header")
    value = value.strip()
    if not _B64URL_RE.fullmatch(value):
        raise ManifestError("X-Stoa-Manifest is not valid base64url")
    try:
        raw = base64.urlsafe_b64decode(value.rstrip("=") + "=" * (-len(value.rstrip("=")) % 4))
    except (binascii.Error, ValueError):
        raise ManifestError("X-Stoa-Manifest is not valid base64url") from None
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"manifest is larger than {MAX_MANIFEST_BYTES} bytes")
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ManifestError("X-Stoa-Manifest does not decode to UTF-8 JSON") from None
    return parse_manifest(document)


def parse_manifest(document: Any) -> tuple[Manifest, str]:
    """Validate a decoded manifest. Returns the normalised manifest and the release note."""
    if not isinstance(document, dict):
        raise ManifestError("manifest must be a JSON object")
    unknown = sorted(set(document) - _FIELDS)
    if unknown:
        raise ManifestError(f"unknown manifest field(s): {', '.join(unknown)}")

    kind = document.get("kind")
    if kind not in ("static", "service"):
        raise ManifestError("manifest 'kind' is required and must be 'static' or 'service'")

    description = _text(document, "description", MAX_DESCRIPTION_CHARS, multiline=True) or ""
    note = _text(document, "note", MAX_NOTE_CHARS, multiline=True) or ""
    thread_id = _text(document, "thread_id", MAX_THREAD_ID_CHARS, multiline=False) or None
    spa = document.get("spa")
    if spa is not None and not isinstance(spa, bool):
        raise ManifestError("manifest 'spa' must be a boolean")

    if kind == "static":
        for key in _SERVICE_ONLY:
            if document.get(key) not in (None, "", {}):
                raise ManifestError(f"manifest '{key}' is only valid for service apps")
        return Manifest(kind="static", spa=bool(spa), description=description, thread_id=thread_id), note

    if spa:
        raise ManifestError("manifest 'spa' is only valid for static apps")
    start = _text(document, "start", MAX_COMMAND_CHARS, multiline=True)
    if not start or not start.strip():
        raise ManifestError("manifest 'start' is required for service apps")
    install = _text(document, "install", MAX_COMMAND_CHARS, multiline=True)
    if install is not None and not install.strip():
        install = None
    port = document.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ManifestError("manifest 'port' is required for service apps and must be an integer in 1-65535")
    manifest = Manifest(
        kind="service",
        start=start,
        install=install,
        port=port,
        env=_env(document.get("env")),
        description=description,
        thread_id=thread_id,
    )
    return manifest, note


def _text(document: dict[str, Any], key: str, limit: int, *, multiline: bool) -> str | None:
    value = document.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ManifestError(f"manifest '{key}' must be a string")
    if len(value) > limit:
        raise ManifestError(f"manifest '{key}' is longer than {limit} characters")
    if "\x00" in value or (not multiline and ("\n" in value or "\r" in value)):
        raise ManifestError(f"manifest '{key}' contains forbidden control characters")
    return value


def _env(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ManifestError("manifest 'env' must be an object of string values")
    if len(value) > MAX_ENV_VARS:
        raise ManifestError(f"manifest 'env' has more than {MAX_ENV_VARS} variables")
    env: dict[str, str] = {}
    for key, item in value.items():
        if len(key) > MAX_ENV_KEY_CHARS or not ENV_KEY_RE.fullmatch(key):
            raise ManifestError(f"invalid environment variable name: {key[:MAX_ENV_KEY_CHARS]!r}")
        if key in RESERVED_ENV:
            raise ManifestError(f"environment variable {key} is set by Stoa and cannot be overridden")
        if not isinstance(item, str):
            raise ManifestError(f"environment variable {key} must be a string")
        if len(item) > MAX_ENV_VALUE_CHARS:
            raise ManifestError(f"environment variable {key} is longer than {MAX_ENV_VALUE_CHARS} characters")
        if "\x00" in item or "\n" in item or "\r" in item:
            raise ManifestError(f"environment variable {key} must not contain NUL or newline characters")
        env[key] = item
    return env
