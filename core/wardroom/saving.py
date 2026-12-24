"""A worker's tables are an SQLite file beside it, its working copy, and what changes in it is saved to a PostgreSQL server in batches, by a
thread of its own (docs/SCALE.md, step 5). Agents never wait for the server, except where something must not happen before it is written down:

    await saver.saved()         everything changed up to now is on the server

  what changed   triggers note the number of each changed row in `wr_changed`
  a batch        the present form of those rows, read in one snapshot, so it holds whole transactions; written in one transaction there
  a fence        each batch checks who writes. A worker that was thought dead and is not is refused, once another has taken over
  a new worker   makes its working copy from the server (`load`)

Rows are known by SQLite's number for them, which stays what it is as long as the file is not rewritten: whoever runs VACUUM calls `note_all`.
Encrypted values are saved as they are in the file: encrypted.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from . import postgres

log = logging.getLogger("wardroom")
EVERY = 0.02             # seconds between two batches when nobody waits
OWN = ("wr_changed",)
ONLY_ADDED_TO = {"people_log": ("reason", "uid"), "watch_log": ("reason", "uid")}          # and what may change in them: both databases refuse the rest


class Fenced(Exception):
    """Another worker has taken over."""


def tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'") if not r[0].startswith("sqlite_") and r[0] not in OWN]


def columns(conn: sqlite3.Connection, table: str) -> tuple[list[str], bool]:
    """Its columns, and whether the number of a row is one of them (`id`)."""
    rows = conn.execute(f"PRAGMA main.table_info({table})").fetchall()
    return [r[1] for r in rows], any(r[1] == "id" and r[2].upper() == "INTEGER" and r[5] for r in rows)


def take_note(conn: sqlite3.Connection, everything: bool) -> None:
    """The triggers. `everything`: the server has nothing yet, so each row counts as changed."""
    conn.execute("PRAGMA recursive_triggers=ON")          # without it nobody is told of a row that INSERT OR REPLACE took away
    conn.execute("CREATE TABLE IF NOT EXISTS main.wr_changed (n INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT NOT NULL, r INTEGER NOT NULL)")
    for t in tables(conn):
        for what, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
            conn.execute(f"CREATE TRIGGER IF NOT EXISTS main.wr_{t}_{what.lower()} AFTER {what} ON {t} BEGIN INSERT INTO wr_changed (t, r) VALUES ('{t}', {row}.rowid); END")
    if everything:
        note_all(conn)


def note_all(conn: sqlite3.Connection) -> None:
    for t in tables(conn):
        conn.execute(f"INSERT INTO main.wr_changed (t, r) SELECT '{t}', rowid FROM main.{t}")


class Saver:
    def __init__(self, conn: sqlite3.Connection, path: Path, server: postgres.Server, worker: int):
        """`conn`: the engine's, used here from the event loop's thread alone. `worker`: its number, from `take_over`."""
        self.conn, self.path, self.server, self.worker = conn, path, server, worker
        self.done = 0                              # everything up to this change is on the server
        self.trouble: Exception | None = None
        self.batches = self.rows = 0
        self._waiting: list[tuple[int, asyncio.AbstractEventLoop, asyncio.Future]] = []
        self._lock, self._wake, self._stop = threading.Lock(), threading.Event(), False
        self._shape = {t: columns(conn, t) for t in tables(conn)}
        self._thread = threading.Thread(target=self._run, name="saver", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop = True
        self._wake.set()
        self._thread.join(30)

    # ------------------------------------------------------------------ for the engine
    def latest(self) -> int:
        return self.conn.execute("SELECT COALESCE(MAX(n), 0) FROM main.wr_changed").fetchone()[0]

    async def saved(self) -> None:
        """Never inside a transaction: what is not committed cannot be saved, and this would wait for ever."""
        assert not self.conn.in_transaction
        n = self.latest()
        loop = asyncio.get_running_loop()
        with self._lock:                  # `_answer` holds it too, so nobody is put in the queue after the last answer
            if n <= self.done:
                return
            if self.trouble:
                raise self.trouble
            future = loop.create_future()
            self._waiting.append((n, loop, future))
        self._wake.set()
        await future

    # ------------------------------------------------------------------ the thread
    def _run(self) -> None:
        import psycopg
        mine = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        there = None
        while True:
            self._wake.wait(EVERY)
            self._wake.clear()
            last = self._stop
            try:
                if there is None or there.closed:
                    there = self.server._open()
                self._batch(mine, there)
            except Fenced as e:
                self._fail(e)
                return
            except psycopg.OperationalError as e:          # the server is away: the changes stay noted, and whoever waits goes on waiting
                log.warning("saving waits for the database server: %s", e)
                if there is not None:
                    there.close()                          # it may be half way through a batch
                if last:
                    self._fail(e)
                    return
                time.sleep(0.5)
            except Exception as e:
                log.exception("saving stopped")
                self._fail(e)
                return
            if last:
                there.close()
                mine.close()
                return

    def _fail(self, e: Exception) -> None:
        self._answer(self.done, e)

    def _batch(self, mine: sqlite3.Connection, there: Any) -> None:
        mine.execute("BEGIN")
        try:
            noted: dict[str, dict[int, None]] = {}
            top = self.done
            for n, t, r in mine.execute("SELECT n, t, r FROM wr_changed WHERE n > ? ORDER BY n", (self.done,)):
                noted.setdefault(t, {})[r] = None
                top = n
            found = {}
            for t in noted:
                numbers = list(noted[t])
                names, by_id = self._shape[t]
                have: list = []
                for i in range(0, len(numbers), 500):
                    some = numbers[i:i + 500]
                    have += mine.execute(f"SELECT {'' if by_id else 'rowid, '}{', '.join(names)} FROM {t} WHERE rowid IN ({','.join('?' * len(some))})", some).fetchall()
                found[t] = have
        finally:
            mine.execute("COMMIT")
        if top == self.done:
            return
        from psycopg import errors
        try:
            self._send(there, noted, found, top)
        except errors.DivisionByZero:
            raise Fenced("another worker has taken over") from None
        self.batches += 1
        self.rows += sum(map(len, noted.values()))
        self._answer(top, None)

    def _number(self, table: str) -> str:
        return "id" if self._shape[table][1] else "rowid"

    def _send(self, there: Any, noted: dict, found: dict, top: int) -> None:
        with there.pipeline(), there.transaction():
            there.execute("UPDATE wr_worker SET saved=%s WHERE worker=%s", (top, self.worker))         # taking over waits for this transaction
            for t, numbers in noted.items():          # all of them go first: two rows may have changed names with each other
                if t not in ONLY_ADDED_TO:
                    there.execute(f"DELETE FROM {t} WHERE {self._number(t)} = ANY(%s)", (list(numbers),))
            for t, rows in found.items():
                if rows:
                    names, by_id = self._shape[t]
                    cols = names if by_id else ["rowid", *names]
                    change = (f" ON CONFLICT ({self._number(t)}) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in ONLY_ADDED_TO[t])}" if t in ONLY_ADDED_TO else "")
                    there.cursor().executemany(f"INSERT INTO {t} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}){change}",
                                               [tuple(postgres._value(v) for v in row) for row in rows])
            there.execute("SELECT 1 / (SELECT COUNT(*) FROM wr_worker WHERE worker=%s)", (self.worker,))        # fails, and the whole batch with it, if another has taken over

    def _answer(self, top: int, e: Exception | None) -> None:
        """Everything up to `top` is on the server. `e`: and nothing more will be."""
        with self._lock:
            self.done, self.trouble = top, e
            ready = [w for w in self._waiting if e or w[0] <= top]
            self._waiting = [w for w in self._waiting if not (e or w[0] <= top)]
        for _, loop, future in ready:
            def tell(f=future):
                if not f.done():
                    f.set_exception(e) if e else f.set_result(None)
            loop.call_soon_threadsafe(tell)

    def tidy(self) -> None:
        """From the event loop's thread, now and then: what is on the server need not be noted any more."""
        self.conn.execute("DELETE FROM main.wr_changed WHERE n <= ? AND n < (SELECT MAX(n) FROM main.wr_changed)", (self.done,))


