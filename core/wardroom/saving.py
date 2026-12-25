"""A worker's tables are an SQLite file beside it, its working copy, and what changes in it is saved to a PostgreSQL server in batches, by a
thread of its own (docs/SCALE.md, step 5). Agents never wait for the server, except where something must not happen before it is written down:

    await saver.saved()         everything changed up to now is on the server

  what changed   triggers note the number of each changed row in `wr_changed`
  a batch        the present form of those rows, read in one snapshot, so it holds whole transactions; written in one transaction there
  a fence        each batch checks who writes. A worker that was thought dead and is not is refused, once another has taken over
  a new worker   makes its working copy from the server (`load`)
  the feed       each batch says which rows it changed, for those who follow with a copy of their own (following.py)

Rows are known by SQLite's number for them, which stays what it is as long as the file is not rewritten: whoever runs VACUUM calls `note_all`.
Encrypted values are saved as they are in the file: encrypted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import signal
import sqlite3
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from . import postgres, upgrade
from .secretfile import only_one

if TYPE_CHECKING:
    from .db import DB

log = logging.getLogger("wardroom")
EVERY = 0.02             # seconds between two batches when nobody waits
LOOK = 2.0               # and after which one that has nothing to save looks whether somebody else has taken over
OWN = ("wr_changed", "wr_copy")
FEED = 20_000            # batches the feed goes back. Whoever is further behind loads everything again
TOLD = 100_000           # rows of one batch that are named one by one; of a larger one the feed says only that everything may have changed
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
    def __init__(self, conn: sqlite3.Connection, path: Path, server: postgres.Server, worker: int, there: Any = None, done: int = 0):
        """`conn`: the engine's, used here from the event loop's thread alone. `worker`: its number, from `take_over`. `there`: the first
        connection, which has the lock that keeps other workers away."""
        self.conn, self.path, self.server, self.worker, self._there = conn, path, server, worker, there
        self.done = done                           # everything up to this change is on the server
        self.trouble: Exception | None = None
        self.batches = self.rows = 0
        self.batch = there.execute("SELECT batch FROM main.wr_worker").fetchone()[0] if there else 0          # the number of the last one, which goes on from worker to worker
        self._whole = False                        # the next batch is everything there is, instead of whatever the server has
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
        there, looked = self._there, time.monotonic()
        while True:
            self._wake.wait(EVERY)
            self._wake.clear()
            last = self._stop
            try:
                if there is None or there.closed:
                    there = self._again(mine)
                if self._batch(mine, there):
                    looked = time.monotonic()
                elif time.monotonic() - looked > LOOK:
                    looked = time.monotonic()
                    if there.execute("SELECT worker FROM wr_worker").fetchone()[0] != self.worker:
                        raise Fenced("another worker has taken over")
            except Fenced as e:
                self._fail(e)
                return
            except (psycopg.OperationalError, upgrade.DatabaseError) as e:          # the server is away, or its password: the changes stay noted, and whoever waits goes on waiting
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

    def _again(self, mine: sqlite3.Connection) -> Any:
        """A new connection after one was lost. It needs the lock, which the server may keep for a while for the session that is gone."""
        import psycopg
        there = self.server._open()
        try:
            worker, saved = there.execute("SELECT worker, saved FROM wr_worker").fetchone()
            if worker != self.worker:
                raise Fenced("another worker has taken over")
            if not self.server.locked(there):
                raise psycopg.OperationalError("the lock is still with the connection that was lost")
            if saved < self.done:
                log.warning("the database server has less than it had confirmed, as after a change to a standby that was behind. Everything is saved there again")
                mine.execute("BEGIN IMMEDIATE")
                note_all(mine)
                mine.execute("COMMIT")
                self._whole = True
        except BaseException:
            if mine.in_transaction:
                mine.execute("ROLLBACK")
            there.close()
            raise
        return there

    def _fail(self, e: Exception) -> None:
        self._answer(self.done, e)

    def _batch(self, mine: sqlite3.Connection, there: Any) -> bool:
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
            return False
        from psycopg import errors
        try:
            self._send(there, noted, found, top)
        except errors.DivisionByZero:
            raise Fenced("another worker has taken over") from None
        self._whole = False
        self.batches += 1
        self.rows += sum(map(len, noted.values()))
        self._answer(top, None)
        return True

    def _number(self, table: str) -> str:
        return "id" if self._shape[table][1] else "rowid"

    def _send(self, there: Any, noted: dict, found: dict, top: int) -> None:
        with there.pipeline(), there.transaction():
            batch = there.execute("UPDATE wr_worker SET saved=%s, filled=1, batch=batch+1 WHERE worker=%s RETURNING batch", (top, self.worker))         # taking over waits for this transaction
            there.execute("SELECT 1 / (SELECT COUNT(*) FROM wr_worker WHERE worker=%s)", (self.worker,))        # fails, and the whole batch with it, if another had taken over before
            told = None if self._whole or sum(map(len, noted.values())) > TOLD else json.dumps({t: list(numbers) for t, numbers in noted.items()})
            there.execute("INSERT INTO wr_feed (batch, changed) SELECT batch, %s FROM wr_worker WHERE worker=%s", (told, self.worker))
            there.execute("DELETE FROM wr_feed WHERE batch <= (SELECT batch FROM wr_worker) - %s", (FEED,))
            there.execute("SELECT pg_notify('wardroom_saved', '')")
            for t in self._shape if self._whole else ():
                if t not in ONLY_ADDED_TO:
                    there.execute(f"DELETE FROM {t}")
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
        self.batch = batch.fetchone()[0]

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
    looking = server._open()
    try:
        fresh = looking.execute("SELECT to_regclass('main.wardroom_facts')").fetchone()[0] is None
    finally:
        looking.close()
    made = DB.__new__(DB)
    DB.__init__(made, Path(), server.url, server.password_file)
    conn = made.conn
    try:
        conn.execute("BEGIN")
        if conn.execute("SELECT to_regclass('main.wr_worker')").fetchone()[0] is None:
            for t in made.tables():
                conn._real.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS wr_{t}_rowid ON main.{t} (rowid)")
                if fresh and t not in ONLY_ADDED_TO:
                    conn._real.execute(f"DELETE FROM main.{t}")          # what making the tables put there: the working copy has its own
            conn._real.execute("CREATE TABLE main.wr_worker (only_one INT PRIMARY KEY DEFAULT 1 CHECK (only_one = 1), worker BIGINT NOT NULL, saved BIGINT NOT NULL DEFAULT 0, "
                               "filled INT NOT NULL DEFAULT 0, name TEXT NOT NULL)")
            # A Wardroom that asked the server itself, for one version, may have worked with it: then what is there is loaded like any other
            conn._real.execute("INSERT INTO main.wr_worker (worker, name, filled) VALUES (0, gen_random_uuid()::text, %s)", (int(not fresh),))
        if conn.execute("SELECT to_regclass('main.wr_feed')").fetchone()[0] is None:
            conn._real.execute("ALTER TABLE main.wr_worker ADD COLUMN batch BIGINT NOT NULL DEFAULT 0")
            conn._real.execute("CREATE TABLE main.wr_feed (batch BIGINT PRIMARY KEY, mark TEXT NOT NULL DEFAULT gen_random_uuid()::text, changed TEXT)")
            conn._real.execute("INSERT INTO main.wr_feed (batch) VALUES (0)")
        conn.execute("COMMIT")
    finally:
        made.close()


def take_over(there: Any) -> tuple[int, bool]:
    """The number of a new worker, and whether something was saved before. From here on whoever was before is refused."""
    worker, filled = there.execute("UPDATE main.wr_worker SET worker = worker + 1, saved = 0 RETURNING worker, filled").fetchone()
    return worker, bool(filled)


def load(server: postgres.Server, conn: sqlite3.Connection, everything: bool = False, finish: Callable[[], Any] | None = None) -> tuple[int, str]:
    """What is on the server into the empty tables of a new working copy. `everything`: they are not empty, and nothing in them refuses to go.
    `finish` commits it, if not this. Returns the last batch that is in it, and its mark."""
    there = server._open()
    try:
        there.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        last = there.execute("SELECT batch, mark FROM main.wr_feed ORDER BY batch DESC LIMIT 1").fetchone()
        if last is None:
            raise upgrade.DatabaseError("The database on the server is not whole, as while a backup is being put back.")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for t in tables(conn):
                names, by_id = columns(conn, t)
                cols = names if by_id else ["rowid", *names]
                if everything or t not in ONLY_ADDED_TO:
                    conn.execute(f"DELETE FROM main.{t}")
                with there.cursor(name=f"load_{t}") as rows:
                    rows.itersize = 2000
                    rows.execute(f"SELECT {', '.join(cols)} FROM main.{t} ORDER BY {'id' if by_id else 'rowid'}")
                    conn.executemany(f"INSERT INTO main.{t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", (tuple(r) for r in rows))
            finish() if finish else conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return last[0], last[1]
    finally:
        there.close()


def still_good(path: Path, there: Any) -> bool:
    """Whether the file is what this worker left, nobody has worked since, and it has all that the server has. After a power cut the file
    can be the older one of the two."""
    if not path.exists():
        return False
    name, worker, saved = there.execute("SELECT name, worker, saved FROM main.wr_worker").fetchone()
    try:
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            mine = conn.execute("SELECT name, worker FROM wr_copy").fetchone()
            latest = conn.execute("SELECT COALESCE(MAX(n), 0) FROM wr_changed").fetchone()[0]
            noted = conn.execute("SELECT COUNT(*) FROM wr_changed WHERE n > ?", (saved,)).fetchone()[0]
            if upgrade.version_of(conn) != upgrade.VERSION or conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                return False
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    if mine != (name, worker) and latest:
        log.warning("another worker has used the database since: the working copy is made again")
    # Not all noted: the server is older than what it had confirmed, because a backup was put back there. What it has counts.
    return mine == (name, worker) and latest >= saved and noted == latest - saved


def stopped(cfg, copy: bool = True) -> Any:
    """For commands that need Wardroom not to run: keeps every other one away from the server until it is closed. None if nothing is on a server.
    `copy`: the command works on the copy here, so that has to be the present one; what it changes is saved at the next start."""
    if not cfg.database_url:
        return None
    server = postgres.Server(cfg.database_url, cfg.database_password_file)
    try:
        there = server.engine()._real
    except upgrade.DatabaseError as e:
        raise upgrade.DatabaseError("Wardroom is running. Stop it first." if "Another Wardroom" in str(e) else str(e)) from None
    if copy and not still_good(cfg.db_path, there):
        there.close()
        raise upgrade.DatabaseError("The copy of the database here is not the present one. Start Wardroom on this machine and stop it again, then repeat this.")
    return there


class Copy:
    """The working copy of one process: made or found again at the start, saved while it runs."""

    def __init__(self, path: Path, url: str, password_file: str = ""):
        import psycopg
        self.path, self.server = path, postgres.Server(url, password_file)
        self.saver: Saver | None = None
        self._new = self._started = False
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._folder = self._only_here()
        try:
            prepare(self.server)
            self._there = self.server._engine()
            self._again = self._still_good()
            if not self._again:
                for end in ("", "-wal", "-shm"):
                    path.with_name(path.name + end).unlink(missing_ok=True)
        except BaseException as e:
            self._folder.close()
            if isinstance(e, psycopg.Error):
                raise upgrade.DatabaseError(f"The database server cannot be used: {e}") from None
            if isinstance(e, PermissionError):             # Windows: a file that somebody has open
                raise upgrade.DatabaseError(f"The working copy has to be made again, and another program has {path} open. Stop the unlock service, then start again.") from None
            raise

    def _only_here(self) -> ExitStack:
        """The folder is one process's, also while the server cannot say who is at work: two would write to one file, each for the other."""
        until = time.monotonic() + postgres.WAIT_FOR_LOCK
        while True:
            held = ExitStack()
            if held.enter_context(only_one(self.path.parent / ".lock")):
                return held
            held.close()
            if time.monotonic() > until:
                raise upgrade.DatabaseError("Another Wardroom is using this data folder. Stop it first.")
            time.sleep(0.2)

    def _still_good(self) -> bool:
        return still_good(self.path, self._there)

    def begin(self, db: "DB", encrypted: bool = False) -> None:
        """Fill the copy. Saving begins with `start`, so that a new install is encrypted before anything of it leaves this machine."""
        conn, there = db.conn, self._there
        name, saved = there.execute("SELECT name, saved FROM main.wr_worker").fetchone()
        worker, filled = take_over(there)
        if not self._again and filled:
            began = time.monotonic()
            load(self.server, conn)
            db.forget()
            log.info("the working copy was made in %.1f s", time.monotonic() - began)
        if filled and encrypted and not conn.execute("SELECT 1 FROM main.settings WHERE key='encryption'").fetchone():
            raise upgrade.DatabaseError("What is in this database on the server is not encrypted, and it cannot be made so afterwards: it would stay readable in the server's "
                                        "own logs and backups. Give Wardroom an empty database, or unset WARDROOM_ENCRYPTION.")
        take_note(conn, False)
        self._new = not filled
        conn.execute("CREATE TABLE IF NOT EXISTS main.wr_copy (only_one INTEGER PRIMARY KEY CHECK (only_one = 1), name TEXT NOT NULL, worker INTEGER NOT NULL)")
        conn.execute("INSERT INTO main.wr_copy VALUES (1, ?, ?) ON CONFLICT (only_one) DO UPDATE SET name=excluded.name, worker=excluded.worker", (name, worker))
        done = saved if self._again else 0
        there.execute("UPDATE main.wr_worker SET saved=%s WHERE worker=%s", (done, worker))
        self.saver = Saver(conn, self.path, self.server, worker, there, done)

    def start(self) -> None:
        if self._new:
            note_all(self.saver.conn)
        self.saver.start()
        self._started = True

    def give_up(self) -> None:
        """The start failed. The lock on the server goes, for whoever tries next."""
        if self._started:
            self.saver.stop()
        self._there.close()
        self._folder.close()

    async def saved(self) -> None:
        await self.saver.saved()

    async def watch(self) -> None:
        """Forget what is saved; and stop the process once nothing can be saved any more: whoever has taken over does the work."""
        while not self.saver.trouble:
            await asyncio.sleep(1)
            self.saver.tidy()
        log.error("this worker stops, because what it does cannot be saved: %s", self.saver.trouble)
        signal.raise_signal(signal.SIGTERM)

    def end(self) -> None:
        self.saver.stop()
        self._folder.close()
        if self.saver.trouble:
            log.error("the last changes were not saved: %s", self.saver.trouble)
