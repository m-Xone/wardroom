"""What one signed-in user can read: what is in the namespaces they are a member of (namespaces.py).

The API never reads through the engine's database handle. Each user has a read-only connection of their own on which
every table name is a temporary view of those rows: SQLite looks in the temporary schema first, so
`SELECT * FROM agents` there cannot return anybody else's agent, whatever the query around it does or forgets. The
same reading code (store, feed, lineage) therefore serves the engine and the API unchanged.

Writing goes through the engine, after the route's guard (routes.py) has found the record in the caller's view.

A table without a rule below reads as empty, and a test fails until it has one.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from . import postgres
from .crypto import CryptoError, KMSUnavailable
from .db import ADMINS, EVERYONE, LOCAL, user_setting

if TYPE_CHECKING:
    from .app import App
    from .db import DB
    from .sealing import Seal

USER_ID = re.compile(r"[a-z0-9_]{1,64}")
MAX_OPEN = 64                  # users whose connection is kept open; the longest unused one is let go
LOCAL_USER = {"id": LOCAL, "role": "admin"}

# One lookup by primary key for each row. `thread_id IN (SELECT ...)` reads as well but is built anew for every row of a
# correlated query, which made searching the feed three times slower.
THREAD = "main.threads o JOIN main.members n ON n.user_id='{me}' AND n.namespace_id=o.namespace_id"
OF_THREAD = f"EXISTS (SELECT 1 FROM {THREAD} WHERE o.id={{table}}.thread_id)"
IN_NAMESPACE = "EXISTS (SELECT 1 FROM main.members n WHERE n.user_id='{me}' AND n.namespace_id={table}.namespace_id)"
RULES: dict[str, str] = {
    "threads": IN_NAMESPACE,
    **{t: OF_THREAD for t in ("messages", "agents", "inbox", "missions", "tasks", "sandboxes", "egress_log", "schedules",
                              "decisions", "workspace_versions", "jobs", "usage_log", "watch_signals", "watch_findings", "watch_log")},
    "bus": f"EXISTS (SELECT 1 FROM {THREAD} WHERE o.id IN ({{table}}.thread_id, {{table}}.other_thread_id))",
    "transcript": f"EXISTS (SELECT 1 FROM main.agents a CROSS JOIN {THREAD} WHERE o.id=a.thread_id AND a.id={{table}}.agent_id)",
    "memory": IN_NAMESPACE, "memory_log": IN_NAMESPACE, "requests": IN_NAMESPACE, "goals": IN_NAMESPACE, "goal_parts": IN_NAMESPACE, "members": IN_NAMESPACE,
    "apps": f"(gone_at IS NULL AND {IN_NAMESPACE})",
    "app_people": "EXISTS (SELECT 1 FROM main.apps o JOIN main.members n ON n.user_id='{me}' AND n.namespace_id=o.namespace_id WHERE o.id={table}.app_id)",
    "memory_events": "EXISTS (SELECT 1 FROM main.memory o JOIN main.members n ON n.user_id='{me}' AND n.namespace_id=o.namespace_id WHERE o.id={table}.memory_id)",
    "namespaces": "EXISTS (SELECT 1 FROM main.members n WHERE n.user_id='{me}' AND n.namespace_id={table}.id)",
    "events": "(owner_id IN ({audiences}) OR EXISTS (SELECT 1 FROM main.members n WHERE n.user_id='{me}' AND n.namespace_id={table}.owner_id))",
    # oneself, and whoever one shares a namespace with
    "users": "(id='{me}' OR EXISTS (SELECT 1 FROM main.members n JOIN main.members k ON k.namespace_id=n.namespace_id "
             "WHERE n.user_id='{me}' AND k.user_id={table}.id))",
    "user_settings": "user_id='{me}'", "thread_reads": "user_id='{me}'", "sessions": "user_id='{me}'", "visits": "user_id='{me}'", "app_told": "user_id='{me}'", "usage_daily": "user_id='{me}'",
    "own_keys": "0",               # not even one's own: whether there is one is all that anybody is told (own_keys.py)
    "watch_decoys": "0",           # what the decoy of a workspace is, nobody is told (decoys.py)
    "legal_holds": "0", "people_log": "0",         # for administrators, whom the engine tells (departures.py)
    # what the unlock service told the members of a namespace, and administrators of an emergency unlock (unlock/)
    "access_notices": f"({IN_NAMESPACE} OR audience IN ({{audiences}}))",
    "unlock_tickets": "0",          # for the unlock service, which reads them from the file
    # The install's settings, which reading code needs (limits, for one). What of them a user is shown is up to the route.
    "settings": "1"}


def audiences(user: dict) -> tuple[str, ...]:
    """Whose live events this user gets, besides those of the namespaces they are in at the time."""
    return (user["id"], EVERYONE, *((ADMINS,) if user["role"] == "admin" else ()))


class ReadDB:
    """The reading half of `db.DB`, over one user's rows. It has no way to write, and SQLite refuses to as well."""

    def __init__(self, path: Path, user: dict, seal: Seal | None = None):
        if not USER_ID.fullmatch(user["id"]):         # it becomes part of the views' text
            raise ValueError("not a user id")
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA temp_store=MEMORY")
        self.seal = seal
        if seal:
            self.conn.create_function("wr_open", -1, seal.read)
        words = {"me": user["id"], "audiences": ",".join(f"'{a}'" for a in audiences(user))}
        for (table,) in self.conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'").fetchall():
            if table.startswith("sqlite_"):
                continue
            # `rowid` is spelled out because a view has none of its own, and readers order by it.
            have = [r["name"] for r in self.conn.execute(f"PRAGMA main.table_info({table})").fetchall()] if seal else []
            rule = RULES.get(table, "0").format(table=table, **words)
            self.conn.execute(f"CREATE TEMP VIEW {table} AS SELECT {seal.columns(table, have, rule) if seal else 'rowid AS rowid, *'} FROM main.{table} WHERE {rule}")
        self.conn.execute("PRAGMA query_only=ON")

    def close(self) -> None:
        self.conn.close()

    @staticmethod
    def _dict(row: sqlite3.Row) -> dict:
        out = dict(row)
        out.pop("rowid", None)          # there only because of the view
        return out

    def _ask(self, sql: str, params: tuple, fetch: str) -> Any:
        try:
            return getattr(self.conn.execute(sql, params), fetch)()
        except sqlite3.OperationalError as e:
            raise (self.seal.explain(e) if self.seal else e) from None

    def all(self, sql: str, *params: Any) -> list[dict]:
        return [self._dict(r) for r in self._ask(sql, params, "fetchall")]

    def one(self, sql: str, *params: Any) -> dict | None:
        row = self._ask(sql, params, "fetchone")
        return self._dict(row) if row else None

    def val(self, sql: str, *params: Any) -> Any:
        row = self._ask(sql, params, "fetchone")
        return row[0] if row else None

    def agent(self, agent_id: str) -> dict | None:
        """As `db.DB.agent`. Nothing is remembered here: a reader is not told of changes."""
        return self.one("SELECT * FROM agents WHERE id=?", agent_id)

    def get_setting(self, key: str, default: Any = None) -> Any:
        raw = self.val("SELECT value FROM settings WHERE key=?", key)
        return json.loads(raw) if raw is not None else default

    def get_user_setting(self, user_id: str | None, key: str, default: Any = None) -> Any:
        return user_setting(self, user_id, key, default)


