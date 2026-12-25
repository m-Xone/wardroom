"""What people and agents wrote, encrypted in the database and in the workspace history.

    WARDROOM_ENCRYPTION         file | vault; without it nothing here is used, and a shared install does not start
    WARDROOM_KEY_STORE          the wrapped keys (default <home>/keys/keys.db)
    WARDROOM_KEY_DATABASE_URL   ... or a database of their own on a PostgreSQL server, which data on a server needs (crypto/keyserver.py)
    WARDROOM_KEY_FILE           file: the organization key (default <home>/keys/organization.json)
    WARDROOM_VAULT_URL, WARDROOM_VAULT_KEY, WARDROOM_VAULT_TOKEN_FILE            vault: a Transit key (crypto/vault.py)
    WARDROOM_VAULT_MOUNT, WARDROOM_VAULT_NAMESPACE, WARDROOM_VAULT_CA_FILE       ... and what they need, if anything
    WARDROOM_RECOVERY_KEY       the public half of a recovery kit (recovery_kit.py); a shared install with Vault needs one
    WARDROOM_KEYS_ARE_LOST      how many: go on although their keys are missing (see `_has_its_keys`)

Whose keys: every namespace has one. Under it is a key for each of its threads, and one for what belongs to the namespace
itself (`crypto` calls that the personal part). A private namespace has the id of its user, so their settings are in it.

Writing goes through `DB.insert` and `DB.update`, which hand the row to `Seal.close`. Reading needs no change anywhere:
on every connection each table with encrypted columns is shadowed by a temporary view that decrypts them, so conditions,
sorting and searching see text. Nothing in the engine or the API handles a ciphertext.

What the engine cannot read must not stop it for everybody. The namespace it is in is left out of the engine's views as a
whole, so that nothing in there seems to be gone to the rest of it: its agents rest, and its people are told. Settings and
namespaces are never left out. Code that found none would take the defaults for them, and might store those.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from .crypto import (CryptoError, DecryptError, KeysDestroyed, KeyStore, Keyring, KMSRefused, KMSUnavailable, LocalKeyFile, Mode, NoKeys, PlaintextError,
                     VaultTransit, recovery, values)
from .crypto.keyring import PERSONAL, THREAD
from .db import drop_thread, now
from .departures import clear
from .recovery_kit import copy_beside, from_setting, older_kit, practised
from .upgrade import DatabaseError

log = logging.getLogger("wardroom")
INSTALL = "@install"           # whose keys what belongs to no namespace is under: events for everybody or for administrators
MARK = "encryption"            # the setting that says how much of the database is encrypted
NEVER_LEFT_OUT = ("user_settings", "namespaces", "own_keys", "legal_holds", "people_log")
ONE_ROW = ("memory", "memory_events", "memory_log")        # nothing else depends on one of these, so only the row is left out
RETRY_SECONDS = 60             # before the engine looks again at what it left out
EMPTY = ("", "{}", "[]")       # stored as they are: there is nothing in them to hide
BATCH = 500

# table -> its encrypted columns, what a value is bound to besides its column, and where the row says whose it is
ID, UID = ("id",), ("uid",)    # uid: a random id for tables whose number is only known once the row is written
COLUMNS: dict[str, tuple[tuple[str, ...], tuple[str, ...], str]] = {
    "threads": (("title", "settings"), ID, "id"),
    "messages": (("content", "meta"), ID, "thread_id"),
    "agents": (("activity", "error", "testament", "state"), ID, "thread_id"),
    "transcript": (("content", "meta"), ("agent_id", "seq"), "agent_id"),
    "inbox": (("sender", "body", "data"), UID, "thread_id"),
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
    "apps": (("name", "description"), ID, "namespace_id"),
    "memory": (("title", "content", "tags", "retired_reason", "source_ref"), ID, "namespace_id"),
    "memory_events": (("note", "before"), UID, "memory_id"),
    "memory_log": (("title",), UID, "namespace_id"),
    "namespaces": (("name",), ID, "id"),
    "user_settings": (("value",), ("user_id", "key"), "user_id"),
    "own_keys": (("secret", "goes_to"), ("user_id",), "user_id"),
    "legal_holds": (("reason",), ("user_id",), "user_id"),
    "watch_signals": (("examples",), ID, "thread_id"),
    "watch_findings": (("signals", "looks"), ID, "thread_id"),
    "watch_log": (("reason",), UID, "thread_id"),
    "watch_decoys": (("seed",), ("thread_id",), "thread_id"),
    "people_log": (("reason",), UID, "about_id"),          # under the install's own key: it stays when that person's is destroyed
    "access_notices": (("details", "mail"), ID, "namespace_id"),       # written by the unlock service; for administrators under the install's key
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
    keys_are_lost: str = ""
    recovery_key: bytes | None = None      # the public half (recovery_kit.py)
    key_database: tuple[str, str] | None = None        # instead of `key_store`: its address on a server, and the file with the password

    def kms(self, home: Path):
        if self.kind == "file":
            return LocalKeyFile(self.key_file or home / "keys" / "organization.json")
        return VaultTransit(self.vault_url, self.vault_key, self.vault_token_file or Path(), mount=self.vault_mount,
                            namespace=self.vault_namespace, ca_file=self.vault_ca_file)

    def store_path(self, home: Path) -> Path:
        return self.key_store or home / "keys" / "keys.db"

    def store(self, home: Path, *, create: bool) -> KeyStore:
        if not self.key_database:
            return KeyStore(self.store_path(home), create=create)
        from .crypto.keyserver import ServerKeyStore
        from .postgres import Server
        path = home / "keys" / "keys.db"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        return ServerKeyStore(Server(*self.key_database, patience=3), path, create=create)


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
                      text("VAULT_MOUNT") or "transit", text("VAULT_NAMESPACE"), path("VAULT_CA_FILE"), text("KEYS_ARE_LOST"), from_setting(text("RECOVERY_KEY")) if text("RECOVERY_KEY") else None)
    if shared and kind == "vault" and made.recovery_key is None:
        raise ValueError("A shared install needs a recovery kit, or losing the key in Vault would lose everything. Make one with "
                         "`python -m wardroom.recovery_kit create`, and set WARDROOM_RECOVERY_KEY to what it prints.")
    if kind == "vault":
        missing = [f"WARDROOM_{n}" for n in ("VAULT_URL", "VAULT_KEY", "VAULT_TOKEN_FILE") if not text(n)]
        if missing:
            raise ValueError(f"WARDROOM_ENCRYPTION=vault also needs {', '.join(missing)}")
        made.kms(Path())          # looks at the address
    return made


def not_practised(seal: "Seal", wanted: Encryption) -> bool:
    """Whether the kit that everything depends on, should Vault's key be lost, has never been tried."""
    return wanted.kind == "vault" and not (wanted.recovery_key and practised(seal.ring.store, wanted.recovery_key))


