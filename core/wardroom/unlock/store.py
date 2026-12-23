"""The unlock service's own database: security keys, requests, signatures, what was read, and the chain of log entries.

It is not the main database, and the main server never writes to it: an approval exists only if it is in here with a
signature this service checked. Entries of the chain and signatures are only added to (triggers say so); what changes is a
request's state, which the chain records as it goes.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .outlog import START, chain_hash

VERSION = 1
SCHEMA = """
-- state: pending until another administrator's key (or, for a further key, one's own) vouches for it; active. key_hash: of the public key,
-- so that one key cannot be registered to two accounts
CREATE TABLE IF NOT EXISTS keys (
  credential_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, label TEXT NOT NULL, alg INTEGER NOT NULL, public_key BLOB NOT NULL, key_hash TEXT NOT NULL UNIQUE,
  count INTEGER NOT NULL, added_at REAL NOT NULL, state TEXT NOT NULL, vouched_by TEXT, usable_at REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS challenges (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, challenge BLOB NOT NULL, expires REAL NOT NULL, data TEXT NOT NULL);
-- kind: access | renewal (of a legal hold). status: logging (until the log has the request), failed, waiting, lapsed, withdrawn, open, ended;
-- a renewal: waiting, lapsed, done. people: name and email of everybody named, as they were when they signed
CREATE TABLE IF NOT EXISTS requests (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, act TEXT NOT NULL, digest TEXT NOT NULL UNIQUE, by_id TEXT NOT NULL, namespace_id TEXT NOT NULL,
  thread_id TEXT, minutes INTEGER NOT NULL, emergency INTEGER NOT NULL, export INTEGER NOT NULL, hold_case TEXT, hold_days INTEGER,
  made_at REAL NOT NULL, status TEXT NOT NULL, approved_by TEXT, approved_at REAL, hold_by TEXT, opened_at REAL, ends_at REAL,
  ended_at REAL, held_until REAL, told_at REAL, mailed_at REAL, ended_told_at REAL, reviewed_by TEXT, reviewed_at REAL, review_note TEXT, of_request TEXT,
  people TEXT NOT NULL DEFAULT '{}', disabled_ack TEXT);
-- At most one emergency unlock that is not reviewed, whatever arrives at the same moment
CREATE UNIQUE INDEX IF NOT EXISTS one_emergency ON requests (emergency) WHERE emergency=1 AND reviewed_at IS NULL AND status IN ('logging','waiting','open','ended');
CREATE TABLE IF NOT EXISTS signatures (
  id INTEGER PRIMARY KEY AUTOINCREMENT, digest TEXT NOT NULL, act TEXT NOT NULL, user_id TEXT NOT NULL, credential_id TEXT NOT NULL,
  answer TEXT NOT NULL, at REAL NOT NULL, UNIQUE (digest, credential_id));
CREATE TABLE IF NOT EXISTS views (token_hash TEXT PRIMARY KEY, request_id TEXT NOT NULL, user_id TEXT NOT NULL, expires REAL NOT NULL);
-- what: rows | search | export. A search is here before it runs, whatever it finds
CREATE TABLE IF NOT EXISTS reads (id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL, at REAL NOT NULL, what TEXT NOT NULL, records TEXT NOT NULL, query TEXT);
CREATE TABLE IF NOT EXISTS chain (
  seq INTEGER PRIMARY KEY, at REAL NOT NULL, body TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL, receipt TEXT, recorded_at REAL);
CREATE TABLE IF NOT EXISTS mail (id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL, user_id TEXT NOT NULL, what TEXT NOT NULL,
  address TEXT, outcome TEXT NOT NULL, at REAL NOT NULL);
-- This service's own sign-in: a hand-over from Wardroom (web.py), then a cookie of its own origin. Hashes only, as in sessions.py
-- main_session: the hash of the Wardroom session it was handed over from, which has to be there still: signing out of Wardroom ends this one too
CREATE TABLE IF NOT EXISTS sessions (id_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, created_at REAL NOT NULL, last_used_at REAL NOT NULL, main_session TEXT NOT NULL);
-- A second administrator lets an emergency unlock of one namespace go ahead although people named here were disabled lately, for a day
-- Who vouched for whom, between accounts: one row the first time an administrator vouches for another's key. Vouching for one's own key
-- adds nothing, so a chain through an account's own keys keeps where it began; and nothing here goes when keys are forgotten
CREATE TABLE IF NOT EXISTS vouches (voucher_id TEXT NOT NULL, account_id TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (voucher_id, account_id));
-- A new administrator's first key needs two vouchers who are not linked to each other: the first waits here for the second
-- (bound to the key itself and its account, not only its id: a key registered later under the same id gets nothing of this)
CREATE TABLE IF NOT EXISTS pending_vouches (credential_id TEXT NOT NULL, key_hash TEXT NOT NULL, user_id TEXT NOT NULL, voucher_id TEXT NOT NULL, at REAL NOT NULL,
  PRIMARY KEY (credential_id, key_hash, user_id, voucher_id));
CREATE TABLE IF NOT EXISTS allowances (id TEXT PRIMARY KEY, namespace_id TEXT NOT NULL, people TEXT NOT NULL, by_id TEXT NOT NULL, until REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tickets_used (hash TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS facts (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS chain_stays BEFORE DELETE ON chain BEGIN SELECT RAISE(ABORT, 'the chain is only added to'); END;
CREATE TRIGGER IF NOT EXISTS chain_unchanged BEFORE UPDATE OF seq, at, body, prev, hash ON chain BEGIN SELECT RAISE(ABORT, 'the chain is only added to'); END;
CREATE TRIGGER IF NOT EXISTS signatures_stay BEFORE DELETE ON signatures BEGIN SELECT RAISE(ABORT, 'signatures are only added to'); END;
CREATE TRIGGER IF NOT EXISTS reads_stay BEFORE DELETE ON reads BEGIN SELECT RAISE(ABORT, 'what was read is only added to'); END;
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
        if sys.platform != "win32" and path.stat().st_mode & 0o077:
            path.chmod(0o600)
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        for pragma in ("busy_timeout=5000", "journal_mode=WAL", "synchronous=FULL"):
            self.conn.execute(f"PRAGMA {pragma}").fetchall()
        found = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if found > VERSION:
            raise RuntimeError(f"{path} was written by a newer Wardroom. Nothing was changed.")
        statement = ""
        for line in SCHEMA.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                self.conn.execute(statement)
                statement = ""
        # Vouching between accounts, from keys that were vouched for before `vouches` existed (it is kept from then on, keys or no keys)
        self.conn.execute("INSERT OR IGNORE INTO vouches (voucher_id, account_id, at) SELECT vouched_by, user_id, added_at FROM keys "
                          "WHERE vouched_by IS NOT NULL AND vouched_by != user_id AND state='active'")
        self.conn.execute(f"PRAGMA user_version={VERSION}")

    def close(self) -> None:
        self.conn.close()

    def all(self, sql: str, *params: Any) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def one(self, sql: str, *params: Any) -> dict | None:
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def val(self, sql: str, *params: Any) -> Any:
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
        return row[0] if row else None

    @contextmanager
    def tx(self) -> Iterator[None]:
        """All of it or none, also if the process stops half-way."""
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    def run(self, sql: str, *params: Any) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, params)

    # ------------------------------------------------------------------ the chain
    def append(self, body: str, at: float) -> dict:
        """A new entry after the last one. Not yet recorded outside."""
        with self.lock:
            last = self.conn.execute("SELECT seq, hash FROM chain ORDER BY seq DESC LIMIT 1").fetchone()
            seq, prev = (last[0] + 1, last[1]) if last else (1, START)
            entry = {"seq": seq, "at": at, "body": body, "prev": prev, "hash": chain_hash(prev, body)}
            self.conn.execute("INSERT INTO chain (seq, at, body, prev, hash) VALUES (:seq, :at, :body, :prev, :hash)", entry)
            return entry

    def unrecorded(self) -> list[dict]:
        return self.all("SELECT * FROM chain WHERE recorded_at IS NULL ORDER BY seq")

    def recorded(self, seq: int, receipt: str, at: float) -> None:
        self.run("UPDATE chain SET receipt=?, recorded_at=? WHERE seq=?", receipt, at, seq)

    def broken_link(self) -> int | None:
        """The first entry that does not follow from the one before, or None if the chain holds."""
        prev = START
        for r in self.all("SELECT seq, body, prev, hash FROM chain ORDER BY seq"):
            if r["prev"] != prev or r["hash"] != chain_hash(prev, r["body"]):
                return r["seq"]
            prev = r["hash"]
        return None
