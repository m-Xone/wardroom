"""The store. SQLite with one connection, WAL, used only from the event-loop thread; or a PostgreSQL server, which postgres.py makes
understand what is written here for SQLite.

Everything durable lives here: threads, the human-visible conversation, every agent's private transcript
(append-only, replayed verbatim to the model so prompt caches and thinking blocks stay valid), every
agent's work queue (inbox), missions, the thread task queue, the inter-agent bus, sandboxes, memory.
"""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator

from . import postgres, state_columns, upgrade, watch_tables

if TYPE_CHECKING:
    from .sealing import Seal

LOCAL = "local"                # the one user of an install without sign-in
EVERYONE, ADMINS = "*", "@admin"      # who a live event is for, when it is not one user

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, issuer TEXT, subject TEXT, email TEXT, email_verified INTEGER NOT NULL DEFAULT 0, name TEXT,
  role TEXT NOT NULL DEFAULT 'member', status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL, last_seen_at TEXT,
  UNIQUE (issuer, subject));

-- Whose private data is kept although they left (departures.py)
CREATE TABLE IF NOT EXISTS legal_holds (user_id TEXT PRIMARY KEY, set_by TEXT, set_at TEXT NOT NULL, reason TEXT NOT NULL);
-- What was done about people, and by whom (NULL: the service). Rows are only ever added. `reason` and `uid` can be written again,
-- because encryption is turned on and off
CREATE TABLE IF NOT EXISTS people_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, by_id TEXT, what TEXT NOT NULL, about_id TEXT NOT NULL, reason TEXT, uid TEXT);
CREATE TRIGGER IF NOT EXISTS people_log_stays BEFORE DELETE ON people_log BEGIN SELECT RAISE(ABORT, 'the record of what was done about people is only added to'); END;
CREATE TRIGGER IF NOT EXISTS people_log_is_not_changed BEFORE UPDATE OF id, at, by_id, what, about_id ON people_log
  BEGIN SELECT RAISE(ABORT, 'the record of what was done about people is only added to'); END;

-- Supervised access (unlock/): what the unlock service tells people. It writes these rows and nothing else here. One row per unlock for the
-- members of its namespace, and one with audience '@admin' for an emergency unlock. `details` and `mail` are encrypted under the namespace's key.
CREATE TABLE IF NOT EXISTS access_notices (
  id TEXT PRIMARY KEY, namespace_id TEXT, audience TEXT NOT NULL DEFAULT '', grant_id TEXT NOT NULL, kind TEXT NOT NULL, at TEXT NOT NULL,
  ends_at TEXT, ended_at TEXT, due_at TEXT, details TEXT, mail TEXT);
CREATE INDEX IF NOT EXISTS access_notices_namespace ON access_notices (namespace_id, at);

-- A hand-over to the unlock service (unlock/web.py): an administrator signed in here, for a minute. The hash only; the unlock service reads it and
-- keeps for itself that it was used. nonce: the hash of a value in a cookie of the browser that began the hand-over, so that a ticket works in that
-- browser alone. session: the hash of this session, whose end ends the unlock service's as well
CREATE TABLE IF NOT EXISTS unlock_tickets (hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires REAL NOT NULL, nonce TEXT NOT NULL DEFAULT '', session TEXT NOT NULL DEFAULT '');

