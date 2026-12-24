"""Opening a database that another version of Wardroom wrote.

The version of the layout is SQLite's own `user_version`. Databases from before it was used read as 0.

  newer than this code   refused, untouched: an older Wardroom would quietly ignore what it does not know
  older                  copied to <home>/backups first, then changed in one transaction, version included. If anything
                         fails the database is exactly as it was and the service does not start
  the same               opened

The copy is what `./wardroom restore` puts back. Copies are removed once they are 30 days old.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

VERSION = 15                   # 1: engine state in columns; 2: owners; 3: settings and spending of each user; 4: namespaces; 5: goals; 6: budgets of goals; 7: sessions; 8: room for encryption; 9: what each person has read; 10: people's own API keys; 11: people who left; 12: summaries in transcripts, which an older version would send to the model as they are; 13: hosted apps; 14: the security watch, which only adds its own tables (watch_tables.py); 15: notices of supervised access
ADMIN_UNLOCK = 15              # the version that brought access_notices (unlock/service.py checks for it). Renumber both together
DEPARTURES = 11                # the version that brought people who left (db.py)
KEEP_DAYS = 30
PREFIX = "wardroom-v"           # wardroom-v<version>-<UTC time>.db; ops/wardroomctl.py lists them by this name
log = logging.getLogger("wardroom")


class DatabaseError(RuntimeError):
    """The database cannot be used as it is. The message is for the user and says what to do."""


def version_of(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def check_version(conn: sqlite3.Connection, path: Path) -> int:
    found = version_of(conn)
    if found > VERSION:
        raise DatabaseError(f"{path} was written by a newer Wardroom (database version {found}; this one knows up to {VERSION}). "
                            "Nothing was changed. Update Wardroom, or go back to an earlier copy with the 'restore' command of the "
                            "newer version.")
    return found


def back_up(conn: sqlite3.Connection, path: Path, version: int) -> Path:
    """A complete, checked copy of the open database, private to its owner."""
    folder = path.parent / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")[:-3]
    done, tmp = folder / f"{PREFIX}{version}-{stamp}.db", folder / f".{PREFIX}{version}-{stamp}.tmp"
    os.close(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        copy = sqlite3.connect(str(tmp), isolation_level=None)
        try:
            conn.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")       # one file, with nothing beside it to lose
            result = copy.execute("PRAGMA integrity_check(1)").fetchone()[0]
            if result != "ok":
                raise sqlite3.DatabaseError(f"the copy is damaged: {result}")
        finally:
            copy.close()
        os.replace(tmp, done)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return done


def forget_old_copies(path: Path) -> None:
    for copy in (path.parent / "backups").glob(f"{PREFIX}*.db"):
        try:
            if copy.stat().st_mtime < time.time() - KEEP_DAYS * 86_400:
                copy.unlink()
                log.info("removed a database copy older than %d days: %s", KEEP_DAYS, copy.name)
        except OSError:
            log.warning("could not remove the old database copy %s", copy)


def bring_up_to_date(conn: sqlite3.Connection, path: Path, change: Callable[[int], None]) -> None:
    """Run `change`, which takes a database of the version it is given to this one, unless there is nothing to do."""
    found = check_version(conn, path)
    if found == VERSION:
        return
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'").fetchone():
        try:
            copy = back_up(conn, path, found)
        except (OSError, sqlite3.Error) as e:
            raise DatabaseError(f"The database has to be upgraded, and it could not be copied first: {e}. Nothing was changed. "
                                f"Make room for a second copy of {path} and start again.") from e
        log.info("upgrading the database from version %d to %d; the copy from before is %s", found, VERSION, copy)
    conn.execute("BEGIN IMMEDIATE")
    try:
        change(found)
        conn.execute(f"PRAGMA user_version={VERSION}")
        conn.execute("COMMIT")
    except BaseException as e:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        if isinstance(e, Exception):
            raise DatabaseError(f"The database could not be upgraded: {e}. It was left as it was, so the previous Wardroom "
                                "still works with it.") from e
        raise
