"""What people and agents wrote, encrypted in the database and in the workspace history.

    WARDROOM_ENCRYPTION         file | vault; without it nothing here is used, and a shared install does not start
    WARDROOM_KEY_STORE          the wrapped keys (default <home>/keys/keys.db)
    WARDROOM_KEY_FILE           file: the organization key (default <home>/keys/organization.json)
    WARDROOM_VAULT_URL, WARDROOM_VAULT_KEY, WARDROOM_VAULT_TOKEN_FILE            vault: a Transit key (crypto/vault.py)
    WARDROOM_VAULT_MOUNT, WARDROOM_VAULT_NAMESPACE, WARDROOM_VAULT_CA_FILE       ... and what they need, if anything

Whose keys: every namespace has one. Under it is a key for each of its threads, and one for what belongs to the namespace
itself (`crypto` calls that the personal part). A private namespace has the id of its user, so their settings are in it.

Writing goes through `DB.insert` and `DB.update`, which hand the row to `Seal.close`. Reading needs no change anywhere:
on every connection each table with encrypted columns is shadowed by a temporary view that decrypts them, so conditions,
sorting and searching see text. Nothing in the engine or the API handles a ciphertext.

What the engine cannot read must not stop it for everybody. A thread with a damaged value, or a namespace whose key is
refused, is left out of the engine's views and logged: its agents rest, and its people see the error when they look.
"""
from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .crypto import (CryptoError, DecryptError, KeysDestroyed, KeyStore, Keyring, KMSRefused, KMSUnavailable, LocalKeyFile, Mode, PlaintextError,
                     VaultTransit, values)
from .crypto.keyring import PERSONAL, THREAD
from .upgrade import DatabaseError

log = logging.getLogger("wardroom")
INSTALL = "@install"           # whose keys what belongs to no namespace is under: events for everybody or for administrators
MARK = "encryption"            # the setting that says how much of the database is encrypted
EMPTY = ("", "{}", "[]")       # stored as they are: there is nothing in them to hide
BATCH = 500

# table -> its encrypted columns, what a value is bound to besides its column, and where the row says whose it is
ID, UID = ("id",), ("uid",)    # uid: a random id for tables whose number is only known once the row is written
COLUMNS: dict[str, tuple[tuple[str, ...], tuple[str, ...], str]] = {
    "threads": (("title", "settings"), ID, "id"),
    "messages": (("content", "meta"), ID, "thread_id"),
    "agents": (("activity", "error", "testament", "state"), ID, "thread_id"),
    "transcript": (("content", "meta"), ("agent_id", "seq"), "agent_id"),
    "inbox": (("body", "data"), UID, "thread_id"),
    "missions": (("title", "brief", "report", "data"), ID, "thread_id"),
    "tasks": (("key", "title", "description", "result", "data"), ID, "thread_id"),
    "bus": (("body",), ID, "thread_id"),
    "decisions": (("title", "content"), ID, "thread_id"),
    "schedules": (("note",), ID, "thread_id"),
    "jobs": (("command",), ID, "thread_id"),
    "workspace_versions": (("label",), ID, "thread_id"),
    "events": (("data",), UID, "owner_id"),
    "requests": (("title", "brief", "done_when", "answer"), ID, "namespace_id"),
    "goals": (("title", "brief", "done_when", "report"), ID, "namespace_id"),
    "goal_parts": (("key", "title", "brief", "done_when", "depends_on", "note", "result"), ID, "namespace_id"),
    "memory": (("title", "content", "tags", "retired_reason"), ID, "namespace_id"),
    "memory_events": (("note", "before"), UID, "memory_id"),
    "memory_log": (("title",), UID, "namespace_id"),
    "namespaces": (("name",), ID, "id"),
    "user_settings": (("value",), ("user_id", "key"), "user_id"),
}


@dataclass(frozen=True)
class Encryption:
    kind: str                              # file | vault
    key_store: Path | None = None          # None: in the data directory
    key_file: Path | None = None
    vault_url: str = ""
    vault_key: str = ""
    vault_token_file: Path | None = None
    vault_mount: str = "transit"
    vault_namespace: str = ""
    vault_ca_file: Path | None = None

    def kms(self, home: Path):
        if self.kind == "file":
            return LocalKeyFile(self.key_file or home / "keys" / "organization.json")
        return VaultTransit(self.vault_url, self.vault_key, self.vault_token_file or Path(), mount=self.vault_mount,
                            namespace=self.vault_namespace, ca_file=self.vault_ca_file)

    def store_path(self, home: Path) -> Path:
        return self.key_store or home / "keys" / "keys.db"


