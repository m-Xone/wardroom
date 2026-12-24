"""The wrapped keys, in a SQLite file of their own.

Not in the main database, because destroying a user's keys has to hold: a copy of the main database from last month,
put back, must not bring them back. For the same reason copies of this file should be few and short-lived.

    users       one row per user: the user key, wrapped by the organization key and, if there is one, for the recovery
                key. A destroyed user keeps an empty row, so that nothing makes new keys under the old name
    data_keys   thread keys and personal keys, wrapped by the user key. The newest of a scope is current, and encrypts;
                older ones stay to read what they wrote

Every change is one transaction and is on disk when the call returns: a value must never reach the main database before
the key that opens it is safe. This class never sees an unwrapped key.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Callable, Iterator

from ..secretfile import only_one
from .errors import KeyStoreError

VERSION = 1
APPLICATION = 0x57524B53         # "WRKS": SQLite's own field for whose file it is
SCHEMA = """
CREATE TABLE users (
  user_id TEXT PRIMARY KEY, state TEXT NOT NULL CHECK (state IN ('active', 'destroyed')), key_id TEXT, wrapped TEXT,
  recovery TEXT, wrapped_at REAL, created_at REAL NOT NULL, destroyed_at REAL);
CREATE TABLE data_keys (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, key_id TEXT NOT NULL UNIQUE, user_id TEXT NOT NULL, kind TEXT NOT NULL,
  scope_id TEXT NOT NULL, user_key_id TEXT NOT NULL, wrapped TEXT NOT NULL, current INTEGER NOT NULL, created_at REAL NOT NULL);
