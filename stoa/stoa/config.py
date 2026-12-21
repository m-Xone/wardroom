"""Runtime configuration, read once from the environment."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import aiohttp

_MIB = 1024 * 1024
_DOCKER_ARG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]*$")

#: ``STOA_RUNTIME`` values with a meaning of their own; anything else names a runtime registered with the engine.
RUNTIME_AUTO = "auto"  # gVisor when the engine has it, otherwise the engine's default runtime
RUNTIME_DEFAULT = "default"  # the engine's default runtime (no ``--runtime`` argument)
RUNTIME_GVISOR = "runsc"


class ConfigError(ValueError):
    """The environment holds a value Stoa cannot run with."""


def default_home(name: str, *, platform: str | None = None, env: Mapping[str, str] | None = None,
                 home: Path | None = None) -> Path:  # fmt: skip
    """Where state lives when ``STOA_HOME`` is not set. `name` is ``stoa`` (or ``wardroom``).

    Linux: ``~/.local/share/<name>``. macOS: ``~/Library/Application Support/<Name>``. Windows:
    ``%LOCALAPPDATA%\\<Name>``. ``ops/wardroomctl.py`` and ``core/wardroom/config.py`` compute the same paths.
    """
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    if platform == "win32":
        return Path(env.get("LOCALAPPDATA") or home / "AppData" / "Local") / name.capitalize()
    if platform == "darwin":
        return home / "Library" / "Application Support" / name.capitalize()
    return home / ".local" / "share" / name


def resolve_engine(configured: str | None, which: Callable[[str], str | None] = shutil.which) -> str:
    """The container engine CLI to run: ``STOA_DOCKER`` if set, else ``docker``, else ``podman`` when only that exists."""
    if configured:
        return configured
    if which("docker") is None and which("podman") is not None:
        return "podman"
    return "docker"


def default_publish(platform: str, engine: str) -> bool:
    """Whether app ports must be published on loopback because container addresses are not reachable from here.

    True on macOS and Windows (containers live in the engine's Linux VM), and for Podman on any host (its
    rootless containers are not addressable from the host either). ``STOA_PUBLISH=0|1`` overrides.
    """
    return platform in ("darwin", "win32") or _engine_name(engine) == "podman"


def _engine_name(engine: str) -> str:
    name = os.path.basename(engine.replace("\\", "/")).lower()
    return name.removesuffix(".exe")


@dataclass(frozen=True)
class Config:
    home: Path
    bind: str = "127.0.0.1"
    port: int = 7800
    public_port: int = 7800
    image: str = "wardroom-sandbox:latest"
    #: ``auto`` | ``default`` | the name of a runtime registered with the engine (see `apps.choose_runtime`).
    runtime: str = RUNTIME_AUTO
    network: str = "stoa-apps"
    docker_bin: str = "docker"
    #: Reach app containers through a port published on loopback instead of the container's own address.
    publish: bool = False
    max_upload_bytes: int = 512 * _MIB
    #: Upper bound on what one release may expand to on disk.
    max_extract_bytes: int = 2048 * _MIB
    max_files: int = 50_000
    keep_releases: int = 5
    #: How long a freshly started service may take to accept connections before the deploy fails.
    health_timeout: float = 120.0
    health_interval: float = 1.0
    monitor_interval: float = 5.0
    #: An install that people sign in to: Wardroom is asked who may open each app (gate.py), and nothing else is served.
    guarded: bool = False
    apps_url: str = ""  # guarded: apps are at <name>.<this host>. Without it none is served at all.
    wardroom_url: str = ""  # where browsers reach Wardroom
    core_url: str = "http://127.0.0.1:7700"  # and where this service does
    gate_fresh: float = 2.0  # seconds an answer about a visitor is used, and between looks at an open connection
    gate_stale: float = 10.0  # how long a yes lasts while Wardroom does not answer

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        env = os.environ if env is None else env
        home = Path(env.get("STOA_HOME") or default_home("stoa", env=env))
        home = Path(os.path.abspath(home.expanduser()))
        if os.name == "posix" and ":" in str(home):
            raise ConfigError("STOA_HOME must not contain ':' (it is used in docker volume specs)")
        port = _int(env, "STOA_PORT", 7800, 1, 65535)
        upload_mb = _int(env, "STOA_MAX_UPLOAD_MB", 512, 1, 1024 * 1024)
        engine = resolve_engine(env.get("STOA_DOCKER"))
        return cls(
            home=home,
            bind=env.get("STOA_BIND") or "127.0.0.1",
            port=port,
            public_port=_int(env, "STOA_PUBLIC_PORT", port, 1, 65535),
            image=_docker_arg(env, "STOA_IMAGE", "wardroom-sandbox:latest"),
            runtime=_docker_arg(env, "STOA_RUNTIME", RUNTIME_AUTO),
            network=_docker_arg(env, "STOA_NETWORK", "stoa-apps"),
            docker_bin=engine,
            publish=_flag(env, "STOA_PUBLISH", default_publish(sys.platform, engine)),
            max_upload_bytes=upload_mb * _MIB,
            max_extract_bytes=upload_mb * _MIB * 4,
            health_timeout=float(_int(env, "STOA_HEALTH_TIMEOUT", 120, 1, 3600)),
            **_guard(env),
        )

    @property
    def apps_dir(self) -> Path:
        return self.home / "apps"

    @property
    def tmp_dir(self) -> Path:
        return self.home / "tmp"

    @property
    def state_path(self) -> Path:
        return self.home / "state.json"

    @property
    def token_path(self) -> Path:
        return self.home / "token"

    @property
    def gate_key_path(self) -> Path:
        return self.home / "gate-key"

    @property
    def resolv_conf_path(self) -> Path:
        return self.home / "resolv.conf"

    def app_dir(self, name: str) -> Path:
        return self.apps_dir / name

    def release_dir(self, name: str, n: int) -> Path:
        return self.apps_dir / name / "releases" / str(n)

    def data_dir(self, name: str) -> Path:
        return self.apps_dir / name / "data"

    def url_for(self, label: str) -> str:
        """Public URL of the app or preview with this label."""
        if self.guarded:
            scheme, _, host = self.apps_url.partition("://")
            return f"{scheme}://{label}.{host}/"
        port = "" if self.public_port == 80 else f":{self.public_port}"
        return f"http://{label}.localhost{port}/"


def _guard(env: Mapping[str, str]) -> dict[str, Any]:
    """The settings of an install with sign-in, which are Wardroom's own (docs/SHARED.md). It checks them more closely."""
    if not (env.get("WARDROOM_OIDC_ISSUER") or "").strip():
        return {}
    if tuple(int(n) for n in re.findall(r"\d+", aiohttp.__version__)[:3]) < (3, 14, 5):
        raise ConfigError(f"aiohttp {aiohttp.__version__} is too old for apps of several people: it keeps messages without end in memory. Install ops/requirements.txt")
    apps, public = _origin(env, "WARDROOM_APPS_URL"), _origin(env, "WARDROOM_PUBLIC_URL")
    if apps and not public:
        raise ConfigError("WARDROOM_APPS_URL needs WARDROOM_PUBLIC_URL, where people are sent to sign in")
    core = f"http://127.0.0.1:{_int(env, 'WARDROOM_PORT', 7700, 1, 65535)}"
    return {"guarded": True, "apps_url": apps, "wardroom_url": public, "core_url": (env.get("STOA_CORE_URL") or core).rstrip("/")}