def from_environment(env: Mapping[str, str], shared: bool) -> Encryption | None:
    """None: no encryption. ValueError says what is wrong with the settings."""
    def text(name: str) -> str:
        return env.get("WARDROOM_" + name, "").strip()

    def path(name: str) -> Path | None:
        return Path(text(name)).expanduser() if text(name) else None
    kind = text("ENCRYPTION").lower() or "off"
    if kind not in ("off", "file", "vault"):
        raise ValueError("WARDROOM_ENCRYPTION must be file, vault or off")
    if kind == "off":
        if shared:
            raise ValueError("A shared install keeps what people write encrypted. Set WARDROOM_ENCRYPTION to vault, or to file to try it out.")
        return None
    made = Encryption(kind, path("KEY_STORE"), path("KEY_FILE"), text("VAULT_URL"), text("VAULT_KEY"), path("VAULT_TOKEN_FILE"),
                      text("VAULT_MOUNT") or "transit", text("VAULT_NAMESPACE"), path("VAULT_CA_FILE"))
    if kind == "vault":
        missing = [f"WARDROOM_{n}" for n in ("VAULT_URL", "VAULT_KEY", "VAULT_TOKEN_FILE") if not text(n)]
        if missing:
            raise ValueError(f"WARDROOM_ENCRYPTION=vault also needs {', '.join(missing)}")
        made.kms(Path())          # looks at the address
    return made


