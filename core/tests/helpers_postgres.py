"""The same tests over a PostgreSQL server: WARDROOM_TEST_POSTGRES is the address of one, as a user who may make databases and roles.

Every data folder of a test gets a database of its own, which is there again when the test opens the folder again. Wardroom signs in as a
user without rights beyond its databases, as it should where people use it: a superuser would go past every rule about who may read what.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

URL = os.environ.get("WARDROOM_TEST_POSTGRES", "")
USER = "wardroom_test"


class Databases:
    def __init__(self) -> None:
        import psycopg
        from psycopg import errors
        self.admin = psycopg.connect(URL, autocommit=True)
        self.prefix = f"wr_{os.getpid()}_"
        self.made: dict[str, str] = {}
        self.open: list = []
        for role, rights in (("wardroom_reader", "NOLOGIN"), (USER, "LOGIN PASSWORD 'for tests only'")):
            try:
                self.admin.execute(f"CREATE ROLE {role} {rights}")
            except (errors.DuplicateObject, errors.UniqueViolation):          # from before, or by a run beside this one
                pass
        try:
            self.admin.execute(f"GRANT wardroom_reader TO {USER}")
        except errors.InternalError:                     # "tuple concurrently updated": the run beside this one did it
            pass
        self.template = self.prefix + "template"
        self.admin.execute(f"CREATE DATABASE {self.template} OWNER {USER}")
        self.templated = False

    def address(self, name: str) -> str:
        from psycopg.conninfo import make_conninfo
        return make_conninfo(URL, dbname=name, user=USER, password="for tests only")

    def of(self, path: Path) -> str:
        """The address of the database that stands for this file."""
        key = str(path.resolve())
        if key not in self.made:
            name = self.prefix + hashlib.sha256(key.encode()).hexdigest()[:16]
            if not self.templated:
                self._fill_template(path)
            self.admin.execute(f"CREATE DATABASE {name} OWNER {USER} TEMPLATE {self.template}")
            self.made[key] = name
        return self.address(self.made[key])

    def _fill_template(self, path: Path) -> None:
        from wardroom import postgres, upgrade
        from wardroom.db import DB
        DB.plain_init(DB.__new__(DB), path, self.address(self.template))
        assert upgrade.VERSION and postgres
        self.admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s", (self.template,))
        self.templated = True

    def forget(self) -> None:
        """After a test: what it left open is closed, and its databases go."""
        for db in self.open:
            db.close()
        self.open.clear()
        for name in self.made.values():
            self.admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        self.made.clear()

    def end(self) -> None:
        self.forget()
        self.admin.execute(f"DROP DATABASE IF EXISTS {self.template} WITH (FORCE)")
        self.admin.close()


def take_over(databases: Databases) -> None:
    """From here on `DB(path)` is a database on the server."""
    from wardroom import postgres
    from wardroom.db import DB
    if hasattr(DB, "plain_init"):
        return
    DB.plain_init = DB.__init__
    server = postgres.Server.__init__

    def init(self, path: Path, url: str = "", password_file: str = "") -> None:
        DB.plain_init(self, path, url or databases.of(path), password_file)
        databases.open.append(self)

    def not_alone(self, url: str, password_file: str = "", *, alone: bool = False) -> None:         # tests of a restart leave the first one open
        server(self, url, password_file, alone=alone)
    from wardroom.app import App
    app = App.__init__

    def plain_app(self, cfg) -> None:
        if cfg.encryption:
            pytest.skip("encrypted, which a database on a server cannot be yet")
        app(self, cfg)
    App.__init__ = plain_app
    DB.__init__ = init
    postgres.Server.__init__ = not_alone