# ====================================================================== the server's side

def prepare(server: postgres.Server) -> None:
    """Wardroom's tables, numbered by the working copy, and who writes."""
    from .db import DB
    made = DB.__new__(DB)
    DB.__init__(made, Path(), server.url, server.password_file)
    conn = made.conn
    try:
        conn.execute("BEGIN")
        if conn.execute("SELECT to_regclass('main.wr_worker')").fetchone()[0] is None:
            for t in made.tables():
                conn._real.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS wr_{t}_rowid ON main.{t} (rowid)")
                if t not in ONLY_ADDED_TO:
                    conn._real.execute(f"DELETE FROM main.{t}")          # what making the tables put there: the working copy has its own
            conn._real.execute("CREATE TABLE main.wr_worker (only_one INT PRIMARY KEY DEFAULT 1 CHECK (only_one = 1), worker BIGINT NOT NULL, saved BIGINT NOT NULL DEFAULT 0)")
            conn._real.execute("INSERT INTO main.wr_worker (worker) VALUES (0)")
        conn.execute("COMMIT")
    finally:
        made.close()


def take_over(server: postgres.Server) -> tuple[int, bool]:
    """The number of a new worker, and whether something was saved before. From here on whoever was before is refused."""
    conn = server._open()
    try:
        worker, saved = conn.execute("UPDATE main.wr_worker SET worker = worker + 1 RETURNING worker, saved").fetchone()
        return worker, saved > 0
    finally:
        conn.close()


def load(server: postgres.Server, conn: sqlite3.Connection) -> None:
    """What is on the server into the empty tables of a new working copy."""
    there = server._open()
    try:
        there.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for t in tables(conn):
                names, by_id = columns(conn, t)
                cols = names if by_id else ["rowid", *names]
                if t not in ONLY_ADDED_TO:
                    conn.execute(f"DELETE FROM main.{t}")
                with there.cursor(name=f"load_{t}") as rows:
                    rows.itersize = 2000
                    rows.execute(f"SELECT {', '.join(cols)} FROM main.{t} ORDER BY {'id' if by_id else 'rowid'}")
                    conn.executemany(f"INSERT INTO main.{t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", (tuple(r) for r in rows))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        there.close()