CREATE UNIQUE INDEX data_keys_current ON data_keys (kind, scope_id) WHERE current=1;
CREATE INDEX data_keys_scope ON data_keys (user_id, kind, scope_id);
CREATE TABLE facts (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class KeyStore:
    def __init__(self, path: Path, *, create: bool = True):
        """With `create` off, a missing file is an error. Use that wherever encrypted content already exists: an empty
        store in place of a lost one would hand out new keys as if nothing had happened."""
        self.path = path
        self._lock = threading.RLock()
        if not path.exists() and not create:
            raise KeyStoreError(f"the key store {path} is missing. Put it back from a backup: nothing encrypted can be read without it")
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))       # SQLite gives its journal the same permissions
            if sys.platform != "win32" and path.stat().st_mode & 0o077:
                path.chmod(0o600)
        except OSError as e:
            raise KeyStoreError(f"the key store {path} cannot be opened or made private: {e.strerror}") from e
        self._conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            for pragma in ("busy_timeout=5000", "synchronous=EXTRA", "fullfsync=ON", "secure_delete=ON"):
                self._conn.execute(f"PRAGMA {pragma}").fetchall()
            self._prepare()
            # A rollback journal rather than a write-ahead log: one file to back up, and no log that keeps deleted keys.
            # Set only now, because it changes the file, which until here might have been some other database.
            self._conn.execute("PRAGMA journal_mode=DELETE").fetchall()
        except (sqlite3.Error, KeyStoreError) as e:
            self._conn.close()
            if isinstance(e, KeyStoreError):
                raise
            raise KeyStoreError(f"the key store {path} cannot be used: {e}") from e

    def __repr__(self) -> str:
        return f"KeyStore({str(self.path)!r})"

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _prepare(self) -> None:
        with self._change():
            owner, version = (self._conn.execute(f"PRAGMA {p}").fetchone()[0] for p in ("application_id", "user_version"))
            if (owner, version) == (0, 0) and not self._conn.execute("SELECT 1 FROM sqlite_master").fetchone():
                for statement in SCHEMA.split(";"):
                    self._conn.execute(statement)
                self._conn.execute(f"PRAGMA application_id={APPLICATION}")
                self._conn.execute(f"PRAGMA user_version={VERSION}")
            elif owner != APPLICATION:
                raise KeyStoreError(f"{self.path} is a database, but not a Wardroom key store")
            elif version != VERSION:
                raise KeyStoreError(f"{self.path} was written by a newer Wardroom (key store version {version}; this one knows {VERSION})")

    @contextmanager
    def _change(self) -> Iterator[None]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def _rows(self, sql: str, *params) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def copy_to(self, target: Path) -> None:
        """A whole and consistent copy, closed to others from the beginning."""
        os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)) as a, closing(sqlite3.connect(target)) as b:
            a.backup(b)

    # -- users -------------------------------------------------------------------------------------------------------
    def user(self, user_id: str) -> sqlite3.Row | None:
        return next(iter(self._rows("SELECT * FROM users WHERE user_id=?", user_id)), None)

    def newest_users(self, count: int) -> list[sqlite3.Row]:
        return self._rows("SELECT * FROM users WHERE state='active' ORDER BY created_at DESC, wrapped_at DESC LIMIT ?", count)

    def users(self, wrapped_before: float | None = None) -> list[str]:
        """Users with keys; with a time, those whose user key was last wrapped before it."""
        limit = float("inf") if wrapped_before is None else wrapped_before
        return [r["user_id"] for r in self._rows("SELECT user_id FROM users WHERE state='active' AND wrapped_at < ? ORDER BY user_id", limit)]

    def add_user(self, user_id: str, key_id: str, wrapped: str, recovery: str | None, still: Callable[[str], bool] = lambda _: True) -> bool:
        """False when somebody else was first; theirs stands. `still` as in `rewrap_user`."""
        now = time.time()
        with self._change():
            return still(wrapped) and self._conn.execute(
                "INSERT INTO users (user_id, state, key_id, wrapped, recovery, wrapped_at, created_at) VALUES (?, 'active', ?, ?, ?, ?, ?) "
                "ON CONFLICT (user_id) DO NOTHING", (user_id, key_id, wrapped, recovery, now, now)).rowcount == 1

    def moving_keys(self):
        """A context for whatever wraps or replaces keys that are there: whether nobody else is doing so just now."""
        return only_one(self.path.with_name(f".{self.path.name}.lock"))

    def unchanging(self):
        """A context in which nobody else can write to the key store."""
        return self._change()

    def rewrap_user(self, user_id: str, key_id: str, old: str, wrapped: str, recovery: str | None, still: Callable[[str], bool] = lambda _: True) -> bool:
        """The same user key, wrapped anew. False when the row is no longer as it was read, or `still` says that the organization key
        is no longer the one that `wrapped` was made with. It is asked in here, because that key can be replaced as well."""
        with self._change():
            return still(wrapped) and self._conn.execute(
                "UPDATE users SET wrapped=?, recovery=coalesce(?, recovery), wrapped_at=? WHERE user_id=? AND key_id=? AND wrapped=?",
                (wrapped, recovery, time.time(), user_id, key_id, old)).rowcount == 1

    def all_data_keys(self, user_id: str) -> list[sqlite3.Row]:
        return self._rows("SELECT * FROM data_keys WHERE user_id=? ORDER BY seq", user_id)

    def set_recovery(self, user_id: str, key_id: str, kept: str | None, *, instead_of: tuple[str | None] | None = None) -> bool:
        """With `instead_of`, only if what is there still is that: another process may just have added a form for its own kit."""
        with self._change():
            unless, was = ("", ()) if instead_of is None else (" AND recovery IS ?", instead_of)
            return self._conn.execute(f"UPDATE users SET recovery=? WHERE user_id=? AND key_id=?{unless}", (kept, user_id, key_id, *was)).rowcount == 1

    def forget_users(self, user_ids: list[str]) -> None:
        """Their keys are lost, and they are to get new ones. Not `destroy_user`, after which they never would."""
        with self._change():
            self._forget(user_ids)

    def _forget(self, user_ids: list[str]) -> None:
        for user_id in user_ids:
            self._conn.execute("DELETE FROM data_keys WHERE user_id=?", (user_id,))
            self._conn.execute("DELETE FROM users WHERE user_id=?", (user_id,))

    def drop_fact(self, name: str) -> None:
        with self._change():
            self._conn.execute("DELETE FROM facts WHERE name=?", (name,))

    def replace_wrapping(self, new: list[tuple[str, str, str, str]], check: str, lost: list[str], made: tuple[dict, dict] | None) -> None:
        """After a recovery: (user, key id, wrapped as it was, wrapped anew) for all of them, and the value the organization
        key is checked with. `lost` are forgotten, and `made` is a user and a data key to add. All or nothing, or some would be under a key that is lost and some under the new one."""
        with self._change():
            for user_id, key_id, old, wrapped in new:
                if self._conn.execute("UPDATE users SET wrapped=?, wrapped_at=? WHERE user_id=? AND key_id=? AND wrapped=?",
                                      (wrapped, time.time(), user_id, key_id, old)).rowcount != 1:
                    raise KeyStoreError("the key store was changed by something else meanwhile. Nothing was changed here")
            self._conn.execute("INSERT INTO facts VALUES ('check', ?) ON CONFLICT (name) DO UPDATE SET value=excluded.value", (check,))
            self._forget(lost)
            for table, row in zip(("users", "data_keys"), made or ()):
                self._conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))

    def replace_user_key(self, old: sqlite3.Row, new_id: str, wrapped: str, recovery: str | None, rewrap: Callable[[sqlite3.Row], str],
                         still: Callable[[str], bool] = lambda _: True) -> bool:
        """A new user key, and each of the user's data keys passed through `rewrap`, all or nothing. False when the user's row,
        how it is wrapped and what the kits have of it included, is no longer `old`, or as in `rewrap_user`."""
        user_id = old["user_id"]
        with self._change():
            if not still(wrapped) or self._conn.execute(
                    "UPDATE users SET key_id=?, wrapped=?, recovery=?, wrapped_at=? WHERE user_id=? AND key_id=? AND wrapped=? AND recovery IS ?",
                    (new_id, wrapped, recovery, time.time(), user_id, old["key_id"], old["wrapped"], old["recovery"])).rowcount != 1:
                return False
            for row in self._conn.execute("SELECT * FROM data_keys WHERE user_id=?", (user_id,)).fetchall():
                self._conn.execute("UPDATE data_keys SET user_key_id=?, wrapped=? WHERE seq=?", (new_id, rewrap(row), row["seq"]))
            return True

    def destroy_user(self, user_id: str) -> None:
        """Deleted rows are overwritten in the file (`secure_delete`), not only unlinked."""
        now = time.time()
        with self._change():
            self._conn.execute("DELETE FROM data_keys WHERE user_id=?", (user_id,))
            self._conn.execute(
                "INSERT INTO users (user_id, state, created_at, destroyed_at) VALUES (?, 'destroyed', ?, ?) ON CONFLICT (user_id) DO UPDATE "
                "SET state='destroyed', key_id=NULL, wrapped=NULL, recovery=NULL, wrapped_at=NULL, "
                "destroyed_at=coalesce(users.destroyed_at, excluded.destroyed_at)", (user_id, now, now))

    def destroyed_users(self) -> list[str]:
        return [r["user_id"] for r in self._rows("SELECT user_id FROM users WHERE state='destroyed' ORDER BY user_id")]

    # -- thread and personal keys ------------------------------------------------------------------------------------
    def data_keys(self, user_id: str, kind: str, scope_id: str) -> list[sqlite3.Row]:
        """Newest last."""
        return self._rows("SELECT * FROM data_keys WHERE user_id=? AND kind=? AND scope_id=? ORDER BY seq", user_id, kind, scope_id)

    def data_key(self, key_id: str) -> sqlite3.Row | None:
        return next(iter(self._rows("SELECT * FROM data_keys WHERE key_id=?", key_id)), None)

    def scopes(self) -> set[tuple[str, str]]:
        """(kind, id) of everything that has a key."""
        return {(r["kind"], r["scope_id"]) for r in self._rows("SELECT DISTINCT kind, scope_id FROM data_keys")}

    def add_data_key(self, user_id: str, kind: str, scope_id: str, user_key_id: str, key_id: str, wrapped: str, *, replacing: bool) -> bool:
        """Make a key current. False when the user key it is wrapped with has been replaced or destroyed meanwhile, or
        when a first key was to be added and there is one: read again. A thread has one owner; a second is an error."""
        with self._change():
            if not self._conn.execute("SELECT 1 FROM users WHERE user_id=? AND key_id=?", (user_id, user_key_id)).fetchone():
                return False
            found = self._conn.execute("SELECT user_id FROM data_keys WHERE kind=? AND scope_id=? AND current=1", (kind, scope_id)).fetchone()
            if found and found["user_id"] != user_id:
                raise ValueError(f"{kind} {scope_id} already has keys that belong to another user")
            if bool(found) != replacing:
                return False
            self._conn.execute("UPDATE data_keys SET current=0 WHERE kind=? AND scope_id=?", (kind, scope_id))
            self._conn.execute(
                "INSERT INTO data_keys (key_id, user_id, kind, scope_id, user_key_id, wrapped, current, created_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                (key_id, user_id, kind, scope_id, user_key_id, wrapped, time.time()))
            return True

    def destroy_scope(self, user_id: str, kind: str, scope_id: str) -> None:
        with self._change():
            if self._conn.execute("DELETE FROM data_keys WHERE user_id=? AND kind=? AND scope_id=?", (user_id, kind, scope_id)).rowcount:
                # That it was destroyed, and is not merely missing: an older copy of the main database may still have the rows.
                self._conn.execute("INSERT INTO facts VALUES (?, ?) ON CONFLICT DO NOTHING", (f"destroyed:{kind}:{scope_id}", str(int(time.time()))))

    def destroyed_threads(self) -> set[str]:
        return {r["name"].split(":", 2)[2] for r in self._rows("SELECT name FROM facts WHERE name LIKE 'destroyed:thread:%'")}

    # -- facts about the store itself --------------------------------------------------------------------------------
    def fact(self, name: str) -> str | None:
        rows = self._rows("SELECT value FROM facts WHERE name=?", name)
        return rows[0]["value"] if rows else None

    def facts(self, prefix: str) -> dict[str, str]:
        return {r["name"]: r["value"] for r in self._rows("SELECT name, value FROM facts") if r["name"].startswith(prefix)}

    def set_fact(self, name: str, value: str, *, instead_of: str | None) -> bool:
        """Set it if it still is `instead_of` (None: if it is not there)."""
        with self._change():
            if instead_of is None:
                return self._conn.execute("INSERT INTO facts VALUES (?, ?) ON CONFLICT DO NOTHING", (name, value)).rowcount == 1
            return self._conn.execute("UPDATE facts SET value=? WHERE name=? AND value=?", (value, name, instead_of)).rowcount == 1
