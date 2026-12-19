"""What one signed-in user can read.

The API never reads through the engine's database handle. Each user has a read-only connection of their own on which
every table name is a temporary view of that user's rows: SQLite looks in the temporary schema first, so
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

from .db import ADMINS, EVERYONE, LOCAL, user_setting

if TYPE_CHECKING:
    from .app import App

USER_ID = re.compile(r"[a-z0-9_]{1,64}")
MAX_OPEN = 64                  # users whose connection is kept open; the longest unused one is let go
LOCAL_USER = {"id": LOCAL, "role": "admin"}

# One lookup by primary key for each row. `thread_id IN (SELECT ...)` reads as well but is built anew for every row of a
# correlated query, which made searching the feed three times slower.
OF_THREAD = "EXISTS (SELECT 1 FROM main.threads o WHERE o.id={table}.thread_id AND o.owner_id='{me}')"
RULES: dict[str, str] = {
    "threads": "owner_id='{me}'",
    **{t: OF_THREAD for t in ("messages", "agents", "inbox", "missions", "tasks", "bus", "sandboxes", "egress_log", "schedules",
                              "decisions", "workspace_versions", "jobs", "usage_log")},
    "transcript": "EXISTS (SELECT 1 FROM main.agents a JOIN main.threads o ON o.id=a.thread_id "
                  "WHERE a.id={table}.agent_id AND o.owner_id='{me}')",
    "memory": "owner_id='{me}'", "memory_log": "owner_id='{me}'",
    "memory_events": "EXISTS (SELECT 1 FROM main.memory o WHERE o.id={table}.memory_id AND o.owner_id='{me}')",
    "events": "owner_id IN ({audiences})",
    "users": "id='{me}'", "user_settings": "user_id='{me}'", "usage_daily": "user_id='{me}'",
    # The install's settings, which reading code needs (limits, for one). What of them a user is shown is up to the route.
    "settings": "1"}


def audiences(user: dict) -> tuple[str, ...]:
    """Whose live events this user gets."""
    return (user["id"], EVERYONE, *((ADMINS,) if user["role"] == "admin" else ()))


class ReadDB:
    """The reading half of `db.DB`, over one user's rows. It has no way to write, and SQLite refuses to as well."""

    def __init__(self, path: Path, user: dict):
        if not USER_ID.fullmatch(user["id"]):         # it becomes part of the views' text
            raise ValueError("not a user id")
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA temp_store=MEMORY")
        words = {"me": user["id"], "audiences": ",".join(f"'{a}'" for a in audiences(user))}
        for (table,) in self.conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'").fetchall():
            if table.startswith("sqlite_"):
                continue
            # `rowid` is spelled out because a view has none of its own, and readers order by it.
            self.conn.execute(f"CREATE TEMP VIEW {table} AS SELECT rowid AS rowid, * FROM main.{table} "
                              f"WHERE {RULES.get(table, '0').format(table=table, **words)}")
        self.conn.execute("PRAGMA query_only=ON")

    @staticmethod
    def _dict(row: sqlite3.Row) -> dict:
        out = dict(row)
        out.pop("rowid", None)          # there only because of the view
        return out

    def all(self, sql: str, *params: Any) -> list[dict]:
        return [self._dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def one(self, sql: str, *params: Any) -> dict | None:
        row = self.conn.execute(sql, params).fetchone()
        return self._dict(row) if row else None

    def val(self, sql: str, *params: Any) -> Any:
        row = self.conn.execute(sql, params).fetchone()
        return row[0] if row else None

    def get_setting(self, key: str, default: Any = None) -> Any:
        raw = self.val("SELECT value FROM settings WHERE key=?", key)
        return json.loads(raw) if raw is not None else default

    def get_user_setting(self, user_id: str | None, key: str, default: Any = None) -> Any:
        return user_setting(self, user_id, key, default)


class Viewer:
    """The application as one user sees it: enough of `App` for the reading code, over that user's rows alone."""

    def __init__(self, core: "App", user: dict):
        from .feed import Feed
        from .lineage import Lineage
        from .store import Store
        self.user = user
        self.id = user["id"]
        self.db = ReadDB(core.cfg.db_path, user)
        self.store = Store(self.db, None)
        egress = core.sandboxes.egress
        self.sandboxes = SimpleNamespace(egress=SimpleNamespace(
            blocked=lambda thread_id=None: egress.blocked(thread_id, db=self.db),
            log_rows=lambda *args: egress.log_rows(*args, db=self.db)))
        self.lineage = Lineage(self)
        self.feed = Feed(self)

    def close(self) -> None:
        self.db.conn.close()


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

    def close(self) -> None:
        while self._open:
            self._open.popitem()[1].close()