class Seal:
    """Encrypts and decrypts for one database. Used from the event loop and from worker threads."""

    def __init__(self, conn: sqlite3.Connection, ring: Keyring):
        self.conn, self.ring = conn, ring
        self._namespaces: dict[str, str] = {}       # thread -> its namespace, which never changes
        self._threads: dict[str, str] = {}          # agent -> its thread, likewise
        self.failure: CryptoError | None = None     # why a value could not be read: SQLite only says that a function failed
        self.broken: dict[str, set[str]] = {}       # what the engine leaves out: 'thread', 'namespace' or a table -> ids
        self.broken_changed = False
        self._refused_at = 0.0

    # ------------------------------------------------------------------ whose key
    def scope_of(self, table: str, row: Mapping[str, Any]) -> tuple[str, str, str]:
        """(namespace, kind of key, id): under which key what is in this row belongs."""
        if table == "threads":
            return row["namespace_id"] or INSTALL, THREAD, row["id"]
        if table == "events":
            if row.get("thread_id"):
                found = self._namespace(row["thread_id"])
                if found:
                    return found, THREAD, row["thread_id"]
            owner = row.get("owner_id")
            return owner if owner and owner[0] not in "*@" else INSTALL, PERSONAL, ""
        if table == "transcript":
            return self._of_thread(self._thread(row["agent_id"]))
        if table == "memory_events":
            return self._look("SELECT namespace_id FROM main.memory WHERE id=?", row["memory_id"]) or INSTALL, PERSONAL, ""
        where = COLUMNS[table][2]
        return self._of_thread(row[where]) if where == "thread_id" else (row[where] or INSTALL, PERSONAL, "")

    def _of_thread(self, thread_id: str | None) -> tuple[str, str, str]:
        namespace = self._namespace(thread_id) if thread_id else None
        # A row whose thread is gone belongs to nobody. It is still not left readable.
        return (namespace, THREAD, thread_id) if namespace and thread_id else (INSTALL, PERSONAL, "")

    def _look(self, sql: str, *params: Any) -> Any:
        found = self.conn.execute(sql, params).fetchone()
        return found[0] if found else None

    def _namespace(self, thread_id: str) -> str | None:
        found = self._namespaces.get(thread_id) or self._look("SELECT namespace_id FROM main.threads WHERE id=?", thread_id)
        if found:
            self._namespaces[thread_id] = found
        return found

    def _thread(self, agent_id: str) -> str | None:
        found = self._threads.get(agent_id) or self._look("SELECT thread_id FROM main.agents WHERE id=?", agent_id)
        if found:
            self._threads[agent_id] = found
        return found

    def _open(self, where: tuple[str, str, str], create: bool = False):
        namespace, kind, scope_id = where
        return self.ring.open_now(namespace, kind, scope_id or namespace, create=create)

    def new_namespace(self, namespace_id: str) -> None:
        self._open((namespace_id, PERSONAL, ""), create=True)

    async def warm(self, namespaces: list[str]) -> None:
        """Have the keys in memory before code that cannot wait needs them."""
        for namespace in namespaces:
            await self.ring.open_personal(namespace)

    # ------------------------------------------------------------------ writing
    def close(self, table: str, row: dict, fields: dict | None = None) -> dict:
        """`fields` of a row (all of it, if not given) as they are stored. `row` has to say which row it is and whose."""
        spec = COLUMNS.get(table)
        out = dict(row if fields is None else fields)
        if spec is None:
            return out
        columns, bound, _ = spec
        if bound == UID and fields is None:
            out["uid"] = secrets.token_hex(8)
            row = out
        if table == "namespaces" and fields is None:
            self.new_namespace(row["id"])
        if any(out.get(c) not in (None, *EMPTY) for c in columns) or (table == "threads" and fields is None):
            scope = self._open(self.scope_of(table, row), create=(table == "threads" and fields is None) or table == "user_settings")
            for c in columns:
                if out.get(c) not in (None, *EMPTY):
                    out[c] = scope.encrypt(table, _bound(row, bound), c, out[c])
        return out

    def close_fields(self, table: str, row_id: str, fields: dict) -> dict:
        """The same for a change to the row with this id."""
        columns, bound, where = COLUMNS.get(table, ((), (), ""))
        if not any(fields.get(c) not in (None, *EMPTY) for c in columns):
            return fields
        wanted = {*bound, where, *(("namespace_id",) if table == "threads" else ())}
        found = self.conn.execute(f"SELECT {', '.join(sorted(wanted))} FROM main.{table} WHERE id=?", (row_id,)).fetchone()
        return self.close(table, dict(found), fields) if found else fields          # nothing will be written

    # ------------------------------------------------------------------ reading
    def read(self, table: str, column: str, stored: Any, *bound: Any) -> Any:
        """The text of a stored value. This is the function the views call."""
        if stored is None or stored in EMPTY:
            return stored
        try:
            key_id = values.key_id_of(stored) if isinstance(stored, str) else None
            if key_id is None:
                raise PlaintextError(f"a value of {table}.{column} is not encrypted, and here everything has to be")
            return values.decrypt(key_id, self.ring.key(key_id).aead, table, bound if len(bound) > 1 else bound[0], column, stored)
        except CryptoError as e:
            e.place = (table, bound)               # type: ignore[attr-defined]
            self.failure = e
            raise
        except Exception as e:                     # a row id that is NULL, for one
            self.failure = DecryptError(f"a value of {table}.{column} cannot be read ({type(e).__name__})")
            self.failure.place = (table, bound)    # type: ignore[attr-defined]
            raise

    def explain(self, e: sqlite3.Error) -> Exception:
        """What to raise for an error of SQLite's: ours, if that is where it came from."""
        failure, self.failure = self.failure, None
        return failure if failure is not None and "user-defined function" in str(e) else e

    def columns(self, table: str, have: list[str]) -> str:
        """The columns of a view on `table`, the encrypted ones decrypted."""
        sealed, bound, _ = COLUMNS.get(table, ((), (), ""))
        # The hidden number is spelled out because a view has none of its own, and readers order by it.
        return ", ".join(["rowid AS rowid", *(f"wr_open('{table}', '{c}', {c}, {', '.join(bound)}) AS {c}" if c in sealed else c for c in have)])

    # ------------------------------------------------------------------ what the engine cannot read
    def set_aside(self, e: Exception) -> bool:
        """After an error while the engine was reading: leave out what cannot be read, so that the rest goes on. False if
        the error is not about one thread or namespace; then trying again later is all there is."""
        if not isinstance(e, CryptoError) or isinstance(e, KMSUnavailable):
            return False
        table, bound = getattr(e, "place", ("", ()))
        if table not in COLUMNS or not bound:
            return False
        row = {}
        columns = COLUMNS[table][1]
        where = " AND ".join(f"{c}=?" for c in columns)
        if None not in bound:
            found = self.conn.execute(f"SELECT * FROM main.{table} WHERE {where}", bound).fetchone()
            row = dict(found) if found else {}
        kind, which = "", ""
        if row:
            namespace, scope, scope_id = self.scope_of(table, row)
            if isinstance(e, (KMSRefused, KeysDestroyed)):
                kind, which, self._refused_at = "namespace", namespace, time.monotonic()
            elif scope == THREAD:
                kind, which = "thread", scope_id
            else:
                kind, which = table, str(bound[0])
        if not which or which in self.broken.get(kind, ()):
            return False
        self.broken.setdefault(kind, set()).add(which)
        self.broken_changed = True
        log.error("%s %s is left out from now on, because it cannot be read: %s", kind, which, e)
        return True

    def try_refused_again(self, every: float = 600.0) -> None:
        """Somebody may have given the permission back."""
        if self.broken.get("namespace") and time.monotonic() - self._refused_at > every:
            del self.broken["namespace"]
            self.broken_changed = True

    def left_out(self, table: str) -> str:
        """The condition for the engine's view of `table`."""
        def ids(kind: str) -> str:
            return ",".join("'" + i.replace("'", "''") + "'" for i in sorted(self.broken.get(kind, ())))
        columns, bound, where = COLUMNS[table]
        said = []
        gone = [c for c in ((f"id IN ({ids('thread')})" if ids("thread") else ""), (f"namespace_id IN ({ids('namespace')})" if ids("namespace") else "")) if c]
        if gone:
            threads = f"SELECT id FROM main.threads WHERE {' OR '.join(gone)}"
            if table == "threads":
                said.append(f"id NOT IN ({threads})")
            elif where == "thread_id":
                said.append(f"thread_id NOT IN ({threads})")
            elif table == "transcript":
                said.append(f"agent_id NOT IN (SELECT id FROM main.agents WHERE thread_id IN ({threads}))")
        if ids("namespace") and where in ("namespace_id", "user_id"):
            said.append(f"{where} NOT IN ({ids('namespace')})")
        if ids(table):
            said.append(f"{bound[0]} NOT IN ({ids(table)})")
        return " AND ".join(said) or "1"

    # ------------------------------------------------------------------ files
    def name_of(self, thread_id: str, data: bytes) -> str:
        return self._open(self._of_thread(thread_id)).content_name(data)

    def close_file(self, thread_id: str, place: str, name: str, data: bytes) -> bytes:
        key = self._open(self._of_thread(thread_id))._current()
        return values.encrypt_blob(key.id, key.aead, f"{place}/{thread_id}", name, data)

    def open_file(self, thread_id: str, place: str, name: str, stored: bytes) -> bytes:
        key_id = values.blob_key_id(stored)
        return values.decrypt_blob(key_id, self.ring.key(key_id).aead, f"{place}/{thread_id}", name, stored)

    def forget_thread(self, namespace_id: str, thread_id: str) -> None:
        """After its rows are deleted: copies of the database cannot bring back what it said either."""
        self._namespaces.pop(thread_id, None)
        self.ring.destroy_thread(namespace_id or INSTALL, thread_id)