ACCEPTED = "accepted-loss"      # a fact of the key store, while keys that are lost are being replaced
SURE = "although-the-kit-has-it"


class Seal:
    """Encrypts and decrypts for one database. Used from the event loop and from worker threads."""

    def __init__(self, conn: sqlite3.Connection, ring: Keyring):
        self.conn, self.ring = conn, ring
        self._namespaces: dict[str, str] = {}       # thread -> its namespace, which never changes
        self._threads: dict[str, str] = {}          # agent -> its thread, likewise
        self._said = threading.local()              # why a value could not be read: SQLite only says that a function failed
        self.broken: dict[str, set[str]] = {}       # what the engine leaves out: 'namespace' or a table -> ids
        self.broken_changed = False
        self._looked = 0.0
        self._logged: set[str] = set()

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
        if table == "people_log":
            return INSTALL, PERSONAL, ""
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
            try:
                await self.ring.open_personal(namespace)
            except CryptoError as e:
                e.place = ("namespaces", (namespace,))          # type: ignore[attr-defined]
                raise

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
        if table == "inbox" and fields is None:
            out.setdefault("sender", "system")          # the table's own default would go in as it is
        if table == "namespaces" and fields is None:
            self.new_namespace(row["id"])
        if any(out.get(c) not in (None, *EMPTY) for c in columns) or (table == "threads" and fields is None):
            scope = self._open(self.scope_of(table, row), create=table == "threads" and fields is None)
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
            self._said.failure = e
            raise
        except Exception as e:                     # a row id that is NULL, for one
            self._said.failure = DecryptError(f"a value of {table}.{column} cannot be read ({type(e).__name__})")
            self._said.failure.place = (table, bound)    # type: ignore[attr-defined]
            raise

    def explain(self, e: sqlite3.Error) -> Exception:
        """What to raise for an error of SQLite's: ours, if that is where it came from."""
        failure, self._said.failure = getattr(self._said, "failure", None), None
        return failure if failure is not None and "user-defined function" in str(e) else e

    def columns(self, table: str, have: list[str], rule: str) -> str:
        """The columns of a view on `table`, the encrypted ones decrypted. `rule` says which rows the view has. It is asked
        here as well: SQLite may work a column out before it looks at the rule, and would then have us decrypt what the
        reader is not to see, or cannot."""
        sealed, bound, _ = COLUMNS.get(table, ((), (), ""))
        # The hidden number is spelled out because a view has none of its own, and readers order by it.
        return ", ".join(["rowid AS rowid", *(f"CASE WHEN {rule} THEN wr_open('{table}', '{c}', {c}, {', '.join(bound)}) END AS {c}" if c in sealed else c for c in have)])

    # ------------------------------------------------------------------ what the engine cannot read
    def concerns(self, e: Exception) -> str | None:
        """The namespace an error while reading is about; None if it is about more than one, or may pass by itself."""
        table, bound = getattr(e, "place", ("", ()))
        if not isinstance(e, CryptoError) or isinstance(e, KMSUnavailable) or table not in COLUMNS or None in bound:
            return None
        where = " AND ".join(f"{c}=?" for c in COLUMNS[table][1])
        found = self.conn.execute(f"SELECT * FROM main.{table} WHERE {where}", bound).fetchone()
        which = self.scope_of(table, dict(found))[0] if found else INSTALL
        return None if which == INSTALL else which

    def set_aside(self, e: Exception) -> bool:
        """After an error while the engine was reading: leave out what cannot be read, so that the rest goes on. False if
        the error is not about one namespace; then trying again later is all there is."""
        table, bound = getattr(e, "place", ("", ()))
        kind, which = "namespace", self.concerns(e)
        if which is None:
            return False
        if table in ONE_ROW and not isinstance(e, (KMSRefused, KeysDestroyed)):
            kind, which = table, str(bound[0])
        if which in self.broken.get(kind, ()):
            return False
        self.broken.setdefault(kind, set()).add(which)
        self.broken_changed, self._looked = True, time.monotonic()
        if f"{kind} {which}" not in self._logged:
            self._logged.add(f"{kind} {which}")
            log.error("the engine goes on without %s %s, because something in it cannot be read: %s", kind, which, e)
        return True

    def look_again(self) -> None:
        """What was left out may have been put right, or deleted. If not, it is left out again."""
        if self.broken and time.monotonic() - self._looked > RETRY_SECONDS:
            self.broken, self.broken_changed = {}, True

    def wake(self, namespace_id: str | None) -> bool:
        """Stop leaving a namespace out; whether it was."""
        there = self.broken.get("namespace", set())
        if namespace_id not in there:
            return False
        there.discard(namespace_id)
        return True

    def resting_of(self, db: Any) -> list[str]:
        """The namespaces of whoever reads through `db` that are left out."""
        broken = self.broken.get("namespace")
        return [r["id"] for r in db.all("SELECT id FROM namespaces") if r["id"] in broken] if broken else []

    def left_out(self, table: str) -> str:
        """The condition for the engine's view of `table`."""
        def ids(kind: str) -> str:
            return ",".join("'" + i.replace("'", "''") + "'" for i in sorted(self.broken.get(kind, ())))
        _, bound, where = COLUMNS[table]
        said, resting = [], ids("namespace")
        if resting and table not in NEVER_LEFT_OUT:
            threads = f"SELECT id FROM main.threads WHERE namespace_id IN ({resting})"
            said.append({"threads": f"id NOT IN ({threads})", "transcript": f"agent_id NOT IN (SELECT id FROM main.agents WHERE thread_id IN ({threads}))",
                         "events": f"COALESCE(owner_id,'') NOT IN ({resting})",
                         "memory_events": f"memory_id NOT IN (SELECT id FROM main.memory WHERE namespace_id IN ({resting}))"}.get(table)
                        or (f"thread_id NOT IN ({threads})" if where == "thread_id" else f"COALESCE({where},'') NOT IN ({resting})"))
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
        """Before its rows are deleted: copies of the database cannot bring back what it said either."""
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


