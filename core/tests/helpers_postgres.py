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
REAL_SERVER = None                 # postgres.Server.__init__ as it is
COPIES = os.environ.get("WARDROOM_TEST_COPIES") == "1"       # the application works on a copy and saves it there (saving.py), as it does where people use it


class Databases:
    def __init__(self) -> None:
        import psycopg
        from psycopg import errors
        self.admin = psycopg.connect(URL, autocommit=True)
        self.prefix = f"wr_{os.getpid()}_"
        self.made: dict[str, str] = {}
        self.open: list = []
        self.apps: list = []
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

    def empty(self, path: Path) -> str:
        """A database with nothing in it, for the keys that would be in this file."""
        key = f"{path.resolve()} "
        if key not in self.made:
            name = self.prefix + "k" + hashlib.sha256(key.encode()).hexdigest()[:16]
            self.admin.execute(f"CREATE DATABASE {name} OWNER {USER} TEMPLATE template0")
            self.made[key] = name
        return self.address(self.made[key])

    def _fill_template(self, path: Path) -> None:
        from wardroom import postgres, upgrade
        from wardroom.db import DB
        if COPIES:
            from wardroom import saving
            saving.prepare(postgres.Server(self.address(self.template)))
        else:
            DB.plain_init(DB.__new__(DB), path, self.address(self.template))
        assert upgrade.VERSION and postgres
        self.admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s", (self.template,))
        self.templated = True

    def forget(self) -> None:
        """After a test: what it left open is closed, and its databases go. Every row of a copy has to be on the server as it is there."""
        apps, self.apps = self.apps, []
        try:
            for app in apps:
                self._compare(app)
        finally:
            self._forget()

    def _compare(self, app) -> None:
        from wardroom import saving
        try:
            app.db.conn.execute("SELECT 1")
        except Exception:                                # the test closed it: then there is nothing to compare it with
            app.copy.end()
            return
        if app.db.conn.in_transaction:
            app.db.conn.execute("ROLLBACK")
        app.copy.end()
        if app.copy.saver.trouble:                       # another application of the same test has taken over
            assert isinstance(app.copy.saver.trouble, saving.Fenced), app.copy.saver.trouble
            app.db.close()
            return
        there = app.copy.server._open()
        try:
            if there.execute("SELECT worker FROM wr_worker").fetchone()[0] != app.copy.saver.worker:         # as above, and it had nothing to save since
                return
            for table in app.copy.saver._shape:              # not one that the test has made for itself
                names, by_id = saving.columns(app.db.conn, table)
                cols = ", ".join(names if by_id else ["rowid", *names])
                order = "id" if by_id else "rowid"
                here = [tuple(r) for r in app.db.conn.execute(f"SELECT {cols} FROM main.{table} ORDER BY {order}")]
                saved = [tuple(r) for r in there.execute(f"SELECT {cols} FROM main.{table} ORDER BY {order}")]
                assert here == saved, (table, [r for r in here if r not in saved][:2], [r for r in saved if r not in here][:2])
        finally:
            there.close()
            app.db.close()

    def _forget(self) -> None:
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
    globals()["REAL_SERVER"] = server

    def init(self, path: Path, url: str = "", password_file: str = "") -> None:
        DB.plain_init(self, path, url or databases.of(path), password_file)
        databases.open.append(self)
    DB.on_the_server = init                          # for the tests of postgres.py, which ask the server itself

    def not_alone(self, url: str, password_file: str = "", *, alone: bool = False, patience: int = 10) -> None:         # tests of a restart leave the first one open
        server(self, url, password_file, alone=alone, patience=patience)
    postgres.Server.__init__ = not_alone
    if COPIES:
        work_on_copies(databases)
        return
    from wardroom.app import App
    app = App.__init__

    def plain_app(self, cfg) -> None:
        if cfg.encryption:
            pytest.skip("encrypted, which a database on a server cannot be yet")
        app(self, cfg)
    App.__init__ = plain_app
    DB.__init__ = init


def work_on_copies(databases: Databases) -> None:
    """From here on every application keeps its database on the server, one for each data folder, and works on a copy."""
    from dataclasses import replace

    from wardroom.app import App
    app = App.__init__

    def saved_app(self, cfg) -> None:
        if cfg.encryption and not cfg.encryption.key_database:
            cfg = replace(cfg, encryption=replace(cfg.encryption, key_database=(databases.empty(cfg.encryption.store_path(cfg.home)), "")))
        for before in databases.apps:                    # tests of a restart leave the first one as it is; it saves nothing any more
            if before.cfg.home == cfg.home:
                before.copy.end()
        app(self, cfg if cfg.database_url else replace(cfg, database_url=databases.of(cfg.home)))
        databases.apps.append(self)
    App.__init__ = saved_app


def key_store(databases: Databases):
    """`KeyStore(path)` over a database of its own, for the tests of the keys."""
    from wardroom.crypto.keyserver import ServerKeyStore
    from wardroom.postgres import Server
    return lambda path, create=True: ServerKeyStore(Server(databases.empty(path)), path, create=create)