def _origin(env: Mapping[str, str], key: str) -> str:
    value = (env.get(key) or "").strip().rstrip("/").lower()
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        fine = parts.scheme == "https" or (parts.scheme == "http" and parts.hostname == "localhost")
        fine = fine and value == f"{parts.scheme}://{parts.hostname}" + (f":{parts.port}" if parts.port else "")
    except ValueError:
        fine = False
    if not fine:
        raise ConfigError(f"{key} must be an https address without a path (http is accepted for localhost only), got {value!r}")
    return value.removesuffix(":443" if parts.scheme == "https" else ":80")


def ensure_resolv_conf(config: Config) -> Path:
    """Write the resolv.conf that app containers mount (see docker.run_args). ``STOA_DNS`` overrides the servers."""
    servers = [s.strip() for s in os.environ.get("STOA_DNS", "1.1.1.1,8.8.8.8").split(",") if s.strip()]
    config.home.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = "".join(f"nameserver {server}\n" for server in servers) + "options timeout:2 attempts:2\n"
    path = config.resolv_conf_path
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(0o644)
    return path


def load_or_create_token(config: Config, path: Path | None = None) -> str:
    """Return the admin token, creating ``$STOA_HOME/token`` (mode 0600) when it is missing. Or another secret at `path`."""
    config.home.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = path or config.token_path
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        token = path.read_text(encoding="utf-8").strip()
        if not token:
            raise ConfigError(f"{path} exists but is empty; delete it to have a new token generated")
        return token
    token = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token)
    return token


def _int(env: Mapping[str, str], key: str, default: int, low: int, high: int) -> int:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from None
    if not low <= value <= high:
        raise ConfigError(f"{key} must be between {low} and {high}, got {value}")
    return value


def _flag(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = (env.get(key) or "").strip().lower()
    if raw == "":
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{key} must be 0 or 1, got {raw!r}")


def _docker_arg(env: Mapping[str, str], key: str, default: str) -> str:
    value = env.get(key) or default
    if not _DOCKER_ARG.fullmatch(value):
        raise ConfigError(f"{key} is not a valid docker identifier: {value!r}")
    return value