@contextmanager
def on_disk(conn: sqlite3.Connection) -> Iterator[None]:
    """What is committed in here is on the disk when the commit returns, and not a little later as usual. The key store and the files
    that change along with it always are, and must not get ahead of the database if the power goes. A server always does this."""
    if not isinstance(conn, sqlite3.Connection):
        yield
        return
    def certain(yes: bool) -> None:
        conn.execute(f"PRAGMA fullfsync={'ON' if yes else 'OFF'}").fetchall()
        conn.execute(f"PRAGMA synchronous={'FULL' if yes else 'NORMAL'}").fetchall()
    certain(True)
    try:
        yield
    finally:
        certain(False)


def open_seal(conn: sqlite3.Connection, home: Path, wanted: Encryption | None) -> Seal | None:
    """The database as the settings want it, encrypted first if it is not. Nothing else may be using it yet."""
    from . import rekey
    state = state_of(conn)
    if wanted is None:
        if state:
            raise DatabaseError("The database is encrypted, and WARDROOM_ENCRYPTION is not set. Set it and the settings that go with it as they "
                                "were. To have the database unencrypted again, run `python -m wardroom.sealing decrypt` with those settings, then remove them.")
        return None
    if state.get("state") == "decrypting":
        raise DatabaseError("Decrypting the database was cut off. Run `python -m wardroom.sealing decrypt` again to finish it.")
    if state and "columns" not in state:
        raise DatabaseError("The database was encrypted by a version of Wardroom that was never released. Go back to a copy from before, in the folder 'backups'.")
    seal = Seal(conn, _keyring(home, wanted, create=not state))
    try:
        if state.get("state") == "on":
            _has_its_keys(conn, seal, home, wanted, state["columns"])
        else:
            _stay_gone(conn, seal.ring.store)
        while True:
            state = state_of(conn)
            # What was begun is finished as it was begun. Then come the columns that a newer Wardroom encrypts and that one did not.
            todo = state["todo"] if state.get("state") == "encrypting" else _missing(state.get("columns", {}))
            if not todo:
                break
            _convert(conn, seal, home, state, "encrypting", todo)
        rekey.go_on(conn, seal, home, state["columns"])
        seal.ring.patience = 0.0
    except BaseException:
        seal.ring.release()
        raise
    return seal


