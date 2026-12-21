"""The tables of the security watch (watch.py). They are only added to a database that does not have them, and nothing that is
there is changed. So the version that brings them (upgrade.VERSION) can be any number that is higher than the one before.

  watch_signals    what the rules noticed about an agent: one row for each kind, with how often and a few examples
  watch_findings   what was worth a look: by which agent, what came of the look, whether it is paused, what a person decided
  watch_log        every step, and whose. Rows are only ever added; `reason` and `uid` can be written again, because encryption is
                   turned on and off, and what a reason says goes when its thread does

Text that says what somebody did or wrote is in `examples`, `signals`, `looks` and `reason`, which are encrypted (sealing.py). The rest is what
administrators may see of threads that are not theirs: who, when, what kind and how serious.
"""
from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_signals (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, mission_id TEXT, agent_id TEXT NOT NULL, kind TEXT NOT NULL, weight REAL NOT NULL,
  count INTEGER NOT NULL DEFAULT 0, looked INTEGER NOT NULL DEFAULT 0, first_at TEXT NOT NULL, last_at TEXT NOT NULL,
  examples TEXT NOT NULL DEFAULT '[]', UNIQUE (agent_id, kind));
CREATE INDEX IF NOT EXISTS watch_signals_mission ON watch_signals (mission_id) WHERE mission_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS watch_signals_thread ON watch_signals (thread_id);

CREATE TABLE IF NOT EXISTS watch_findings (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, mission_id TEXT, agent_id TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'agent',
  source TEXT NOT NULL, kinds TEXT NOT NULL DEFAULT '', level TEXT NOT NULL, status TEXT NOT NULL, verdict TEXT, sure TEXT, unlooked TEXT,
  held TEXT, held_at TEXT, agreed_owner TEXT, agreed_admin TEXT, decided TEXT, decided_by TEXT, decided_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, signals TEXT NOT NULL DEFAULT '[]', looks TEXT NOT NULL DEFAULT '[]');
CREATE INDEX IF NOT EXISTS watch_findings_thread ON watch_findings (thread_id);
CREATE INDEX IF NOT EXISTS watch_findings_open ON watch_findings (status);

CREATE TABLE IF NOT EXISTS watch_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, what TEXT NOT NULL, finding_id TEXT, thread_id TEXT, agent_id TEXT, by_id TEXT,
  reason TEXT, uid TEXT);
CREATE INDEX IF NOT EXISTS watch_log_finding ON watch_log (finding_id);
CREATE TRIGGER IF NOT EXISTS watch_log_stays BEFORE DELETE ON watch_log BEGIN SELECT RAISE(ABORT, 'the record of the security watch is only added to'); END;
CREATE TRIGGER IF NOT EXISTS watch_log_is_not_changed BEFORE UPDATE OF id, at, what, finding_id, thread_id, agent_id, by_id ON watch_log
  BEGIN SELECT RAISE(ABORT, 'the record of the security watch is only added to'); END;
"""


def drop_thread(conn: sqlite3.Connection, thread_id: str) -> None:
    """With a thread goes what was seen in it. The record keeps that something was done, and by whom, without the reasons."""
    for table in ("watch_signals", "watch_findings"):
        conn.execute(f"DELETE FROM main.{table} WHERE thread_id=?", (thread_id,))
    conn.execute("UPDATE main.watch_log SET reason=NULL WHERE thread_id=? AND reason IS NOT NULL", (thread_id,))
