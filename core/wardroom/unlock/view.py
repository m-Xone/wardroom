"""What an open unlock shows: the records of one namespace or one thread, read-only, with nothing else in reach.

Three things keep it to that, each enough by itself for what it covers:

  * the connection is the main database opened read-only, with every table shadowed by a view of the rows in scope, as in
    viewer.py. A table that is not listed in KINDS reads as empty: people's settings, their own API keys, sessions,
    events, the install's settings
  * decryption goes through `open_value`, which looks up whose key a value is under before anything is unwrapped and
    refuses every key that is not the namespace's (or, for one thread, that thread's). A query that went wrong would
    find rows it may not show, and fail on them
  * only the columns named in KINDS are ever selected: no details (`meta`), no agent state, no commands of jobs

Files of workspaces are not shown: sandboxes need them in plain text, and a view of them that could be scoped and recorded
file by file is not built yet.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from ..crypto import CryptoError, DecryptError, Keyring, values
from ..crypto.keyring import THREAD

PAGE = 500                      # rows in one answer; `more` says that there are others, which `offset` reaches
# kind -> (table, columns shown, order, what names the record). Only these, and only these columns.
KINDS: dict[str, tuple[str, str, str, str]] = {
    "threads": ("threads", "id, title, created_at, updated_at, archived", "created_at", "id"),
    "messages": ("messages", "id, thread_id, seq, role, agent_id, content, created_at", "thread_id, seq", "id"),
    "agents": ("agents", "id, thread_id, role, name, status, activity, created_at", "created_at", "id"),
    "transcript": ("transcript", "agent_id, seq, role, content, created_at", "agent_id, seq", "agent_id || ':' || seq"),
    "missions": ("missions", "id, thread_id, title, brief, status, report, created_at", "created_at", "id"),
    "tasks": ("tasks", "id, thread_id, mission_id, key, title, description, status, result, updated_at", "updated_at", "id"),
    "decisions": ("decisions", "id, thread_id, kind, title, content, status, created_at", "created_at", "id"),
    "bus": ("bus", "id, thread_id, from_name, to_name, body, created_at", "created_at", "id"),
    "memory": ("memory", "id, kind, scope, thread_id, title, content, tags, status, updated_at", "updated_at", "id"),
    "goals": ("goals", "id, thread_id, title, brief, done_when, status, report, created_at", "created_at", "id"),
    "requests": ("requests", "id, from_thread_id, to_thread_id, title, brief, done_when, status, answer, created_at", "created_at", "id"),
}
OF_THREAD = ("messages", "agents", "missions", "tasks", "decisions", "bus")
OF_NAMESPACE = ("memory", "goals", "requests")           # under the namespace's own key: not part of one thread's scope


class OutOfScope(CryptoError):
    pass


def rules(namespace_id: str, thread_id: str | None) -> dict[str, str]:
    """The rows of each table that are in scope. Ids are bound as text into the views, so they are checked to be ids first."""
    for part in (namespace_id, thread_id or "x"):
        if not part.replace("_", "").replace("-", "").isalnum() or len(part) > 80:
            raise ValueError("not an id")
    threads = f"SELECT id FROM main.threads WHERE id='{thread_id}' AND namespace_id='{namespace_id}'" if thread_id else \
        f"SELECT id FROM main.threads WHERE namespace_id='{namespace_id}'"
    out = {"threads": f"id IN ({threads})", "transcript": f"agent_id IN (SELECT id FROM main.agents WHERE thread_id IN ({threads}))",
           **{t: f"thread_id IN ({threads})" for t in OF_THREAD}}
    out.update({t: "0" if thread_id else f"namespace_id='{namespace_id}'" for t in OF_NAMESPACE})
    return out


class ScopedView:
    def __init__(self, db_path: Path, ring: Keyring, namespace_id: str, thread_id: str | None = None):
        self.ring, self.namespace_id, self.thread_id = ring, namespace_id, thread_id
        self.conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA temp_store=MEMORY")
        self.conn.create_function("ul_open", -1, self.open_value)
        self._failure: Exception | None = None
        from ..sealing import COLUMNS
        rule = rules(namespace_id, thread_id)
        for (table,) in self.conn.execute("SELECT name FROM main.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
            have = [r["name"] for r in self.conn.execute(f"PRAGMA main.table_info({table})").fetchall()]
            where = rule.get(table, "0") if table in {k[0] for k in KINDS.values()} else "0"
            sealed, bound, _ = COLUMNS.get(table, ((), (), ""))
            cols = ", ".join(["rowid AS rowid", *(f"CASE WHEN {where} THEN ul_open('{table}', '{c}', {c}, {', '.join(bound)}) END AS {c}"
                                                  if c in sealed else c for c in have)])
            self.conn.execute(f"CREATE TEMP VIEW {table} AS SELECT {cols} FROM main.{table} WHERE {where}")
        self.conn.execute("PRAGMA query_only=ON")

    def close(self) -> None:
        self.conn.close()

    def open_value(self, table: str, column: str, stored: Any, *bound: Any) -> Any:
        """The one way to a decrypted value here. Whose key it is under is looked up before anything is unwrapped."""
        if stored is None or stored in ("", "{}", "[]"):
            return stored
        try:
            key_id = values.key_id_of(stored) if isinstance(stored, str) else None
            if key_id is None:
                raise DecryptError(f"a value of {table}.{column} is not encrypted")
            row = self.ring.store.data_key(key_id) if self.ring.store else None
            if row is None or row["user_id"] != self.namespace_id or (self.thread_id and (row["kind"] != THREAD or row["scope_id"] != self.thread_id)):
                raise OutOfScope(f"a value of {table}.{column} is outside what was approved")
            return values.decrypt(key_id, self.ring.key(key_id).aead, table, bound if len(bound) > 1 else bound[0], column, stored)
        except Exception as e:
            self._failure = e
            raise

    def _ask(self, sql: str, *params: Any) -> list[dict]:
        try:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]
        except sqlite3.OperationalError as e:
            failure, self._failure = self._failure, None
            raise (failure if failure is not None and "user-defined function" in str(e) else e) from None

    def kinds(self) -> list[str]:
        return [k for k in KINDS if not (self.thread_id and k in OF_NAMESPACE)]

    def rows(self, kind: str, thread_id: str | None = None, agent_id: str | None = None, offset: int = 0, limit: int | None = PAGE) -> list[dict]:
        """Records of one kind, each with `record`: [table, id], which is what the log is told was opened. `limit` None: all of them."""
        if kind not in self.kinds():
            raise ValueError(f"there is nothing of the kind '{kind}' to see here")
        table, columns, order, name = KINDS[kind]
        where, params = [], []
        if thread_id and kind not in ("transcript", "requests"):
            where.append("thread_id=?" if kind != "threads" else "id=?")
            params.append(thread_id)
        if agent_id and kind == "transcript":
            where.append("agent_id=?")
            params.append(agent_id)
        sql = f"SELECT {name} AS record_id, {columns} FROM {table}{' WHERE ' + ' AND '.join(where) if where else ''} ORDER BY {order} LIMIT ? OFFSET ?"
        found = self._ask(sql, *params, -1 if limit is None else max(int(limit), 1), max(int(offset), 0))
        for r in found:
            r["record"] = [table, str(r.pop("record_id"))]
        return found

    def search(self, query: str, limit: int = 200) -> tuple[list[dict], bool]:
        """Decrypts, then filters in memory (as the rest of Wardroom does). (rows, whether there were more than `limit`)"""
        words = query.casefold().split()
        if not words:
            return [], False
        out = []
        for kind in self.kinds():
            for r in self.rows(kind, limit=None):
                text = " ".join(str(v) for k, v in r.items() if isinstance(v, str) and k != "record").casefold()
                if all(w in text for w in words):
                    if len(out) >= limit:
                        return out, True
                    out.append({"kind": kind, **r})
        return out, False