def read_seal(conn: sqlite3.Connection, home: Path, wanted: Encryption | None) -> Seal | None:
    """For a process that only reads (web.py): the keys there are, and none is made or changed."""
    state = state_of(conn)
    if (state.get("state") == "on") != (wanted is not None):
        raise DatabaseError("The database on the server is " + ("encrypted, and WARDROOM_ENCRYPTION is not set here" if state else "not encrypted, and WARDROOM_ENCRYPTION is set here") +
                            ". A web process needs the same settings as the worker.")
    if wanted is None:
        return None
    try:
        return Seal(conn, Keyring(Mode.REQUIRED, wanted.store(home, create=False), wanted.kms(home)))
    except CryptoError as e:
        raise DatabaseError(f"The database cannot be read, because its keys cannot be: {e}") from e


def _missing(have: dict) -> dict[str, list[str]]:
    todo = {t: [c for c in cols if c not in have.get(t, ())] for t, (cols, _, _) in COLUMNS.items()}
    return {t: cols for t, cols in todo.items() if cols}


def _keyring(home: Path, wanted: Encryption, create: bool) -> Keyring:
    ring = None
    try:
        ring = Keyring(Mode.REQUIRED, wanted.store(home, create=create), wanted.kms(home), recovery_key=wanted.recovery_key)
        ring.patience = 30.0                                              # nothing else is waiting yet
        ring.open_now(INSTALL, PERSONAL, INSTALL, create=create)          # asks the KMS once: a wrong key shows now
        tried = older_kit(ring.store, wanted.recovery_key) if wanted.recovery_key else None
        if tried:
            log.warning("WARDROOM_RECOVERY_KEY names a recovery kit that has never been tried, instead of one that was, on %s. If that is not meant, set it back. "
                        "What was made before now opens with either, until somebody practises with the new one", tried)
        covered = ring.cover()
        if covered:
            log.info("%d keys that were not in the recovery kit yet are now", covered)
    except CryptoError as e:
        if ring:
            ring.release()
        raise DatabaseError(f"The database cannot be opened, because its keys cannot be: {e}") from e
    return ring


def _stay_gone(conn: sqlite3.Connection, store: KeyStore) -> None:
    """People whose keys were destroyed after they left (departures.py), and of whom there is something here all the same: it was cut
    off in between, or this is an older copy of the database. Without it they would look like people whose keys were lost."""
    for user_id in store.destroyed_users():
        if conn.execute("SELECT 1 FROM main.namespaces WHERE id=?1 AND kind='private' UNION ALL SELECT 1 FROM main.threads WHERE namespace_id=?1", (user_id,)).fetchone():
            conn.execute("BEGIN IMMEDIATE")
            try:
                clear(conn, user_id)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            log.info("the keys of %s were destroyed, so what this database still had of their private data is deleted", user_id)