class ServerReadDB(postgres.ReadDB, ReadDB):
    """The same over a PostgreSQL server, which keeps what people may see apart itself (postgres.py)."""


def reading(db: "DB", path: Path, user: dict) -> ReadDB:
    """What `user` may read of the engine's database `db`, which on SQLite is the file at `path`."""
    return ServerReadDB(db.server, user) if db.server else ReadDB(path, user, db.seal)


class Viewer:
    """The application as one user sees it: enough of `App` for the reading code, over that user's rows alone."""

    def __init__(self, core: "App", user: dict):
        from .feed import Feed
        from .lineage import Lineage
        from .store import Store
        self.user = user
        self.id = user["id"]
        self.db = reading(core.db, core.cfg.db_path, user)
        self.store = Store(self.db, None)
        self.store.shared = core.store.shared
        self.store.reader = user["id"]
        egress = core.sandboxes.egress
        self.sandboxes = SimpleNamespace(egress=SimpleNamespace(
            blocked=lambda thread_id=None: egress.blocked(thread_id, db=self.db),
            log_rows=lambda *args: egress.log_rows(*args, db=self.db)))
        self.own_key = lambda: (core.keys.trouble(self.id), core.keys.words(self.id))
        self.resting = lambda: core.db.seal.resting_of(self.db) if core.db.seal else []
        self.unknown_apps = lambda: [u for u in [core.hosting.unknown() if user["role"] == "admin" else None] if u]
        self.reminders = lambda: [*core.watch.reminders(self), *core.care.reminders(user["id"])] if user["role"] == "admin" else []
        self.lineage = Lineage(self)
        self.feed = Feed(self)

    def close(self) -> None:
        self.db.close()


class Viewers:
    def __init__(self, core: "App"):
        self.core = core
        self._open: OrderedDict[tuple[str, str], Viewer] = OrderedDict()

    def of(self, user: dict) -> Viewer:
        key = (user["id"], user["role"])          # a change of role changes what may be read
        viewer = self._open.pop(key, None) or Viewer(self.core, user)
        self._open[key] = viewer
        while len(self._open) > MAX_OPEN:
            self._open.popitem(last=False)          # not closed: a request may still be reading through it
        return viewer

    async def ready(self, user: dict) -> Viewer:
        """`of`, with the keys of the user's namespaces in memory, so that reading does not have to stop and fetch them."""
        if self.core.db.seal:
            for r in self.core.db.all("SELECT namespace_id FROM members WHERE user_id=?", user["id"]):
                try:
                    await self.core.db.seal.warm([r["namespace_id"]])
                except KMSUnavailable:
                    raise
                except CryptoError:
                    pass                 # whoever reads something in there is told; the user's other namespaces are none the worse
        return self.of(user)

    def close(self) -> None:
        while self._open:
            self._open.popitem()[1].close()