def _bound(row: Mapping[str, Any], columns: tuple[str, ...]) -> Any:
    return tuple(row[c] for c in columns) if len(columns) > 1 else row[columns[0]]


# ---------------------------------------------------------------------- turning it on and off
def state_of(conn: sqlite3.Connection) -> dict:
    """{} for a database that is not encrypted. `state` is encrypting, on or decrypting; `done` the last row of each table."""
    found = conn.execute("SELECT value FROM main.settings WHERE key=?", (MARK,)).fetchone()
    return json.loads(found[0]) if found else {}


def _set_state(conn: sqlite3.Connection, state: dict | None) -> None:
    if state is None:
        conn.execute("DELETE FROM main.settings WHERE key=?", (MARK,))
    else:
        conn.execute("INSERT INTO main.settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (MARK, json.dumps(state)))


def open_seal(conn: sqlite3.Connection, home: Path, wanted: Encryption | None) -> Seal | None:
    """The database as the settings want it, encrypted first if it is not. Nothing else may be using it yet."""
    state = state_of(conn)
    if wanted is None:
        if state:
            raise DatabaseError("The database is encrypted, and WARDROOM_ENCRYPTION is not set. Set it and the settings that go with it as they "
                                "were. To have the database unencrypted again, run `python -m wardroom.sealing decrypt` with those settings, then remove them.")
        return None
    if state.get("state") == "decrypting":
        raise DatabaseError("Decrypting the database was cut off. Run `python -m wardroom.sealing decrypt` again to finish it.")
    seal = Seal(conn, _keyring(home, wanted, create=not state))
    if state.get("state") != "on":
        from .history import convert_history
        _convert(conn, seal, home, state, "encrypting", convert_history)
    return seal


def _keyring(home: Path, wanted: Encryption, create: bool) -> Keyring:
    try:
        ring = Keyring(Mode.REQUIRED, KeyStore(wanted.store_path(home), create=create), wanted.kms(home))
        ring.open_now(INSTALL, PERSONAL, INSTALL, create=create)          # asks the KMS once: a wrong key shows now
    except CryptoError as e:
        raise DatabaseError(f"The database cannot be opened, because its keys cannot be: {e}") from e
    return ring


def _convert(conn: sqlite3.Connection, seal: Seal, home: Path, state: dict, going: str, history: Callable) -> None:
    """Every value, in batches: each is one transaction with the note of how far it got, so this can be cut off at any
    point. Nothing in a value has to tell the two forms apart, which text that looks like a ciphertext could upset."""
    if not state or state.get("state") != going:
        state = {"state": going, "done": {}}
    began, count, on = time.monotonic(), 0, going == "encrypting"
    log.info("%s what is in the database. This is done once, and starting again continues it", going)
    if on:
        for (namespace,) in conn.execute("SELECT id FROM main.namespaces UNION SELECT namespace_id FROM main.threads WHERE namespace_id IS NOT NULL "
                                         "UNION SELECT namespace_id FROM main.memory WHERE namespace_id IS NOT NULL").fetchall():
            seal.new_namespace(namespace)
        for (thread, namespace) in conn.execute("SELECT id, namespace_id FROM main.threads").fetchall():
            seal._open((namespace or INSTALL, THREAD, thread), create=True)
    for table, (columns, bound, where) in COLUMNS.items():
        while True:
            rows = conn.execute(f"SELECT rowid AS rid, * FROM main.{table} WHERE rowid > ? ORDER BY rowid LIMIT {BATCH}", (state["done"].get(table, -1),)).fetchall()
            if not rows:
                break
            conn.execute("BEGIN IMMEDIATE")
            try:
                for raw in rows:
                    row = dict(raw)
                    rid = row.pop("rid")
                    if on:
                        changed = seal.close(table, row, {c: row[c] for c in columns} if bound != UID else None)
                        changed = {c: changed[c] for c in (*columns, *(UID if bound == UID else ()))}
                    else:
                        changed = {c: seal.read(table, c, row[c], *(row[b] for b in bound)) for c in columns}
                    changed = {c: v for c, v in changed.items() if v != row.get(c)}
                    if changed:
                        conn.execute(f"UPDATE main.{table} SET {', '.join(f'{c}=?' for c in changed)} WHERE rowid=?", (*changed.values(), rid))
                state["done"][table] = rows[-1]["rid"]
                _set_state(conn, state)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            count += len(rows)
    history(conn, seal, home, on)
    # What was there is still in pages that are free now, and in the log beside the file.
    try:
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    except sqlite3.Error as e:
        raise DatabaseError(f"The database is converted, but could not be rebuilt without what was in it before: {e}. Make room for a second copy of "
                            "it and start again.") from e
    _set_state(conn, {"state": "on"} if on else None)
    log.info("%d rows done in %.1f s", count, time.monotonic() - began)
    copies = list((home / "backups").glob("wardroom-v*.db")) if on else []
    if copies:
        log.warning("%d copies of the database from before encryption are in %s. They are removed 30 days after they were made; delete them sooner "
                    "if you do not need them", len(copies), home / "backups")


def main(argv: list[str]) -> int:
    """`python -m wardroom.sealing decrypt`, with the service stopped."""
    from . import config
    from .db import DB
    from .history import convert_history
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if argv != ["decrypt"]:
        print("usage: python -m wardroom.sealing decrypt")
        return 2
    try:
        cfg = config.load()
        if not cfg.db_path.exists() or cfg.encryption is None:
            raise DatabaseError("There is no database here, or WARDROOM_ENCRYPTION is not set as it was.")
        db = DB(cfg.db_path)
        try:
            db.conn.execute("PRAGMA locking_mode=EXCLUSIVE")
            try:
                db.conn.execute("BEGIN EXCLUSIVE")
                db.conn.execute("COMMIT")
            except sqlite3.OperationalError:
                raise DatabaseError("Wardroom is running. Stop it first.") from None
            state = state_of(db.conn)
            if state.get("state") not in ("on", "decrypting"):
                raise DatabaseError("The database is not encrypted, or encrypting it was not finished. Start Wardroom to finish that.")
            _convert(db.conn, Seal(db.conn, _keyring(cfg.home, cfg.encryption, create=False)), cfg.home, state, "decrypting", convert_history)
        finally:
            db.conn.close()
    except (DatabaseError, CryptoError, ValueError) as e:
        log.error("%s", e)
        return 1
    log.info("The database is not encrypted any more. Remove WARDROOM_ENCRYPTION before starting Wardroom. The keys were left where they are.")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main(sys.argv[1:]))