def _has_its_keys(conn: sqlite3.Connection, seal: Seal, home: Path, wanted: Encryption, encrypted: dict, done: dict | None = None) -> None:
    """An older key store, put back, lacks the keys of what is newer. Going on would make new ones beside those that are
    still in the right store somewhere, and what is written under them would be lost when that one returns."""
    from . import rekey
    store = seal.ring.store
    _stay_gone(conn, store)
    have, destroyed = seal.ring.scopes(), seal.ring.destroyed_threads()
    threads = [i for (i,) in conn.execute("SELECT id FROM main.threads").fetchall() if (THREAD, i) not in have]
    deleted = [i for i in threads if i in destroyed]
    if deleted:                  # the database is the older one: these were deleted since, and are not to come back
        conn.execute("BEGIN IMMEDIATE")
        for thread in deleted:
            drop_thread(conn, thread)
        conn.execute("COMMIT")
        for thread in deleted:
            shutil.rmtree(home / "threads" / thread, ignore_errors=True)
        log.info("%d threads in this copy of the database were deleted after it was made, and are deleted again", len(deleted))
    missing = [i for i in threads if i not in destroyed]
    missing += sorted(rekey.lost(conn, store) - set(threads))
    spaces = [i for (i,) in conn.execute("SELECT id FROM main.namespaces").fetchall() if (PERSONAL, i) not in have]
    count = len(missing) + len(spaces)
    if not count:
        _clear_events(conn, seal)
        if _agreed(conn, store):                      # it was stopped after the new keys were made, and before the rest
            with on_disk(conn):
                repair(conn, seal, home, encrypted, done or {})
                _settle(conn, store)
        return
    said = f"the key store has no keys for {len(missing)} threads and {len(spaces)} namespaces that are in the database"
    if wanted.keys_are_lost != str(count) and not _agreed(conn, store):            # the number, so that the setting, forgotten, does not agree to the next loss
        raise DatabaseError(f"The database cannot be opened: {said}. It is probably an older copy of the key store; put the newest one back. If there is "
                            f"no better one, start with WARDROOM_KEYS_ARE_LOST={count}: what those keys open cannot be read again, and the rest can be used.")
    log.warning("%s. They get new ones, and what cannot be read is set aside", said)
    mark = secrets.token_hex(8)
    with on_disk(conn):          # the marks go together, and so do the new keys and what is put in place of what they do not open
        conn.execute("INSERT INTO main.settings VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=excluded.value", (ACCEPTED, json.dumps(mark)))
        store.set_fact(ACCEPTED, mark, instead_of=store.fact(ACCEPTED))
        for namespace in spaces:
            seal.new_namespace(namespace)
        _clear_events(conn, seal)
        repair(conn, seal, home, encrypted, done or {})
        rekey.forget_lost(conn, store)
        _settle(conn, store)


def _agreed(conn: sqlite3.Connection, store: KeyStore) -> bool:
    """Whether a loss was accepted and not dealt with to the end. The mark is in both files, so a copy of one of them that was made
    meanwhile, and put beside the other later, does not agree to what is missing then."""
    mark = store.fact(ACCEPTED)
    row = conn.execute("SELECT value FROM main.settings WHERE key=?", (ACCEPTED,)).fetchone()
    return bool(mark and row and json.loads(row[0]) == mark)


def _settle(conn: sqlite3.Connection, store: KeyStore) -> None:
    conn.execute("DELETE FROM main.settings WHERE key=?", (ACCEPTED,))
    store.drop_fact(ACCEPTED)


def _clear_events(conn: sqlite3.Connection, seal: Seal) -> None:
    """Events for everybody that are under an earlier key of the install's own, which a recovery may have had to replace. With a
    better key store, put back later, they are gone all the same: notices such as "settings changed", which nobody wrote."""
    rows = conn.execute("SELECT rowid, data FROM main.events WHERE COALESCE(owner_id, '')='' OR substr(owner_id, 1, 1) IN ('*', '@')").fetchall()
    gone = [(i,) for i, data in rows if isinstance(data, str) and data.startswith(values.ENC_1) and seal.ring.store.data_key(data[len(values.ENC_1):].split(":")[0]) is None]
    if gone:
        conn.executemany("DELETE FROM main.events WHERE rowid=?", gone)
    # What was done about people stays on record; only the reasons were under that key. So does what the security watch did.
    rows = conn.execute("SELECT rowid, reason FROM main.watch_log WHERE reason IS NOT NULL").fetchall()
    conn.executemany("UPDATE main.watch_log SET reason=NULL WHERE rowid=?", [(i,) for i, text in rows if isinstance(text, str) and text.startswith(values.ENC_1)
                                                                              and seal.ring.store.data_key(text[len(values.ENC_1):].split(":")[0]) is None])
    rows = conn.execute("SELECT rowid, reason FROM main.people_log WHERE reason IS NOT NULL").fetchall()
    gone = [(i,) for i, text in rows if isinstance(text, str) and text.startswith(values.ENC_1) and seal.ring.store.data_key(text[len(values.ENC_1):].split(":")[0]) is None]
    if gone:
        conn.executemany("UPDATE main.people_log SET reason=NULL WHERE rowid=?", gone)
        log.warning("the reasons of %d entries in the record about people cannot be read any more, because the install's own key was lost. The entries are kept", len(gone))


def _rows(conn: sqlite3.Connection, table: str, after: int):
    return conn.execute(f"SELECT rowid AS rid, * FROM main.{table} WHERE rowid > ? ORDER BY rowid LIMIT {BATCH}", (after,)).fetchall()


