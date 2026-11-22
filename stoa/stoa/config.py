"""Runtime configuration, read once from the environment."""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

_MIB = 1024 * 1024
_DOCKER_ARG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]*$")


class ConfigError(ValueError):
    """The environment holds a value Stoa cannot run with."""


@dataclass(frozen=True)
class Config:
    home: Path
    bind: str = "127.0.0.1"
    port: int = 7800
    public_port: int = 7800
    image: str = "wardroom-sandbox:latest"
    runtime: str = "runsc"
    network: str = "stoa-apps"
    docker_bin: str = "docker"
    max_upload_bytes: int = 512 * _MIB
    #: Upper bound on what one release may expand to on disk.
    max_extract_bytes: int = 2048 * _MIB
    max_files: int = 50_000
    keep_releases: int = 5
    #: How long a freshly started service may take to accept connections before the deploy fails.
    health_timeout: float = 120.0
    health_interval: float = 1.0
    monitor_interval: float = 5.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        env = os.environ if env is None else env
        home = Path(env.get("STOA_HOME") or Path.home() / ".local" / "share" / "stoa")
        home = Path(os.path.abspath(home.expanduser()))
        if os.name == "posix" and ":" in str(home):
            raise ConfigError("STOA_HOME must not contain ':' (it is used in docker volume specs)")
        port = _int(env, "STOA_PORT", 7800, 1, 65535)
        upload_mb = _int(env, "STOA_MAX_UPLOAD_MB", 512, 1, 1024 * 1024)
        return cls(
            home=home,
            bind=env.get("STOA_BIND") or "127.0.0.1",
            port=port,
            public_port=_int(env, "STOA_PUBLIC_PORT", port, 1, 65535),
            image=_docker_arg(env, "STOA_IMAGE", "wardroom-sandbox:latest"),
            runtime=_docker_arg(env, "STOA_RUNTIME", "runsc"),
            network=_docker_arg(env, "STOA_NETWORK", "stoa-apps"),
            docker_bin=env.get("STOA_DOCKER") or "docker",
            max_upload_bytes=upload_mb * _MIB,
            max_extract_bytes=upload_mb * _MIB * 4,
            health_timeout=float(_int(env, "STOA_HEALTH_TIMEOUT", 120, 1, 3600)),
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
    def resolv_conf_path(self) -> Path:
        return self.home / "resolv.conf"

    def app_dir(self, name: str) -> Path:
        return self.apps_dir / name

    def release_dir(self, name: str, n: int) -> Path:
        return self.apps_dir / name / "releases" / str(n)

    def data_dir(self, name: str) -> Path:
        return self.apps_dir / name / "data"

    def url_for(self, label: str) -> str:
        """Public URL of the app or preview served at ``<label>.localhost``."""
        port = "" if self.public_port == 80 else f":{self.public_port}"
        return f"http://{label}.localhost{port}/"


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


def load_or_create_token(config: Config) -> str:
    """Return the admin token, creating ``$STOA_HOME/token`` (mode 0600) when it is missing."""
    config.home.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = config.token_path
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


def _docker_arg(env: Mapping[str, str], key: str, default: str) -> str:
    value = env.get(key) or default
    if not _DOCKER_ARG.fullmatch(value):
        raise ConfigError(f"{key} is not a valid docker identifier: {value!r}")
    return value
