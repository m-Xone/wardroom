"""A copy of the database for a process that only reads: it follows what the worker saves on the PostgreSQL server (saving.py), batch by batch.

Each batch there names the rows it changed. The follower reads the present form of all rows named since its own last batch in one snapshot, and
writes them to its file in one transaction, so whoever reads the file sees the database as it was after some batch and never half of one.

A batch has a number and a random mark. If the server does not have the follower's last batch with the same mark, the follower was away for too long
or a backup was put back on the server, and it loads everything again.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import postgres, saving, upgrade

log = logging.getLogger("wardroom")
LOOK = 1.0               # seconds after which it looks also if nobody has told it of anything


class Follower:
    def __init__(self, path: Path, server: postgres.Server, changed: Callable[[set[str] | None, set[str]], None] = lambda tables, lost: None):
        """`path`: a file with Wardroom's tables that nobody else writes. `changed`: called from the follower's thread after each step with the
        tables that changed, None for all of them, and those of them that lost rows."""
        self.path, self.server, self._changed = path, server, changed
        self.batch, self.mark = -1, ""
        self.loads = 0
        self.seen = float("-inf")          # when the server was last asked with success (time.monotonic): up to then nothing is missing here
        self._waiting: list[tuple[int, asyncio.AbstractEventLoop, asyncio.Future]] = []
        self._lock, self._stop = threading.Lock(), threading.Event()
        self._thread = threading.Thread(target=self._run, name="follower", daemon=True)
        self._mine = sqlite3.connect(path, isolation_level=None, timeout=10, check_same_thread=False)          # first this thread, then only its own
        for (name,) in self._mine.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
            self._mine.execute(f'DROP TRIGGER "{name}"')             # what they do was done where the change was made
        self._shape = {t: saving.columns(self._mine, t) for t in saving.tables(self._mine)}

    def start(self) -> None:
        """Returns when the copy is there."""
        self._load()
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(30)
        self._mine.close()

    async def reached(self, batch: int) -> None:
        """What was saved with this batch can be read here."""
        loop = asyncio.get_running_loop()
        with self._lock:
            if batch <= self.batch:
                return
            future = loop.create_future()
            self._waiting.append((batch, loop, future))
        await future

    # ------------------------------------------------------------------ the thread
    def _run(self) -> None:
        import psycopg
        there = ears = None
        while not self._stop.is_set():
            try:
                if there is None:
                    ears, there = self.server._open(), self.server._open()          # one of them only listens: what it is told during a query is kept for it
                    ears.execute("LISTEN wardroom_saved")
                self._step(there)
                for _ in ears.notifies(timeout=LOOK, stop_after=1):
                    pass
            except (psycopg.OperationalError, upgrade.DatabaseError) as e:
                log.warning("following waits for the database server: %s", e)
                for conn in (ears, there):
                    if conn is not None:
                        conn.close()
                there = ears = None
                self._stop.wait(0.5)
        for conn in (ears, there):
            if conn is not None:
                conn.close()

    def _load(self) -> None:
        began = time.monotonic()
        self.batch, self.mark = saving.load(self.server, self._mine, everything=True)
        self.loads += 1
        self._tell(None)
        self.seen = began

    def _step(self, there: Any) -> None:
        began = time.monotonic()
        there.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        try:
            feed = there.execute("SELECT batch, mark, changed FROM main.wr_feed WHERE batch >= %s ORDER BY batch", (self.batch,)).fetchall()
            known = bool(feed) and (feed[0][0], feed[0][1]) == (self.batch, self.mark)
            new = feed[1:]
            if known and not new:
                self.seen = began
                return
            again = not known or any(changed is None for _, _, changed in new)
            rows: dict[str, tuple[list[int], list[tuple]]] = {}
            if not again:
                named: dict[str, set[int]] = {}
                for _, _, changed in new:
                    for t, numbers in json.loads(changed).items():
                        named.setdefault(t, set()).update(numbers)
                for t, some in named.items():
                    names, by_id = self._shape[t]
                    cols = ", ".join(names if by_id else ["rowid", *names])
                    found = there.execute(f"SELECT {cols} FROM main.{t} WHERE {'id' if by_id else 'rowid'} = ANY(%s)", (list(some),)).fetchall()
                    rows[t] = list(some), [tuple(r) for r in found]
        finally:
            there.execute("ROLLBACK")
        if again:
            self._load()
            return
        self._write(rows)
        self.batch, self.mark = new[-1][0], new[-1][1]
        self._tell(set(rows), {t for t, (numbers, found) in rows.items() if len(found) < len(numbers)})
        self.seen = began

    def _write(self, rows: dict[str, tuple[list[int], list[tuple]]]) -> None:
        self._mine.execute("BEGIN IMMEDIATE")
        try:
            for t, (numbers, _) in rows.items():             # all of them go first, as in saving.py
                self._mine.executemany(f"DELETE FROM {t} WHERE rowid=?", ((n,) for n in numbers))
            for t, (_, found) in rows.items():
                names, by_id = self._shape[t]
                cols = names if by_id else ["rowid", *names]
                self._mine.executemany(f"INSERT INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", found)
            self._mine.execute("COMMIT")
        except BaseException:
            self._mine.execute("ROLLBACK")
            raise

    def _tell(self, tables: set[str] | None, lost: set[str] = frozenset()) -> None:
        self._changed(tables, lost)
        with self._lock:
            ready = [w for w in self._waiting if w[0] <= self.batch]
            self._waiting = [w for w in self._waiting if w[0] > self.batch]
        for _, loop, future in ready:
            loop.call_soon_threadsafe(lambda f=future: f.done() or f.set_result(None))