def _convert(conn: sqlite3.Connection, seal: Seal, home: Path, state: dict, going: str, todo: dict[str, list[str]]) -> None:
    """The columns in `todo`, in batches: each is one transaction with the note of how far it got, so this can be cut off
    at any point. Nothing in a value has to tell the two forms apart, which text that looks like a ciphertext could upset."""
    from .history import convert_history
    if state.get("state") != going:
        state = {"state": going, "done": {}, "todo": todo, "columns": state.get("columns", {}) if going == "encrypting" else {}}
        _set_state(conn, state)
    began, count, on = time.monotonic(), 0, going == "encrypting"
    log.info("%s what is in the database. This is done once, and starting again continues it", going)
    if not on and conn.execute("DELETE FROM main.own_keys").rowcount:
        log.warning("People's own API keys are not kept where nothing is encrypted, so they were removed")
    if on:
        for namespace in _namespaces(conn):
            seal.new_namespace(namespace)
        for (thread, namespace) in conn.execute("SELECT id, namespace_id FROM main.threads").fetchall():
            seal._open((namespace or INSTALL, THREAD, thread), create=True)
    for table, columns in todo.items():
        bound = COLUMNS[table][1]
        while columns:
            rows = _rows(conn, table, state["done"].get(table, -1))
            if not rows:
                break
            conn.execute("BEGIN IMMEDIATE")
            try:
                for raw in rows:
                    row = dict(raw)
                    rid = row.pop("rid")
                    if on:
                        if bound == UID and not row["uid"]:
                            row["uid"] = secrets.token_hex(8)
                        changed = {**seal.close(table, row, {c: row[c] for c in columns}), **({"uid": row["uid"]} if bound == UID else {})}
                    else:
                        changed = {c: seal.read(table, c, row[c], *(row[b] for b in bound)) for c in columns}
                    changed = {c: v for c, v in changed.items() if v != raw[c]}
                    if changed:
                        conn.execute(f"UPDATE main.{table} SET {', '.join(f'{c}=?' for c in changed)} WHERE rowid=?", (*changed.values(), rid))
                state["done"][table] = rows[-1]["rid"]
                _set_state(conn, state)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            count += len(rows)
    try:
        convert_history(conn, seal, home, on)
        clean(conn)
    except (sqlite3.Error, OSError) as e:
        raise DatabaseError(f"The database is converted, but what was in it before could not be cleared away: {e}. Close whatever else uses it, make room "
                            "for a second copy of it, and start again.") from e
    done = {t: [*state["columns"].get(t, []), *todo.get(t, [])] for t in {**state["columns"], **todo}}
    _set_state(conn, {"state": "on", "columns": done} if on else None)
    log.info("%d rows done in %.1f s", count, time.monotonic() - began)
    copies = list((home / "backups").glob("wardroom-v*.db")) if on and count else []          # none, where only a new and empty table was added
    if copies:
        log.warning("%d copies of the database from before encryption are in %s. They are removed 30 days after they were made; delete them sooner "
                    "if you do not need them", len(copies), home / "backups")


def clean(conn: sqlite3.Connection) -> None:
    """What was there is still in pages that are free now, and in the log beside the file."""
    def numbers() -> list:            # by which a server knows the rows (saving.py). SQLite keeps them, and does not promise to
        return [tuple(conn.execute(f"SELECT COUNT(*), TOTAL(rowid), MAX(rowid) FROM main.{t}").fetchone()) for t in COLUMNS]
    before = numbers()
    conn.execute("VACUUM")
    if numbers() != before and conn.execute("SELECT 1 FROM main.sqlite_master WHERE name='wr_copy'").fetchone():
        raise sqlite3.OperationalError("the rows have other numbers than on the server now. Delete the folder 'copy' in the data folder, and start again")
    if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise sqlite3.OperationalError("another program has it open")


def _namespaces(conn: sqlite3.Connection) -> set[str]:
    """Every one that any row names, whether or not there is a record of it."""
    found = {i for (i,) in conn.execute("SELECT id FROM main.namespaces UNION SELECT namespace_id FROM main.threads "
                                        "UNION SELECT owner_id FROM main.events WHERE thread_id IS NULL OR thread_id NOT IN (SELECT id FROM main.threads)").fetchall()}
    for table, (_, _, where) in COLUMNS.items():
        if where in ("namespace_id", "user_id"):
            found |= {i for (i,) in conn.execute(f"SELECT DISTINCT {where} FROM main.{table}").fetchall()}
    return {i for i in found if i and i[0] not in "*@"}


