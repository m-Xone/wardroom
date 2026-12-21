"""Another key for a thread, after somebody may have got hold of the one it has: everything in the thread is encrypted again.

It is written down in the database first, with the id that the new key will have, then the key is made, then rows and files go
over to it. Both keys are in the key store all the while, and every value says which it is under, so all of it can be read at
any point. If this is cut off, the next start of the service goes on with it.

The earlier key stays in the key store, though nothing in use is under it: copies of the database from before need it. The
note of the new one stays too. It is how an older key store, put back, is noticed: it has a key for the thread, only not this one.
"""
from __future__ import annotations

import json
import logging
import secrets
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from .crypto import CryptoError, DecryptError, KeyStore, KeyStoreError, KMSRefused, values
from .crypto.keyring import THREAD
from .history import rekey_history
from .upgrade import DatabaseError

if TYPE_CHECKING:
    from .sealing import Seal

NOTE = "thread-keys"            # a setting: thread -> {"key": the id of its new key, "done": bool}
BATCH = 500
log = logging.getLogger("wardroom")


def _noted(conn: sqlite3.Connection) -> dict[str, dict]:
    """Of the threads there are. One that was deleted is of no concern any more."""
    row = conn.execute("SELECT value FROM main.settings WHERE key=?", (NOTE,)).fetchone()
    there = {i for (i,) in conn.execute("SELECT id FROM main.threads").fetchall()} if row else set()
    return {t: n for t, n in json.loads(row[0]).items() if t in there} if row else {}


def _note(conn: sqlite3.Connection, noted: dict[str, dict]) -> None:
    conn.execute("INSERT INTO main.settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (NOTE, json.dumps(noted)))


def lost(conn: sqlite3.Connection, store: KeyStore) -> set[str]:
    """Threads with something under a key that this key store does not have: it is an older copy."""
    return {t for t, n in _noted(conn).items() if store.data_key(n["key"]) is None and (n["done"] or _any_under(conn, n["key"]))}


def forget_lost(conn: sqlite3.Connection, store: KeyStore) -> None:
    noted = _noted(conn)
    if noted:
        gone = lost(conn, store)
        _note(conn, {t: n for t, n in noted.items() if t not in gone})


def _under(columns: list[str], keys: set[str]) -> tuple[str, list[str]]:
    """The condition for a row with something under one of `keys`: the values begin with `wr-enc:1:<key>:`, and ';' comes after ':'."""
    found = [(f"({c} >= ? AND {c} < ?)", f"{values.ENC_1}{k}") for c in columns for k in sorted(keys)]
    return " OR ".join(f for f, _ in found), [text for _, start in found for text in (f"{start}:", f"{start};")]


def _any_under(conn: sqlite3.Connection, key_id: str) -> bool:
    from .sealing import COLUMNS
    for table, (columns, _, _) in COLUMNS.items():
        condition, params = _under(list(columns), {key_id})
        if conn.execute(f"SELECT 1 FROM main.{table} WHERE {condition} LIMIT 1", params).fetchone():
            return True
    return False


def replace(conn: sqlite3.Connection, seal: "Seal", home: Path, encrypted: dict, thread_id: str) -> list[str]:
    """A new key for one thread, with the service stopped. Returns what could not be read, and was left as it is."""
    noted = _noted(conn)
    if not conn.execute("SELECT 1 FROM main.threads WHERE id=?", (thread_id,)).fetchone():
        raise DatabaseError(f"There is no thread {thread_id}. Its id is in the address of its page.")
    if noted.get(thread_id, {"done": True})["done"]:
        noted[thread_id] = {"key": secrets.token_hex(8), "done": False}
        from .sealing import on_disk
        with on_disk(conn):
            _note(conn, noted)
    else:
        log.info("this was begun before, and cut off: going on with it")
    return _finish(conn, seal, home, encrypted, thread_id)


def go_on(conn: sqlite3.Connection, seal: "Seal", home: Path, encrypted: dict) -> None:
    """At the start of the service: what was cut off. If it cannot be done now that stops nobody, since everything can be read."""
    for thread_id, note in _noted(conn).items():
        if not note["done"]:
            try:
                log.info("encrypting thread %s again under its new key, which was cut off before", thread_id)
                left = _finish(conn, seal, home, encrypted, thread_id)
                if left:
                    log.warning("%d things in thread %s cannot be read, and are still under the old key", len(left), thread_id)
            except (CryptoError, OSError, sqlite3.Error) as e:
                log.error("thread %s is not under its new key altogether yet: %s. It can be read, and the next start tries again", thread_id, e)


def _finish(conn: sqlite3.Connection, seal: "Seal", home: Path, encrypted: dict, thread_id: str) -> list[str]:
    from .sealing import INSTALL, clean, on_disk
    store, noted = seal.ring.store, _noted(conn)
    namespace = conn.execute("SELECT namespace_id FROM main.threads WHERE id=?", (thread_id,)).fetchone()[0] or INSTALL
    with on_disk(conn):
        if store.data_key(noted[thread_id]["key"]) is None:
            seal.ring.replace_thread_key_now(namespace, thread_id, noted[thread_id]["key"])
        keys = store.data_keys(namespace, THREAD, thread_id)
        current = next((k["key_id"] for k in keys if k["current"]), None)
        if current is None:
            raise KeyStoreError(f"the key store has no key in use for thread {thread_id}")
        old = {k["key_id"] for k in keys} - {current}
        left = _rows_again(conn, seal, encrypted, old) + [str(p) for p in rekey_history(conn, seal, home, thread_id, old)]
        noted[thread_id] = {"key": current, "done": True}
        _note(conn, noted)
    try:
        clean(conn)
    except sqlite3.Error as e:
        log.warning("Everything is under the new key, but parts of the file that are free now may still hold the old values: %s. `VACUUM` clears them", e)
    return left


def _rows_again(conn: sqlite3.Connection, seal: "Seal", encrypted: dict, old: set[str]) -> list[str]:
    """Every value under a key in `old`, wherever it is, in batches."""
    from .sealing import COLUMNS
    left: list[str] = []
    for table, columns in encrypted.items():
        bound, after = COLUMNS[table][1], -1
        condition, params = _under(columns, old)
        while condition:
            rows = conn.execute(f"SELECT rowid AS rid, * FROM main.{table} WHERE rowid > ? AND ({condition}) ORDER BY rowid LIMIT {BATCH}", (after, *params)).fetchall()
            if not rows:
                break
            conn.execute("BEGIN IMMEDIATE")
            try:
                for raw in rows:
                    row = dict(raw)
                    after, texts = row.pop("rid"), {}
                    for c in columns:
                        if isinstance(row[c], str) and any(row[c].startswith(f"{values.ENC_1}{k}:") for k in old):
                            try:
                                texts[c] = seal.read(table, c, row[c], *(row[b] for b in bound))
                            except KMSRefused:
                                raise
                            except DecryptError as e:            # damaged before, and no worse now
                                left.append(f"{table}.{c} {'/'.join(str(row[b]) for b in bound)}: {e}")
                    if texts:
                        new = seal.close(table, row, texts)
                        if any(seal.read(table, c, new[c], *(row[b] for b in bound)) != text for c, text in texts.items()):
                            raise DecryptError(f"a row of {table} does not read the same under its new key. It was left as it is")
                        conn.execute(f"UPDATE main.{table} SET {', '.join(f'{c}=?' for c in texts)} WHERE rowid=?", (*(new[c] for c in texts), after))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    return left