-- Of a shared install (sessions.py). The hash of the id in the browser's cookie, never the id.
CREATE TABLE IF NOT EXISTS sessions (id_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, created_at REAL NOT NULL, last_used_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions (user_id);

CREATE TABLE IF NOT EXISTS namespaces (id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, created_by TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS members (
  user_id TEXT NOT NULL, namespace_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'member', added_at TEXT NOT NULL, PRIMARY KEY (user_id, namespace_id));

-- How far each person has read a thread: the `seq` of its messages. No row is somebody who has never opened it.
CREATE TABLE IF NOT EXISTS thread_reads (user_id TEXT NOT NULL, thread_id TEXT NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY (user_id, thread_id));
CREATE INDEX IF NOT EXISTS thread_reads_thread ON thread_reads (thread_id);

-- Work one thread asks of another (crews.py). status: open | accepted | declined | withdrawn, then done | failed | cancelled
CREATE TABLE IF NOT EXISTS requests (
  id TEXT PRIMARY KEY, namespace_id TEXT NOT NULL, from_thread_id TEXT NOT NULL, from_agent_id TEXT NOT NULL, from_mission_id TEXT,
  to_thread_id TEXT NOT NULL, title TEXT NOT NULL, brief TEXT NOT NULL, done_when TEXT NOT NULL, status TEXT NOT NULL, mission_id TEXT,
  answer TEXT, created_at TEXT NOT NULL, answered_at TEXT, finished_at TEXT);
CREATE INDEX IF NOT EXISTS requests_to ON requests (to_thread_id, status);
CREATE INDEX IF NOT EXISTS requests_from ON requests (from_thread_id, status);

-- Something several threads work towards, and its parts (goals.py)
CREATE TABLE IF NOT EXISTS goals (
  id TEXT PRIMARY KEY, namespace_id TEXT NOT NULL, thread_id TEXT NOT NULL, title TEXT NOT NULL, brief TEXT NOT NULL, done_when TEXT NOT NULL,
  status TEXT NOT NULL, show_plan INTEGER NOT NULL DEFAULT 0, ready_told INTEGER NOT NULL DEFAULT 0, nudges INTEGER NOT NULL DEFAULT 0,
  report TEXT, created_by TEXT, created_at TEXT NOT NULL, finished_at TEXT);
CREATE INDEX IF NOT EXISTS goals_thread ON goals (thread_id);
CREATE TABLE IF NOT EXISTS goal_parts (
  id TEXT PRIMARY KEY, goal_id TEXT NOT NULL, namespace_id TEXT NOT NULL, key TEXT NOT NULL, title TEXT NOT NULL, brief TEXT NOT NULL,
  done_when TEXT NOT NULL, depends_on TEXT NOT NULL DEFAULT '[]', thread_id TEXT, opened INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
  request_id TEXT, note TEXT, result TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT, UNIQUE (goal_id, key));
CREATE INDEX IF NOT EXISTS goal_parts_thread ON goal_parts (thread_id);

-- Hosted apps (hosting.py). The id is what Stoa knows an app by, and its address. gone_at: deleted here, and still to be removed there.
CREATE TABLE IF NOT EXISTS apps (
  id TEXT PRIMARY KEY, namespace_id TEXT NOT NULL, thread_id TEXT, name TEXT NOT NULL, description TEXT, everyone INTEGER NOT NULL DEFAULT 0,
  tell_visitor INTEGER NOT NULL DEFAULT 0, created_by TEXT, created_at TEXT NOT NULL, gone_at TEXT);
CREATE INDEX IF NOT EXISTS apps_namespace ON apps (namespace_id);
-- Who else may open one, besides the members of its namespace
CREATE TABLE IF NOT EXISTS app_people (
  app_id TEXT NOT NULL, user_id TEXT NOT NULL, added_by TEXT, added_at TEXT NOT NULL, PRIMARY KEY (app_id, user_id));
-- Who has been told that an app learns who visits it, and opened it all the same
CREATE TABLE IF NOT EXISTS app_told (app_id TEXT NOT NULL, user_id TEXT NOT NULL, told_at TEXT NOT NULL, PRIMARY KEY (app_id, user_id));
-- Somebody who is in an app now. Like a session: the hash of what the browser has, and nothing without the session it came from.
CREATE TABLE IF NOT EXISTS visits (id_hash TEXT PRIMARY KEY, session_hash TEXT NOT NULL, user_id TEXT NOT NULL, app_id TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS visits_session ON visits (session_hash, app_id);

CREATE TABLE IF NOT EXISTS user_settings (user_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (user_id, key));

-- A person's own API key (own_keys.py). `problem`: why it is not used at the moment. No view of viewer.py shows any of it.
CREATE TABLE IF NOT EXISTS own_keys (
  user_id TEXT PRIMARY KEY, version TEXT NOT NULL, secret TEXT, goes_to TEXT, saved_at TEXT NOT NULL, problem TEXT, problem_at TEXT);

-- What each user's agents have used on each (local) day. Kept apart from usage_log, whose rows go with their thread:
-- deleting a thread must not give back what it spent. Numbers only, nothing about what the work was.
CREATE TABLE IF NOT EXISTS usage_daily (
  user_id TEXT NOT NULL, day TEXT NOT NULL, model TEXT NOT NULL, requests INTEGER NOT NULL, input_tokens INTEGER NOT NULL,
  output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, cost_usd REAL NOT NULL,
  paid_by TEXT NOT NULL DEFAULT '',             -- the user whose own API key paid; '' for the organization's credential
  PRIMARY KEY (user_id, day, model, paid_by));

CREATE TABLE IF NOT EXISTS threads (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  archived INTEGER NOT NULL DEFAULT 0, lead_agent_id TEXT, settings TEXT NOT NULL DEFAULT '{}',
  msg_seq INTEGER NOT NULL DEFAULT 0, task_seq INTEGER NOT NULL DEFAULT 0,
  agent_seq TEXT NOT NULL DEFAULT '{}');

CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, seq INTEGER NOT NULL, role TEXT NOT NULL, agent_id TEXT,
  content TEXT NOT NULL, meta TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, reply_to TEXT);
CREATE INDEX IF NOT EXISTS messages_thread ON messages (thread_id, seq);

CREATE TABLE IF NOT EXISTS agents (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, mission_id TEXT, task_id TEXT, role TEXT NOT NULL,
  name TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'idle',
  activity TEXT NOT NULL DEFAULT '', turns INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
  last_active_at TEXT NOT NULL, usage TEXT NOT NULL DEFAULT '{}', error TEXT, state TEXT NOT NULL DEFAULT '{}',
  parent_id TEXT, generation INTEGER NOT NULL DEFAULT 1, heir_id TEXT, retired_at TEXT, testament TEXT);
CREATE INDEX IF NOT EXISTS agents_thread ON agents (thread_id);

CREATE TABLE IF NOT EXISTS transcript (
  agent_id TEXT NOT NULL, seq INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
  meta TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, PRIMARY KEY (agent_id, seq));

CREATE TABLE IF NOT EXISTS inbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL, thread_id TEXT NOT NULL, kind TEXT NOT NULL,
  sender TEXT NOT NULL DEFAULT 'system', body TEXT NOT NULL DEFAULT '', data TEXT NOT NULL DEFAULT '{}',
  wake INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, available_at TEXT NOT NULL, delivered_at TEXT);
CREATE INDEX IF NOT EXISTS inbox_pending ON inbox (delivered_at, available_at, agent_id);

CREATE TABLE IF NOT EXISTS missions (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, title TEXT NOT NULL, brief TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued', director_agent_id TEXT, created_by TEXT, created_at TEXT NOT NULL,
  started_at TEXT, finished_at TEXT, report TEXT, data TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS missions_thread ON missions (thread_id);

CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, mission_id TEXT, key TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'work',
  title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'blocked', assignee_agent_id TEXT, depends_on TEXT NOT NULL DEFAULT '[]',
  review_of TEXT, reviewers TEXT NOT NULL DEFAULT '[]', attempt INTEGER NOT NULL DEFAULT 1, result TEXT,
  created_by TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS tasks_thread ON tasks (thread_id, mission_id);

CREATE TABLE IF NOT EXISTS bus (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, mission_id TEXT, from_agent_id TEXT, from_name TEXT NOT NULL,
  to_addr TEXT NOT NULL, to_name TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL, reply_to TEXT);
CREATE INDEX IF NOT EXISTS bus_thread ON bus (thread_id, created_at);

CREATE TABLE IF NOT EXISTS sandboxes (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, name TEXT NOT NULL, image TEXT NOT NULL, runtime TEXT NOT NULL,
  network TEXT NOT NULL, status TEXT NOT NULL, container TEXT NOT NULL, created_by TEXT, created_at TEXT NOT NULL,
  last_used_at TEXT NOT NULL, previews TEXT NOT NULL DEFAULT '[]');
CREATE INDEX IF NOT EXISTS sandboxes_thread ON sandboxes (thread_id);

CREATE TABLE IF NOT EXISTS egress_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, thread_id TEXT, sandbox_id TEXT, host TEXT NOT NULL,
  port INTEGER NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS egress_log_thread ON egress_log (thread_id, id);

CREATE TABLE IF NOT EXISTS memory (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, scope TEXT NOT NULL, thread_id TEXT, title TEXT NOT NULL,
  content TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '[]', pinned INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'user', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  role TEXT, mission_id TEXT, agent_id TEXT, generation INTEGER, status TEXT NOT NULL DEFAULT 'active',
  retired_reason TEXT, locked INTEGER NOT NULL DEFAULT 0, stats TEXT NOT NULL DEFAULT '{}', source_ref TEXT);
CREATE TABLE IF NOT EXISTS memory_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, memory_id TEXT NOT NULL, ts TEXT NOT NULL, op TEXT NOT NULL, agent_id TEXT,
  agent_name TEXT, generation INTEGER, note TEXT, before TEXT);
CREATE INDEX IF NOT EXISTS memory_events_memory ON memory_events (memory_id, id);
CREATE INDEX IF NOT EXISTS memory_events_agent ON memory_events (agent_id, id);
CREATE TABLE IF NOT EXISTS memory_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, op TEXT NOT NULL, memory_id TEXT NOT NULL,
  kind TEXT NOT NULL, scope TEXT NOT NULL, thread_id TEXT, title TEXT NOT NULL, actor TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS schedules (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, agent_id TEXT NOT NULL, note TEXT NOT NULL, next_run_at TEXT NOT NULL,
  every_seconds INTEGER, enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS decisions (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, mission_id TEXT, kind TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL,
  status TEXT NOT NULL, supersedes TEXT, superseded_by TEXT, agent_id TEXT, author TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS decisions_thread ON decisions (thread_id, status);

CREATE TABLE IF NOT EXISTS workspace_versions (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, task_id TEXT, label TEXT NOT NULL, manifest TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS workspace_versions_thread ON workspace_versions (thread_id);

CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, agent_id TEXT NOT NULL, sandbox_id TEXT NOT NULL, command TEXT NOT NULL,
  pid TEXT NOT NULL, log_path TEXT NOT NULL, status TEXT NOT NULL, exit_code INTEGER, started_at TEXT NOT NULL,
  finished_at TEXT, keep_until TEXT NOT NULL, expect_until TEXT, overdue_told INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS jobs_running ON jobs (status, sandbox_id);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, thread_id TEXT, agent_id TEXT, type TEXT NOT NULL,
  data TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS usage_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, thread_id TEXT NOT NULL, agent_id TEXT NOT NULL,
  model TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
  cache_write_tokens INTEGER, cost_usd REAL);
CREATE INDEX IF NOT EXISTS usage_thread ON usage_log (thread_id, ts);
"""


# What the engine asks for all the time, and without these would read a whole table for (docs/SCALE.md): an agent's latest summary, before every
# model call; the tasks of a mission and of an agent; the missions that are running; what a mission has asked other crews for. Only indexes,
# which an older Wardroom reads and writes past as well, so they are made on every open, and not in `_migrate`, whose new version would
# shut an older one out.
LOOKUPS = {"transcript_summaries": "transcript (agent_id, seq) WHERE role='compaction'",
           "tasks_mission": "tasks (mission_id)", "tasks_assignee": "tasks (assignee_agent_id) WHERE assignee_agent_id IS NOT NULL",
           "missions_status": "missions (status)", "requests_mission": "requests (from_mission_id) WHERE from_mission_id IS NOT NULL"}


class NotFound(Exception):
    """A row that was asked for by id does not exist (HTTP 404)."""


class Conflict(Exception):
    """The request is understood but cannot be carried out in the current state (HTTP 409)."""


def now(offset_seconds: float = 0) -> str:
    t = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def day_start() -> str:
    """Local midnight, as a UTC timestamp comparable with the ones in the database."""
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def today() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def dumps(value: Any) -> str:
    # sort_keys keeps serialisations byte-stable, which keeps prompt-cache prefixes stable.
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# Tables whose rows say which namespace they belong to (namespaces.py). Everything else belongs to a thread, or to one of
# these. A thread also has an owner, whose limits it counts against, and `events.owner_id` is who an event is for: a user,
# a namespace, EVERYONE or ADMINS. The columns allow NULL, which is nobody: a row written without them is seen by no user,
# rather than by the wrong one.
OWNED = {"threads": ("owner_id", "namespace_id"), "memory": ("namespace_id",), "memory_log": ("namespace_id",), "events": ("owner_id",)}


# The limits that are about the machine or the organization rather than about one user's work.
APP_LIMITS = ("max_apps_per_namespace", "max_apps_per_user", "max_apps", "max_apps_running", "app_memory_mb", "app_disk_mb", "app_idle_minutes")         # hosted apps of a shared install
SHARED_LIMITS = ("max_concurrent_agents", "max_concurrent_missions", "max_agents_per_user", "daily_budget_per_user_usd", "workspace_history_mb", *APP_LIMITS)


def drop_thread(conn: sqlite3.Connection, thread_id: str) -> None:
    """Every row of a thread, inside the caller's transaction. Lessons and memory of its namespace stay: they are not the thread's."""
    conn.execute("DELETE FROM main.transcript WHERE agent_id IN (SELECT id FROM main.agents WHERE thread_id=?)", (thread_id,))
    for table in ("inbox", "agents", "messages", "missions", "tasks", "bus", "sandboxes", "schedules", "jobs", "decisions", "workspace_versions", "usage_log", "events", "thread_reads"):
        conn.execute(f"DELETE FROM main.{table} WHERE thread_id=?", (thread_id,))
    doomed = "scope IN ('thread','mission') AND thread_id=?"
    conn.execute(f"DELETE FROM main.memory_events WHERE memory_id IN (SELECT id FROM main.memory WHERE {doomed})", (thread_id,))
    conn.execute(f"DELETE FROM main.memory WHERE {doomed}", (thread_id,))
    conn.execute("UPDATE main.requests SET status='cancelled', finished_at=? WHERE ? IN (from_thread_id, to_thread_id) AND status IN ('open','accepted')", (now(), thread_id))
    conn.execute("DELETE FROM main.goal_parts WHERE goal_id IN (SELECT id FROM main.goals WHERE thread_id=?)", (thread_id,))
    conn.execute("DELETE FROM main.goals WHERE thread_id=?", (thread_id,))
    conn.execute("UPDATE main.apps SET thread_id=NULL WHERE thread_id=?", (thread_id,))         # what was deployed stays, with the namespace
    watch_tables.drop_thread(conn, thread_id)
    conn.execute("DELETE FROM main.threads WHERE id=?", (thread_id,))


def user_setting(db: Any, user_id: str | None, key: str, default: Any = None) -> Any:
    raw = db.val("SELECT value FROM user_settings WHERE user_id=? AND key=?", user_id, key)
    return json.loads(raw) if raw is not None else default


# Rows that are asked for by their id many times for each model call, and change only through this class: an agent's was read 24 times, the
# settings 20 (docs/SCALE.md). They are remembered until they change. Whoever writes to these tables past this class calls `DB.forget`.
KEPT = ("agents", "settings", "user_settings")
NOT_SET = object()              # that there is no such setting is remembered as well
KEPT_ROWS = 5_000               # of a table; then all of it is let go of
WRITTEN = re.compile(r"\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:main\.)?(\w+)")
WRITES = re.compile(r"\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE|DELETE\s+FROM)\s+")


class DB:
    def __init__(self, path: Path, url: str = "", password_file: str = ""):
        """`url`: of a database on a PostgreSQL server, instead of the file (config.py)."""
        self.path = path
        self.seal: Seal | None = None
        self.server: postgres.Server | None = None
        self._depth = 0
        self._kept: dict[str, dict[Any, Any]] = {t: {} for t in KEPT}
        self._changes = 0                        # so that what was read before a change is not remembered after it
        self._keeping = threading.Lock()         # history of workspaces is read in other threads
        path.parent.mkdir(parents=True, exist_ok=True)
        if url:
            self._open_server(url, password_file)
            return
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        try:
            upgrade.check_version(self.conn, path)       # before anything here can change a file it does not understand
            for pragma in ("busy_timeout=5000", "journal_mode=WAL", "synchronous=NORMAL", "temp_store=MEMORY"):
                self.conn.execute(f"PRAGMA {pragma}")
            upgrade.bring_up_to_date(self.conn, path, self._migrate)
            for name, spec in LOOKUPS.items():
                self.conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {spec}")
        except BaseException:
            self.conn.close()
            raise
        upgrade.forget_old_copies(path)

    def _open_server(self, url: str, password_file: str) -> None:
        self.server = postgres.Server(url, password_file)
        self.conn = self.server.engine()
        try:
            self.server.bring_up_to_date(self.conn, self._migrate, upgrade.VERSION)
            for name, spec in LOOKUPS.items():
                self.conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {spec}")
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self.conn.close()
        if self.server is not None:
            self.server.close()

    def tables(self) -> list[str]:
        if self.server is not None:
            return self.server.tables(self.conn)
        return [r[0] for r in self.conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'").fetchall() if not r[0].startswith(("sqlite_", "wr_"))]

    def _columns(self, table: str) -> set[str]:
        if self.server is not None:
            return postgres.columns(self.conn, table)
        return {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def use(self, seal: "Seal") -> None:
        """From here on content is encrypted in the database, and nobody above this class sees that (sealing.py)."""
        self.seal = seal
        self.conn.create_function("wr_open", -1, seal.read)
        self.shadow()

    def shadow(self) -> None:
        """Views over the tables with encrypted columns, without what the engine cannot read."""
        from .sealing import COLUMNS
        self.conn.execute("SAVEPOINT shadow")
        for table in COLUMNS:
            have = [r["name"] for r in self.conn.execute(f"PRAGMA main.table_info({table})").fetchall()]
            self.conn.execute(f"DROP VIEW IF EXISTS temp.{table}")
            rule = self.seal.left_out(table)
            self.conn.execute(f"CREATE TEMP VIEW {table} AS SELECT {self.seal.columns(table, have, rule)} FROM main.{table} WHERE {rule}")
        self.conn.execute("RELEASE shadow")
        self.seal.broken_changed = False

    def _migrate(self, found: int) -> None:
        """From nothing, or from any earlier version, to the present one, inside the caller's transaction. A change
        here needs a new `upgrade.VERSION`: this does not run on a database that already has it."""
        statement = ""
        for line in (SCHEMA + watch_tables.SCHEMA).splitlines(keepends=True):       # not executescript, which would commit the transaction
            statement += line
            if sqlite3.complete_statement(statement):
                self.conn.execute(statement)
                statement = ""
        self._add_columns()
        if self.server is not None and found == 0:         # there is nothing from before: no older Wardroom used a server
            self._give_everything_to_the_local_user()
            self._give_everyone_a_namespace()
            return
        if found < 1:
            self._fill_state_columns()
        if found < 2:
            self._give_everything_to_the_local_user()
        if found < 3:
            self._make_settings_personal()
        if found < 4:
            self._give_everyone_a_namespace()
        if found == 5:
            self._add_up_goals()
        if found < 9:
            self._make_unread_personal()
        if found < 10:
            self._say_who_paid()
        if found < upgrade.DEPARTURES:         # nobody was told of a date until now, so the days begin today
            self.conn.execute("UPDATE users SET disabled_at=?, data_until=? WHERE status='disabled' AND id != ?", (now(), now(90 * 86_400), LOCAL))

    def _fill_state_columns(self) -> None:
        """State that so far was only in the JSON of rows already there (state_columns.py)."""
        for table, (source, _) in state_columns.SOURCES.items():
            for rowid, raw in self.conn.execute(f"SELECT rowid, {source} FROM {table}").fetchall():
                found = {k: v for k, v in state_columns.derive(table, {source: raw}).items() if v}
                if found:
                    self.conn.execute(f"UPDATE {table} SET {', '.join(f'{k}=?' for k in found)} WHERE rowid=?", (*found.values(), rowid))
        self.conn.execute("UPDATE transcript SET opens_turn=1 WHERE role='user' AND content LIKE '[{\"text\":%'")

    def _give_everything_to_the_local_user(self) -> None:
        """Until now there was one user and no record of it."""
        self.conn.execute("INSERT OR IGNORE INTO users (id, name, role, created_at) VALUES (?, 'You', 'admin', ?)", (LOCAL, now()))
        for table, columns in OWNED.items():
            for column in columns:
                self.conn.execute(f"UPDATE {table} SET {column}=? WHERE {column} IS NULL", (LOCAL,))

    def _give_everyone_a_namespace(self) -> None:
        """A private namespace has the id of its user, so what belonged to a user belongs to it already."""
        for u in self.all("SELECT id FROM users"):
            self.private_namespace(u["id"])
        self.run("UPDATE threads SET namespace_id=owner_id WHERE namespace_id IS NULL")

    def _add_up_goals(self) -> None:
        """What the goals there already are have cost, from the missions their parts became."""
        self.run("UPDATE missions SET goal_id=(SELECT p.goal_id FROM requests r JOIN goal_parts p ON p.id=r.part_id WHERE r.mission_id=missions.id)")
        for _ in range(3):                 # workstreams, which are nested no deeper
            self.run("UPDATE missions SET goal_id=(SELECT m.goal_id FROM missions m WHERE m.id=missions.parent_mission_id) WHERE goal_id IS NULL")
        for g in self.all("SELECT id FROM goals"):
            rows = self.all("SELECT a.usage FROM agents a JOIN missions m ON m.id=a.mission_id WHERE m.goal_id=?", g["id"])
            self.update("goals", g["id"], spent_usd=round(sum(json.loads(r["usage"] or "{}").get("cost_usd", 0) for r in rows), 6))

    def _make_unread_personal(self) -> None:
        """How much of a thread is unread was the thread's. Everybody in its namespace starts with what that was."""
        if "unread" not in self._columns("threads"):
            return
        for t in self.all("SELECT id, namespace_id, unread FROM threads"):
            read_to = self.val("SELECT seq FROM messages WHERE thread_id=? AND role='agent' ORDER BY seq DESC LIMIT 1 OFFSET ?", t["id"], t["unread"])
            if read_to:
                self.run("INSERT INTO thread_reads (user_id, thread_id, seq) SELECT user_id, ?, ? FROM members WHERE namespace_id=?", t["id"], read_to, t["namespace_id"])
        self.run("ALTER TABLE threads DROP COLUMN unread")

    def _say_who_paid(self) -> None:
        """Until now it was always the organization's credential. A primary key is changed by making the table again."""
        if "paid_by" in self._columns("usage_daily"):
            return
        self.run("ALTER TABLE usage_daily RENAME TO usage_daily_before")
        self.run(re.search(r"CREATE TABLE IF NOT EXISTS usage_daily .*?\)\);", SCHEMA, re.DOTALL)[0])
        columns = "user_id, day, model, requests, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd"
        self.run(f"INSERT INTO usage_daily ({columns}) SELECT {columns} FROM usage_daily_before")
        self.run("DROP TABLE usage_daily_before")

    def private_namespace(self, user_id: str) -> None:
        if not self.val("SELECT 1 FROM namespaces WHERE id=?", user_id):
            self.insert("namespaces", {"id": user_id, "name": "Private", "kind": "private", "created_by": user_id, "created_at": now()})
        self.run("INSERT OR IGNORE INTO members (user_id, namespace_id, role, added_at) VALUES (?, ?, 'manager', ?)", user_id, user_id, now())

    def _make_settings_personal(self) -> None:
        """The profile, the default models and most limits were the install's; they are the local user's."""
        for key in ("profile", "defaults", "limits"):
            value = self.get_setting(key)
            if not isinstance(value, dict):
                continue
            mine = {k: v for k, v in value.items() if key != "limits" or k not in SHARED_LIMITS}
            shared = {k: v for k, v in value.items() if k not in mine}
            if mine:
                self.set_user_setting(LOCAL, key, mine)
            self.run("DELETE FROM settings WHERE key=?", key)
            if shared:
                self.set_setting(key, shared)
        self.run("INSERT INTO usage_daily (user_id, day, model, requests, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd) "
                 "SELECT ?, date(ts, 'localtime') AS day, model, COUNT(*), COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), "
                 "COALESCE(SUM(cache_read_tokens),0), COALESCE(SUM(cache_write_tokens),0), COALESCE(SUM(cost_usd),0) "
                 "FROM usage_log WHERE date(ts, 'localtime') IS NOT NULL GROUP BY day, model", LOCAL)

    def _add_columns(self) -> None:
        """Additions to tables that already exist in older databases."""
        columns = self._columns
        if "data" not in columns("missions"):      # budget and hold state
            self.conn.execute("ALTER TABLE missions ADD COLUMN data TEXT NOT NULL DEFAULT '{}'")
        # The memory hierarchy and family lineage (see lineage.py). Rows written before these columns existed
        # read as: active, unlocked, no track record; agents as generation 1 with no parent.
        added = {
            "memory": [("role", "TEXT"), ("mission_id", "TEXT"), ("agent_id", "TEXT"), ("generation", "INTEGER"),
                       ("status", "TEXT NOT NULL DEFAULT 'active'"), ("retired_reason", "TEXT"),
                       ("locked", "INTEGER NOT NULL DEFAULT 0"), ("stats", "TEXT NOT NULL DEFAULT '{}'"),
                       ("source_ref", "TEXT")],
            "agents": [("parent_id", "TEXT"), ("generation", "INTEGER NOT NULL DEFAULT 1"), ("heir_id", "TEXT"),
                       ("retired_at", "TEXT"), ("testament", "TEXT")],
            # The feed (feed.py): which post a message answers. On the bus it is worked out when the message is
            # written; on a conversation message it is set only when the user replies to a post from the feed.
            "bus": [("reply_to", "TEXT")],
            "messages": [("reply_to", "TEXT")],
            # Which isolation tier a sandbox was created in, how its network is wired (direct | proxy | none), its fixed
            # address on the proxy network, and whether it is read-only: nothing run in it can change the workspace.
            "sandboxes": [("mode", "TEXT NOT NULL DEFAULT ''"), ("egress", "TEXT NOT NULL DEFAULT ''"),
                          ("ip", "TEXT NOT NULL DEFAULT ''"), ("ro", "INTEGER NOT NULL DEFAULT 0")],
        }
        for table in ("memory", "memory_log"):          # version 2 and 3 called it by the user
            if "owner_id" in columns(table):
                self.conn.execute(f"ALTER TABLE {table} RENAME COLUMN owner_id TO namespace_id")
        # Since when somebody is disabled, until when their private data is kept, and when it was destroyed (departures.py)
        added["users"] = [("disabled_at", "TEXT"), ("data_until", "TEXT"), ("data_destroyed_at", "TEXT"),
                          ("data_due_at", "TEXT"), ("data_moved_at", "TEXT")]          # when the date was first seen to be past, and when it was last put off
        for table, names in OWNED.items():
            added[table] = added.get(table, []) + [(name, "TEXT") for name in names]
        added["missions"] = added.get("missions", []) + [("goal_id", "TEXT")]       # the goal it is a part of (goals.py), workstreams included
        for table in ("inbox", "events", "memory_events", "memory_log"):          # what an encrypted value there is bound to (sealing.py)
            added[table] = added.get(table, []) + [("uid", "TEXT")]
        added["goals"] = [("budget_usd", "REAL NOT NULL DEFAULT 0"), ("spent_usd", "REAL NOT NULL DEFAULT 0"),
                          ("paused", "INTEGER NOT NULL DEFAULT 0"), ("warned", "INTEGER NOT NULL DEFAULT 0")]
        added["usage_log"] = [("paid_by", "TEXT NOT NULL DEFAULT ''")]          # as in usage_daily
        added["requests"] = [("part_id", "TEXT")]           # the part of a goal it is for
        added["bus"] = added.get("bus", []) + [("other_thread_id", "TEXT")]        # a message to an agent of another thread
        for table, cols in state_columns.DECLARED.items():
            added[table] = added.get(table, []) + cols
        for table, cols in added.items():
            have = columns(table)
            for name, decl in cols:
                if name not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        self.conn.execute("CREATE INDEX IF NOT EXISTS usage_ts ON usage_log (ts)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS agents_mission ON agents (mission_id)")
        # Indexes on the added columns are created here, after the columns are certain to exist.
        self.conn.execute("CREATE INDEX IF NOT EXISTS usage_agent ON usage_log (agent_id, id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS agents_role ON agents (role, created_at)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS agents_parent ON agents (parent_id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS memory_bucket ON memory (scope, role, thread_id, mission_id)")
        # The feed reads each of its sources newest first, across threads or within one, and looks replies up by
        # the post they answer.
        for name, spec in (("bus_created", "bus (created_at)"), ("bus_reply", "bus (reply_to) WHERE reply_to IS NOT NULL"),
                           ("messages_created", "messages (created_at)"),
                           ("messages_thread_created", "messages (thread_id, created_at)"),
                           ("messages_reply", "messages (reply_to) WHERE reply_to IS NOT NULL"),
                           ("inbox_thread_kind", "inbox (thread_id, kind, created_at)"),
                           ("tasks_updated", "tasks (updated_at)"), ("tasks_review_of", "tasks (review_of) WHERE review_of IS NOT NULL"),
                           ("missions_created", "missions (created_at)"),
                           ("missions_finished", "missions (finished_at) WHERE finished_at IS NOT NULL"),
                           ("threads_owner", "threads (owner_id)"), ("threads_namespace", "threads (namespace_id)"),
                           ("memory_owner", "memory (namespace_id)"), ("members_of", "members (namespace_id)"),
                           ("bus_other", "bus (other_thread_id, created_at) WHERE other_thread_id IS NOT NULL"),
                           ("messages_question", "messages (thread_id, seq) WHERE question_status='open'"),
                           ("messages_mission", "messages (mission_id) WHERE mission_id IS NOT NULL"),
                           ("missions_parent", "missions (parent_mission_id) WHERE parent_mission_id IS NOT NULL"),
                           ("agents_retired", "agents (retired_at) WHERE retired_at IS NOT NULL")):
            self.conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {spec}")

    def _execute(self, sql: str, params: tuple, fetch: str = "") -> Any:
        """Reading goes to the views, if there are any, and writing past them."""
        found = WRITES.match(sql) if self.seal is not None else None
        try:
            cursor = self.conn.execute(f"{found[0]}main.{sql[found.end():]}" if found else sql, params)
            return getattr(cursor, fetch)() if fetch else cursor
        except sqlite3.OperationalError as e:
            raise (self.seal.explain(e) if self.seal is not None else e) from None

    def _dict(self, row: sqlite3.Row) -> dict:
        out = dict(row)
        if self.seal is not None or self.server is not None:
            out.pop("rowid", None)          # there only because of the view, or because a server has none of its own
        return out

    def all(self, sql: str, *params: Any) -> list[dict]:
        return [self._dict(r) for r in self._execute(sql, params, "fetchall")]

    def one(self, sql: str, *params: Any) -> dict | None:
        row = self._execute(sql, params, "fetchone")
        return self._dict(row) if row else None

    def val(self, sql: str, *params: Any) -> Any:
        row = self._execute(sql, params, "fetchone")
        return row[0] if row else None

    def run(self, sql: str, *params: Any) -> sqlite3.Cursor:
        """Not for writing content: that goes through `insert` and `update`, which know what has to be encrypted."""
        done = self._execute(sql, params)
        if (found := WRITTEN.match(sql)) and found[1] in KEPT:
            self.forget(found[1])
        return done

    # -- rows that are remembered ----------------------------------------------------------------
    def _keep(self, table: str, key: Any, read: Callable[[], Any]) -> Any:
        """What `read` gives, or gave when nothing had changed since. Never of a table with encrypted columns on an encrypted install:
        what is readable must not outlive the key it was opened with."""
        if self.seal is not None and table != "settings":
            return read()
        rows = self._kept[table]
        if (row := rows.get(key)) is not None:
            return row
        before, row = self._changes, read()
        with self._keeping:
            if row is not None and before == self._changes:
                if len(rows) >= KEPT_ROWS:
                    rows.clear()
                rows[key] = row
        return row

    def forget(self, *tables: str) -> None:
        """Something in these tables, or in any, was changed past `insert` and `update`."""
        with self._keeping:
            self._changes += 1
            for table in tables or KEPT:
                self._kept[table].clear()

    def agent(self, agent_id: str) -> dict | None:
        row = self._keep("agents", agent_id, lambda: self.one("SELECT * FROM agents WHERE id=?", agent_id))
        return dict(row) if row else None

    @contextmanager
    def tx(self) -> Iterator[None]:
        """Re-entrant transaction. Only the outermost level begins/commits."""
        if self._depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
        self._depth += 1
        try:
            yield
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                try:
                    self.conn.execute("ROLLBACK")
                finally:
                    self.forget()
            raise
        else:
            self._depth -= 1
            if self._depth == 0:
                try:
                    self.conn.execute("COMMIT")
                except BaseException:            # it may not have been written
                    self.forget()
                    raise

    def insert(self, table: str, row: dict) -> int:
        """Returns the number of the row."""
        try:
            return self._insert(table, row)
        finally:
            if table in KEPT:
                self.forget(table)

    def _insert(self, table: str, row: dict) -> int:
        row = {**row, **state_columns.derive(table, row)}
        if self.seal is not None:
            row = self.seal.close(table, row)
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        sql = f"INSERT INTO main.{table} ({cols}) VALUES ({marks})"
        if self.server is not None:
            return self.conn.execute(f"{sql} RETURNING rowid", tuple(row.values())).fetchone()[0]
        return self.conn.execute(sql, tuple(row.values())).lastrowid or 0

    def update(self, table: str, row_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields.update(state_columns.derive(table, fields))
        plain = fields
        if self.seal is not None:
            fields = self.seal.close_fields(table, row_id, fields)
        sets = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE main.{table} SET {sets} WHERE id=?", (*fields.values(), row_id))
        if table in KEPT:
            with self._keeping:
                self._changes += 1
                if row := self._kept[table].get(row_id):
                    self._kept[table][row_id] = {**row, **{k: int(v) if isinstance(v, bool) else v for k, v in plain.items()}}

    # -- global key/value settings ---------------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        raw = self._keep("settings", key, lambda: self.val("SELECT value FROM settings WHERE key=?", key) or NOT_SET)
        return json.loads(raw) if raw is not NOT_SET else default

    def set_setting(self, key: str, value: Any) -> None:
        self.run("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 key, dumps(value))

    # -- one user's settings and spending --------------------------------------------------------
    def get_user_setting(self, user_id: str | None, key: str, default: Any = None) -> Any:
        raw = self._keep("user_settings", (user_id, key), lambda: self.val("SELECT value FROM user_settings WHERE user_id=? AND key=?", user_id, key) or NOT_SET)
        return json.loads(raw) if raw is not NOT_SET else default

    def set_user_setting(self, user_id: str, key: str, value: Any) -> None:
        row = {"user_id": user_id, "key": key, "value": dumps(value)}
        if self.seal is not None:
            row = self.seal.close("user_settings", row)
        self.run("INSERT INTO user_settings (user_id, key, value) VALUES (?, ?, ?) ON CONFLICT(user_id, key) DO UPDATE SET value=excluded.value",
                 user_id, key, row["value"])

    def add_usage(self, user_id: str, model: str, used: dict, paid_by: str = "") -> None:
        """One model request, added to the user's day. `paid_by`: whose own API key it was made with, if any."""
        columns = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "cost_usd")
        self.run(f"INSERT INTO usage_daily (user_id, day, model, paid_by, requests, {', '.join(columns)}) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?) "
                 "ON CONFLICT(user_id, day, model, paid_by) DO UPDATE SET requests = usage_daily.requests + 1, "
                 + ", ".join(f"{c} = usage_daily.{c} + excluded.{c}" for c in columns), user_id, today(), model, paid_by, *(used[c] for c in columns))