def damaged(conn: sqlite3.Connection, seal: Seal, home: Path, encrypted: dict, done: dict, apart: set[str] | None = None) -> tuple[dict, list[Path], list[str]]:
    """What does not open: {table: {row: [columns]}}, files, and the same for people to read. `encrypted` are the
    columns that are, which may not be all of COLUMNS yet: the others hold text that is not to be taken for damage. `done` is
    how far decrypting got. Values under the keys in `apart` are passed over; so are, if it is given, those whose key is refused,
    and their keys added to it."""
    from .history import damaged_history
    rows_of: dict[str, dict[int, list[str]]] = {}
    said = []
    for table, columns in encrypted.items():
        bound, after = COLUMNS[table][1], done.get(table, -1)
        while rows := _rows(conn, table, after):
            after = rows[-1]["rid"]
            for r in rows:
                for c in columns:
                    key_id = r[c].split(":")[2] if isinstance(r[c], str) and r[c].startswith(values.ENC_1) and r[c].count(":") >= 3 else ""
                    if apart is not None and key_id in apart:
                        continue
                    try:
                        seal.read(table, c, r[c], *(r[b] for b in bound))
                    except KMSRefused:
                        if apart is None:
                            raise
                        apart.add(key_id)
                    except (DecryptError, NoKeys) as e:         # anything else is about the keys, and not damage
                        rows_of.setdefault(table, {}).setdefault(r["rid"], []).append(c)
                        said.append(f"{table}.{c} {'/'.join(str(r[b]) for b in bound)}: {e}")
    files = damaged_history(conn, seal, home, apart)
    return rows_of, files, [*said, *map(str, files)]


GONE = "[could not be read any more]"
JSON_COLUMNS = {"settings": "{}", "meta": "{}", "state": "{}", "data": "{}", "value": "{}", "tags": "[]", "depends_on": "[]", "examples": "[]", "signals": "[]", "looks": "[]"}


def repair(conn: sqlite3.Connection, seal: Seal, home: Path, encrypted: dict, done: dict) -> int:
    """Set aside what cannot be read, as it is, and put something valid in its place, so that everything around it can be
    used again. An agent with a gap in its transcript could not be understood by the model, so it starts a new one."""
    refused: set[str] = set()
    rows_of, files, said = damaged(conn, seal, home, encrypted, done, refused)
    if refused:
        whose = sorted({k["user_id"] for k in map(seal.ring.store.data_key, refused) if k})
        log.warning("The keys of %d namespaces are refused, so what is in them was left alone: %s. See whether Vault still has every version of the "
                    "key, then try a restore with the recovery kit. Only if neither helps, `python -m wardroom.sealing give-up <namespace>` gives one a new key", len(whose), ", ".join(whose))
    if not said:
        return 0
    folder = home / "unreadable"
    folder.mkdir(mode=0o700, exist_ok=True)
    kept = folder / f"{time.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(3)}.jsonl"
    conn.execute("BEGIN IMMEDIATE")
    try:
        with open(kept, "x", encoding="utf-8") as f:
            def keep(table: str, row: dict) -> None:
                f.write(json.dumps({"table": table, "row": row}, ensure_ascii=False) + "\n")
            restarted = {row["agent_id"] for row in (_row(conn, "transcript", r) for r in rows_of.pop("transcript", {}))}
            for agent in sorted(restarted):
                for (rid,) in conn.execute("SELECT rowid FROM main.transcript WHERE agent_id=? ORDER BY seq", (agent,)).fetchall():
                    keep("transcript", _row(conn, "transcript", rid))
                conn.execute("DELETE FROM main.transcript WHERE agent_id=?", (agent,))
            for table, rows in rows_of.items():
                optional = {r["name"] for r in conn.execute(f"PRAGMA main.table_info({table})").fetchall() if not r["notnull"]}
                for rid, columns in rows.items():
                    row = _row(conn, table, rid)
                    if table != "own_keys":                 # a key is gone when it is removed, and that file is not looked at then
                        keep(table, row)
                    new = {c: JSON_COLUMNS.get(c) or (None if c in optional else f"unreadable-{rid}" if c == "key" else GONE) for c in columns}
                    seal._open(seal.scope_of(table, row), create=True)
                    closed = seal.close(table, row, new)
                    conn.execute(f"UPDATE main.{table} SET {', '.join(f'{c}=?' for c in new)} WHERE rowid=?", (*(closed[c] for c in new), rid))
            for agent in sorted(restarted):
                thread = seal._thread(agent)
                if thread:
                    seal._open(seal._of_thread(thread), create=True)
                    note = seal.close("inbox", {"agent_id": agent, "thread_id": thread, "kind": "notice", "sender": "system", "wake": 0, "created_at": now(), "available_at": now(),
                                                "data": "{}", "body": "What you had said and done so far was damaged and could not be read any more, so you start afresh. "
                                                "Look at the task board, the decisions and the workspace to see where things stand."})
                    conn.execute(f"INSERT INTO main.inbox ({', '.join(note)}) VALUES ({', '.join('?' * len(note))})", tuple(note.values()))
            f.flush()
            os.fsync(f.fileno())
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        kept.unlink(missing_ok=True)
        raise
    for path in files:
        path.replace(folder / f"{path.relative_to(home / 'threads').parts[0]}-{path.name}")
    log.warning("%d things could not be read. They were set aside in %s, and replaced:\n  %s", len(said), folder, some(said))
    return len(said)


def _row(conn: sqlite3.Connection, table: str, rid: int) -> dict:
    return dict(conn.execute(f"SELECT * FROM main.{table} WHERE rowid=?", (rid,)).fetchone())


