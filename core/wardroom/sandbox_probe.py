"""`python -m wardroom.sandbox_probe`: what kind of sandbox this machine can run, as JSON.

Prints the same object as `sandbox` in GET /api/settings (docs/API.md) and always exits 0, so a launcher can run
it before the service is up and show the user where they stand: which isolation tier is in force, why a
stronger one is not, and what to install to get it. It starts no service and writes nothing; the egress setting
is read from the database if there is one.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

from . import basic, config, postgres
from .egress import Egress
from .sandbox_detect import detect, no_sandbox, report


class _SavedSettings:
    """Read-only access to the settings table of an existing database; every failure reads as 'not set'."""

    def __init__(self, path: Path, url: str = "", password_file: str = ""):
        self.path, self.server = path, (url, password_file)

    def get_setting(self, key: str, default=None):
        if self.server[0]:
            try:
                return next((json.loads(v) for v in postgres.setting(*self.server, key)), default)
            except Exception:         # the driver's own errors, and a server that is not there
                return default
        if not self.path.is_file():
            return default
        try:
            conn = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=2)
            try:
                row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            finally:
                conn.close()
            return json.loads(row[0]) if row else default
        except (sqlite3.Error, ValueError):
            return default


async def probe(cfg: config.Config) -> dict:
    saved = _SavedSettings(cfg.db_path, "" if cfg.db_path.exists() else cfg.database_url, cfg.database_password_file)
    d = await detect(cfg, basic_on=cfg.oidc is None and saved.get_setting(basic.SETTING, False) is True)
    egress = Egress(SimpleNamespace(cfg=cfg, db=saved), SimpleNamespace(cached=lambda: d))
    return report(d, cfg.sandbox_image, egress.facts(d))


def main() -> int:
    try:
        result = asyncio.run(probe(config.load()))
    except Exception as e:      # the launcher must always get an answer it can parse
        d = no_sandbox("auto", "linux", f"The sandbox probe failed ({e.__class__.__name__}: {e}).", "")
        result = report(d, "", {"mode": "allowlist", "configured_mode": None, "default_mode": "allowlist",
                                "direct_available": False, "enforced_by": "none", "detail": d.detail})
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
