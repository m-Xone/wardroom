"""Process configuration, resolved once from the environment."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]


def default_home(name: str, *, platform: str | None = None, env=None, home: Path | None = None) -> Path:
    """Where durable state lives when WARDROOM_HOME / STOA_HOME are not set. `name` is "wardroom" or "stoa".

    Linux: ~/.local/share/<name>. macOS: ~/Library/Application Support/<Name>. Windows: %LOCALAPPDATA%\\<Name>.
    ops/wardroomctl.py and stoa/stoa/config.py compute the same paths.
    """
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    if platform == "win32":
        return Path(env.get("LOCALAPPDATA") or home / "AppData" / "Local") / name.capitalize()
    if platform == "darwin":
        return home / "Library" / "Application Support" / name.capitalize()
    return home / ".local" / "share" / name


@dataclass(frozen=True)
class Config:
    home: Path                 # durable state: database, thread workspaces, secrets
    web_dir: Path              # static frontend
    bind: str
    port: int
    llm_mode: str              # "live" (Anthropic API) | "mock" (scripted offline provider, for tests and demos)
    stoa_url: str              # app-hosting service, as seen from this process
    stoa_public_url: str       # ... as seen from the user's browser
    stoa_token_path: Path
    docker: str
    sandbox_runtime: str       # OCI runtime for sandboxes: runsc (gVisor). A microVM runtime (kata-fc) drops in here.
    sandbox_image: str
    sandbox_network: str
    sandbox_uid: int
    sandbox_mode: str = "auto"         # auto | gvisor | container | process | off (see sandbox_backends.detect)
    egress_direct: bool | None = None  # WARDROOM_EGRESS_DIRECT: is the firewalled bridge there? None = find out
    sandbox_images: tuple[str, ...] = ()       # besides the default, on a shared install
    database_url: str = ""             # of a database on a PostgreSQL server (postgres.py). "": SQLite, in `home`
    database_password_file: str = ""
    worker_url: str = ""               # this process only answers the web, and hands on to the Wardroom at this address what it cannot answer (web.py)
    encryption: Any = None                     # sealing.Encryption, or None: content is stored as it is
    leave_shared: bool = False                 # make a local install of what was a shared one (App)
    public_url: str = ""        # of a shared install (shared.py): the address browsers use
    apps_url: str = ""          # ... where its hosted apps are: <id>.<this host>. "": there are none (hosting.py)
    oidc: Any = None            # ... and its sign-in provider, an oidc.OidcConfig. None: a local install
    unlock_url: str = ""        # ... and the origin of its unlock service (unlock/), where /auth/unlock hands administrators over. "": none

    @property
    def db_path(self) -> Path:
        """With a database on a server: this worker's working copy of it (saving.py), and never the file of a local install."""
        return self.home / "copy" / "wardroom.db" if self.database_url else self.home / "wardroom.db"

    @property
    def threads_dir(self) -> Path:
        return self.home / "threads"

    @property
    def api_key_path(self) -> Path:
        return self.home / "secrets" / "anthropic_api_key"

    @property
    def auth_token_path(self) -> Path:
        return self.home / "secrets" / "anthropic_auth_token"

    @property
    def env_path(self) -> Path:
        """Environment variables set in Settings (endpoint.py): one JSON object, name -> value, mode 0600."""
        return self.home / "secrets" / "env.json"

    def workspace(self, thread_id: str) -> Path:
        return self.threads_dir / thread_id / "workspace"


def load() -> Config:
    env = os.environ.get
    home = Path(env("WARDROOM_HOME") or default_home("wardroom")).expanduser().resolve()
    stoa_home = Path(env("STOA_HOME") or default_home("stoa")).expanduser()
    shared, apps_url = None, ""
    if env("WARDROOM_OIDC_ISSUER"):
        from .shared import apps_address, from_environment
        shared = from_environment(os.environ)
        apps_url = apps_address(os.environ, shared[0])
    from .sealing import from_environment as encryption_from
    encryption = encryption_from(os.environ, shared=shared is not None)
    from .postgres import address
    database_url, database_password_file = address(os.environ)
    key_database = address(os.environ, "WARDROOM_KEY_DATABASE")
    if key_database[0] and not (database_url and encryption):
        raise ValueError("WARDROOM_KEY_DATABASE_URL is for an encrypted install whose data is on a server: it also needs WARDROOM_DATABASE_URL and WARDROOM_ENCRYPTION.")
    if database_url and encryption:
        if not key_database[0]:
            raise ValueError("With WARDROOM_DATABASE_URL and WARDROOM_ENCRYPTION, the keys belong on a server too, in a database of their own: set WARDROOM_KEY_DATABASE_URL. "
                             "Without them nothing in the other database can be read.")
        encryption = replace(encryption, key_database=key_database)
    worker_url = env("WARDROOM_WORKER_URL", "").rstrip("/")
    if worker_url and not database_url:
        raise ValueError("WARDROOM_WORKER_URL makes this a process that only answers the web. It reads what the worker saves on a server, so it also needs WARDROOM_DATABASE_URL.")
    if worker_url:
        parts = urlsplit(worker_url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.path or parts.query or parts.username:
            raise ValueError("WARDROOM_WORKER_URL has to be the worker's address and nothing else, like http://127.0.0.1:7700")
    stoa_url = env("STOA_URL", "http://127.0.0.1:7800").rstrip("/")
    return Config(
        home=home,
        web_dir=Path(env("WARDROOM_WEB") or REPO_ROOT / "web").resolve(),
        bind=env("WARDROOM_BIND", "127.0.0.1"),
        port=int(env("WARDROOM_PORT", "7700")),
        llm_mode=env("WARDROOM_LLM", "live").lower(),
        stoa_url=stoa_url,
        stoa_public_url=env("STOA_PUBLIC_URL", "http://localhost:7800").rstrip("/"),
        stoa_token_path=stoa_home / "token",
        docker=env("WARDROOM_DOCKER", "docker"),
        sandbox_runtime=env("WARDROOM_SANDBOX_RUNTIME", "runsc"),
        sandbox_image=env("WARDROOM_SANDBOX_IMAGE", "wardroom-sandbox:latest"),
        sandbox_network=env("WARDROOM_SANDBOX_NETWORK", "wardroom-sbx"),
        sandbox_uid=int(env("WARDROOM_SANDBOX_UID", "1000")),
        sandbox_mode=env("WARDROOM_SANDBOX_MODE", "auto").strip().lower() or "auto",
        egress_direct=_flag(env("WARDROOM_EGRESS_DIRECT", "")),
        encryption=encryption,
        database_url=database_url,
        worker_url=worker_url,
        database_password_file=database_password_file,
        leave_shared=bool(_flag(env("WARDROOM_LEAVE_SHARED", ""))),
        sandbox_images=tuple(env("WARDROOM_SANDBOX_IMAGES", "").replace(",", " ").split()),
        public_url=shared[0] if shared else "",
        apps_url=apps_url,
        oidc=shared[1] if shared else None,
        unlock_url=_unlock_url(shared[0]) if shared and env("WARDROOM_UNLOCK_URL") else "",
    )


def _unlock_url(public: str) -> str:
    from .unlock import unlock_origin
    return unlock_origin(os.environ, public)


def _flag(value: str) -> bool | None:
    """'' = not set. Anything that is not clearly a yes counts as no: the stricter reading of a typo."""
    value = value.strip().lower()
    return None if not value else value in ("1", "true", "yes", "on")