def some(said: list[str]) -> str:
    return "\n  ".join(said[:20]) + (f"\n  ... and {len(said) - 20} more" if len(said) > 20 else "")


def _give_up(seal: Seal, namespace_id: str, sure: bool, ask: Callable[[str], str]) -> None:
    """A namespace whose key is refused for good gets a new one at the next start, and what it has is set aside there."""
    row = seal.ring.store.user(namespace_id)
    if namespace_id == INSTALL or row is None:
        raise DatabaseError(f"There is no namespace {namespace_id} with a key.")
    if not seal.ring.refuses(namespace_id):
        raise DatabaseError(f"The key of {namespace_id} can be used. Nothing was changed.")
    if recovery.forms(row["recovery"]) and not sure:
        raise DatabaseError(f"The recovery kit has a key for {namespace_id}, so what is in it can probably be saved: run `python -m wardroom.recovery_kit restore` with three "
                            f"holders. Nothing was changed. If that did not bring it back, `give-up {namespace_id} {SURE}` goes on.")
    if ask(f"What {namespace_id} has written cannot be read again after this. It may only be refused for now: see first whether Vault still has every version of its key.\n"
           f"Type {namespace_id} to give it up: ").strip() != namespace_id:
        raise DatabaseError("Nothing was changed.")
    with seal.ring.store.moving_keys() as mine:
        if not mine:
            raise DatabaseError("Something else is moving or replacing keys just now. Nothing was changed. Try again when it is done.")
        before = copy_beside(seal.ring.store, "give-up")
        seal.ring.store.forget_users([namespace_id])
    log.info("The key store as it was is %s", before)
    log.info("The key of %s is forgotten. Start Wardroom: it says how to go on without it. What the namespace had written cannot be read again.", namespace_id)


def alone(conn: sqlite3.Connection) -> None:
    """Nobody else gets at the database while `conn` is open."""
    conn.execute("PRAGMA locking_mode=EXCLUSIVE")
    try:
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("COMMIT")
    except sqlite3.OperationalError:
        raise DatabaseError("Wardroom is running. Stop it first.") from None


def main(argv: list[str], ask: Callable[[str], str] = input) -> int:
    """`python -m wardroom.sealing decrypt | repair | give-up`, with the service stopped."""
    from . import config, saving
    from .db import DB
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if argv not in (["decrypt"], ["repair"]) and not (argv[:1] == ["give-up"] and (len(argv) == 2 or argv[2:] == [SURE])):
        print(f"usage: python -m wardroom.sealing decrypt | repair | give-up <namespace> [{SURE}]")
        return 2
    try:
        cfg = config.load()
        if not cfg.db_path.exists() or cfg.encryption is None:
            raise DatabaseError("There is no database here, or WARDROOM_ENCRYPTION is not set as it was.")
        if cfg.database_url and argv == ["decrypt"]:
            raise DatabaseError("What is kept on a database server cannot be decrypted: it would stay readable in the server's own logs and backups.")
        db, seal = DB(cfg.db_path), None
        only = None
        try:
            only = saving.stopped(cfg)
            alone(db.conn)
            state = state_of(db.conn)
            if state.get("state") not in ("on", "decrypting"):
                raise DatabaseError("The database is not encrypted, or encrypting it was not finished. Start Wardroom to finish that.")
            seal = Seal(db.conn, _keyring(cfg.home, cfg.encryption, create=False))
            state.setdefault("done", {})
            encrypted, reached = (state["todo"], state["done"]) if state["state"] == "decrypting" else (state["columns"], {})
            _has_its_keys(db.conn, seal, cfg.home, cfg.encryption, encrypted, reached)       # with an older key store, good content looks damaged
            if argv[0] == "give-up":
                _give_up(seal, argv[1], len(argv) == 3, ask)
                return 0
            if argv == ["repair"]:
                if not repair(db.conn, seal, cfg.home, encrypted, reached):
                    log.info("Everything can be read. There is nothing to repair.")
                return 0
            _, _, said = damaged(db.conn, seal, cfg.home, encrypted, reached)
            if said:
                raise DatabaseError(f"Nothing was changed, because some of it cannot be read:\n  {some(said)}\nIf there is no better copy of the database or the key "
                                    "store, run `python -m wardroom.sealing repair` first: it sets these aside and puts placeholders in their place.")
            _convert(db.conn, seal, cfg.home, state, "decrypting", encrypted)
        finally:
            db.conn.close()
            if only:
                only.close()
            if seal:
                seal.ring.release()
    except (DatabaseError, CryptoError, ValueError) as e:
        log.error("%s", e)
        return 1
    log.info("The database is not encrypted any more. Remove WARDROOM_ENCRYPTION before starting Wardroom. The keys were left where they are.")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main(sys.argv[1:]))
