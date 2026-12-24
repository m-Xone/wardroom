"""Databases of earlier versions: copied, upgraded in one step or not at all, and refused when they are newer. And the
state columns: they follow the JSON they are taken from, and nothing searches that JSON any more."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import db as dbmod, state_columns, upgrade  # noqa: E402
from wardroom.db import DB, now  # noqa: E402

from helpers_lineage import crew  # noqa: E402
from test_launcher import context, ctl  # noqa: E402
from test_long_mission import agent, call, make_app, plan, task  # noqa: E402

CORE = Path(__file__).resolve().parents[1] / "wardroom"


def make_old(path: Path) -> None:
    """Take a present-day database back to version 0: the state only in the JSON, as every earlier version left it."""
    conn = sqlite3.connect(path, isolation_level=None)
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name IN "
                                "('messages_question','messages_mission','missions_parent','threads_owner','threads_namespace','memory_owner','bus_other')").fetchall():
        conn.execute(f"DROP INDEX {name}")
    for table, columns in state_columns.DECLARED.items():
        for column, _ in columns:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    for table, columns in dbmod.OWNED.items():
        for column in columns:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    conn.execute("ALTER TABLE bus DROP COLUMN other_thread_id")
    conn.execute("ALTER TABLE missions DROP COLUMN goal_id")
    conn.execute("ALTER TABLE usage_log DROP COLUMN paid_by")
    for table in ("users", "user_settings", "usage_daily", "namespaces", "members", "requests", "goals", "goal_parts", "sessions", "thread_reads", "own_keys", "legal_holds", "people_log", "watch_signals", "watch_findings", "watch_log"):
        conn.execute(f"DROP TABLE {table}")
    conn.execute("ALTER TABLE threads ADD COLUMN unread INTEGER NOT NULL DEFAULT 0")
    conn.execute("UPDATE threads SET unread=(SELECT COUNT(*) FROM messages WHERE thread_id=threads.id AND role='agent')")
    conn.execute("PRAGMA user_version=0")
    conn.close()


def dump(path: Path) -> dict:
    conn = sqlite3.connect(path)
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    out = {}
    for t in tables:
        cols = sorted(r[1] for r in conn.execute(f"PRAGMA table_info({t})"))
        out[t] = [dict(zip(cols, r)) for r in conn.execute(f"SELECT {', '.join(cols)} FROM {t} ORDER BY rowid")]
    conn.close()
    return out


def busy(tmp_path):
    """An app with one of everything the state columns are about. Returns (app, crew)."""
    app = make_app(tmp_path)
    c = crew(app)
    call(app, c["lead"], "ask_user", question="Blue?", options=[{"label": "Yes"}, {"label": "No"}])
    q = call(app, c["lead"], "ask_user", question="Green?")[0]["question_id"]
    app.answer_question(q, text="Yes")
    app.orch.open_workstream(agent(app, c["director"]), "ws", "W", "b", "d", None, None, None)
    plan(app, c, {"key": "A"})
    plan(app, c, {"key": "B", "assign_to": agent(app, task(app, "A")["assignee_agent_id"])["name"]})
    app.store.push(c["worker"], "notice", "again", data={"retry": True}, delay=60)
    app.store.patch_agent_state(c["worker"], bequeathed_at=now(), legacy_deferred=c["task"])
    app.orch._hold(app.store.mission_row(c["mid"]), "budget", "spent")
    app.store.append_transcript(c["worker"], "user", [{"type": "text", "text": "go"}])
    app.store.append_transcript(c["worker"], "user", [{"type": "tool_result", "tool_use_id": "t", "content": "x"}])
    return app, c


# ------------------------------------------------------------------ the upgrade
@pytest.mark.sqlite_only
def test_an_old_database_is_copied_upgraded_and_reads_the_same(tmp_path, monkeypatch):
    monkeypatch.setenv("WARDROOM_ENCRYPTION", "off")                  # it compares what is in the file; test_sealing.py has the other case
    app, _ = busy(tmp_path)
    path = app.cfg.db_path
    app.db.conn.close()
    before = dump(path)
    make_old(path)
    old = dump(path)
    DB(path).conn.close()
    after = dump(path)
    for table, column in (("users", "created_at"), ("namespaces", "created_at"), ("members", "added_at")):
        assert [r.pop(column) < now() for r in before[table] + after[table]] == [True, True]
    assert after == before                                            # every column came back from the JSON alone
    copies = list((path.parent / "backups").glob("*.db"))
    assert len(copies) == 1 and copies[0].name.startswith("wardroom-v0-") and dump(copies[0]) == old
    if os.name == "posix":
        assert copies[0].stat().st_mode & 0o777 == 0o600
    DB(path).conn.close()                                             # opened again: nothing to do, no further copy
    assert len(list((path.parent / "backups").iterdir())) == 1


@pytest.mark.sqlite_only
@pytest.mark.parametrize("encrypted", [False, True])
def test_a_database_from_before_hosted_apps_gets_room_for_them(tmp_path, encrypted):
    from wardroom import config, sealing
    from wardroom.app import App
    cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off", encryption=sealing.Encryption("file") if encrypted else None)

    def close(app):
        app.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        app.db.conn.close()
        if app.db.seal:
            app.db.seal.ring.release()
    app = App(cfg)
    app.store.create_thread("kept")
    close(app)
    conn = sqlite3.connect(cfg.db_path, isolation_level=None)                  # as version 8 left it
    for table in ("apps", "app_people", "app_told", "visits"):
        conn.execute(f"DROP TABLE {table}")
    if encrypted:
        state = json.loads(conn.execute("SELECT value FROM settings WHERE key='encryption'").fetchone()[0])
        del state["columns"]["apps"]
        conn.execute("UPDATE settings SET value=? WHERE key='encryption'", (json.dumps(state),))
    conn.execute("PRAGMA user_version=8")
    conn.close()
    app = App(cfg)
    assert upgrade.version_of(app.db.conn) == upgrade.VERSION >= 13 and len(list((tmp_path / "home" / "backups").glob("wardroom-v8-*.db"))) == 1
    app.hosting._adopt([{"name": "trip-planner", "created_at": "2026-01-01T00:00:00.000Z", "manifest": {"thread_id": "th_none"}}])
    row = app.db.one("SELECT * FROM apps")
    assert (row["id"], row["name"], row["namespace_id"], row["thread_id"]) == ("trip-planner", "trip-planner", "local", None) and app.db.val("SELECT title FROM threads") == "kept"
    assert app.db.conn.execute("SELECT name FROM main.apps").fetchone()[0].startswith("wr-enc:") == encrypted
    close(app)


@pytest.mark.sqlite_only
def test_a_new_database_is_at_the_present_version_and_needs_no_copy(tmp_path):
    db = DB(tmp_path / "wardroom.db")
    assert upgrade.version_of(db.conn) == upgrade.VERSION and not (tmp_path / "backups").exists()
    db.conn.close()


@pytest.mark.sqlite_only
def test_a_database_of_version_12_gets_the_notices_of_supervised_access_directly(tmp_path):
    """Versions 13 and 14 are other branches' (upgrade.py). Whichever comes first, a database from before them all goes straight to this one."""
    path = tmp_path / "wardroom.db"
    DB(path).conn.close()
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE access_notices")
    conn.execute("PRAGMA user_version=12")
    conn.commit()
    conn.close()
    db = DB(path)
    assert upgrade.version_of(db.conn) == upgrade.VERSION >= upgrade.ADMIN_UNLOCK and db.val("SELECT COUNT(*) FROM access_notices") == 0
    assert [c.name.split("-")[1] for c in (tmp_path / "backups").glob("*.db")] == ["v12"]
    db.conn.close()


@pytest.mark.sqlite_only
def test_a_failed_upgrade_leaves_everything_as_it_was(tmp_path, monkeypatch):
    app, _ = busy(tmp_path)
    path = app.cfg.db_path
    app.db.conn.close()
    make_old(path)
    old = dump(path)

    def fail(self):
        raise RuntimeError("no more room")
    monkeypatch.setattr(dbmod.DB, "_fill_state_columns", fail)        # by now tables and columns have been added
    with pytest.raises(upgrade.DatabaseError, match="left as it was"):
        DB(path)
    assert dump(path) == old
    monkeypatch.undo()
    DB(path).conn.close()
    assert upgrade.version_of(sqlite3.connect(path)) == upgrade.VERSION


@pytest.mark.sqlite_only
def test_without_room_for_a_copy_nothing_is_touched(tmp_path, monkeypatch):
    app, _ = busy(tmp_path)
    path = app.cfg.db_path
    app.db.conn.close()
    make_old(path)
    old = dump(path)

    def full(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(upgrade, "back_up", full)
    with pytest.raises(upgrade.DatabaseError, match="could not be copied first"):
        DB(path)
    assert dump(path) == old


@pytest.mark.sqlite_only
def test_a_newer_database_is_refused_untouched(tmp_path):
    path = tmp_path / "wardroom.db"
    DB(path).conn.close()
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version={upgrade.VERSION + 1}")
    conn.close()
    old = path.read_bytes()
    with pytest.raises(upgrade.DatabaseError, match="newer Wardroom"):
        DB(path)
    assert path.read_bytes() == old and not (tmp_path / "backups").exists()


def test_the_service_says_so_without_a_traceback(tmp_path):
    import subprocess
    home = tmp_path / "home"
    home.mkdir()
    conn = sqlite3.connect(home / "wardroom.db")
    conn.execute("PRAGMA user_version=99")
    conn.close()
    done = subprocess.run([sys.executable, "-m", "wardroom"], cwd=CORE.parent, capture_output=True, text=True, timeout=60,
                          env={**os.environ, "WARDROOM_HOME": str(home), "WARDROOM_LLM": "mock"})
    assert done.returncode == 4 and "newer Wardroom" in done.stderr and "Traceback" not in done.stderr


@pytest.mark.sqlite_only
def test_copies_go_after_thirty_days(tmp_path):
    path = tmp_path / "wardroom.db"
    folder = tmp_path / "backups"
    folder.mkdir()
    for name, days in (("wardroom-v0-old.db", 31), ("wardroom-v0-recent.db", 29), ("mine.db", 400)):
        (folder / name).write_text("x")
        os.utime(folder / name, (time.time() - days * 86_400,) * 2)
    DB(path).conn.close()
    assert sorted(p.name for p in folder.iterdir()) == ["mine.db", "wardroom-v0-recent.db"]


# ------------------------------------------------------------------ going back
@pytest.mark.sqlite_only
def test_restore_brings_a_copy_back_and_keeps_what_was_there(tmp_path, capsys):
    app, c = busy(tmp_path)
    path = app.cfg.db_path
    app.db.conn.close()
    make_old(path)
    old = dump(path)
    app = make_app(tmp_path)                                          # upgrades it
    app.store.create_thread("made since")
    app.db.conn.close()
    ctx = context(tmp_path, WARDROOM_HOME=str(path.parent), WARDROOM_PORT="1")
    since = dump(path)
    with pytest.raises(ctl.LauncherError, match="PostgreSQL server"):
        ctl.cmd_restore(replace(ctx, env={**ctx.env, "WARDROOM_DATABASE_URL": "postgresql://w@localhost/w"}))
    assert ctl.cmd_restore(ctx) == 0
    name = re.search(r"wardroom-v0-\S+\.db", capsys.readouterr().out)[0]
    with pytest.raises(ctl.LauncherError, match="no copy named"):
        ctl.cmd_restore(ctx, "../wardroom.db")
    held = ctl.acquire_lock(ctx.lock_path)
    with pytest.raises(ctl.LauncherError, match="running"):
        ctl.cmd_restore(ctx, name)
    held.close()
    assert dump(path) == since
    assert ctl.cmd_restore(ctx, name) == 0
    assert dump(path) == old
    kept = [p for p in ctl.database_copies(ctx) if "replaced" in p.name]
    assert len(kept) == 1 and dump(kept[0]) == since
    assert ctl.cmd_restore(ctx, kept[0].name) == 0 and dump(path) == since          # and so it can be undone


@pytest.mark.sqlite_only
def test_restore_over_a_damaged_database_sets_it_aside(tmp_path):
    app, _ = busy(tmp_path)
    path = app.cfg.db_path
    app.db.conn.close()
    make_old(path)
    DB(path).conn.close()
    ctx = context(tmp_path, WARDROOM_HOME=str(path.parent), WARDROOM_PORT="1")
    path.write_bytes(b"not a database at all" * 100)
    copy = ctl.database_copies(ctx)[0]
    assert ctl.cmd_restore(ctx, copy.name) == 0 and dump(path) == dump(copy)
    assert next(path.parent.glob("wardroom.db.damaged-*")).read_bytes().startswith(b"not a database")
    copy.write_bytes(b"junk" * 1000)
    with pytest.raises(ctl.LauncherError):
        ctl.cmd_restore(ctx, copy.name)


# ------------------------------------------------------------------ the columns
def test_state_columns_follow_the_json_through_every_change(tmp_path):
    app, c = busy(tmp_path)

    def row(table, i):
        return app.db.one(f"SELECT * FROM {table} WHERE id=?", i)
    child = json.loads(task(app, "ws")["data"])["child"]
    m = row("missions", child)
    assert (m["parent_mission_id"], m["parent_task_id"]) == (c["mid"], task(app, "ws")["id"])
    assert app.store.mission_family(c["mid"]) == [c["mid"], child] and [x["id"] for x in app.orch.children_of(c["mid"])] == [child]
    assert row("missions", c["mid"])["hold_reason"] == "budget"
    app.store.patch_mission_data(c["mid"], hold=None, budget_usd=7)
    assert (row("missions", c["mid"])["hold_reason"], row("missions", c["mid"])["budget_usd"]) == (None, 7.0)
    app.store.patch_agent_state(c["worker"], legacy_deferred=None)
    assert row("agents", c["worker"])["legacy_deferred"] is None and row("agents", c["worker"])["bequeathed_at"]
    app.store.set_agent(c["worker"], activity="x")                    # a write that does not touch the JSON leaves them alone
    assert row("agents", c["worker"])["bequeathed_at"]
    opened = app.store.open_questions(c["tid"])
    assert [q["content"] for q in opened] == ["Blue?"]
    app.answer_question(opened[0]["id"], option="Yes")
    q = row("messages", opened[0]["id"])
    assert not app.store.open_questions() and (q["question_status"], q["answered_via"]) == ("answered", "option")
    assert app.db.val("SELECT COUNT(*) FROM messages WHERE question_id=?", q["id"]) == 1


@pytest.mark.parametrize("bad", ["not json {", "[1]", '"text"', "null", "", '{"parent": "x", "hold": 3, "acceptance": [], "budget_usd": "9"}'])
def test_garbage_in_the_json_reads_as_no_state(tmp_path, bad):
    app, c = busy(tmp_path)
    app.db.update("missions", c["mid"], data=bad)
    m = app.db.one("SELECT * FROM missions WHERE id=?", c["mid"])
    assert m["data"] == bad and (m["parent_mission_id"], m["hold_reason"], m["acceptance_state"], m["budget_usd"]) == (None, None, None, 0.0)


def test_text_that_looks_like_state_is_not_taken_for_it(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    app.store.add_message(c["tid"], "agent", "x", c["lead"], meta={"kind": "error", "detail": '"kind":"question","status":"open"', "nested": {"kind": "question", "status": "open"}})
    assert app.store.open_questions() == []


def test_no_query_looks_for_state_inside_json():
    """`LIKE` is for searching what people and agents wrote; one-time upgrade code apart, nothing else may use it."""
    allowed = {("memory.py", "m.content LIKE"), ("recall.py", "content LIKE"), ("db.py", "UPDATE transcript SET opens_turn"), ("postgres.py", "ILIKE")}
    for path in CORE.glob("*.py"):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\bLIKE\b|json_extract|json_each|\bGLOB\b", line):
                assert any(path.name == f and what in line for f, what in allowed), f"{path.name}:{n}: {line.strip()}"


def test_nothing_sets_a_state_column_by_hand():
    names = "|".join(c for cols in state_columns.DECLARED.values() for c, _ in cols if c not in ("kind", "mission_id", "budget_usd"))
    for path in CORE.glob("*.py"):
        if path.name != "state_columns.py":
            assert not re.search(rf"SET [^\"]*\b({names})\s*=|\.update\(\"(messages|agents|missions|inbox|tasks)\"[^)\n]*\b({names})=",
                                 path.read_text(encoding="utf-8").replace("UPDATE transcript SET opens_turn=1", "")), path.name      # the upgrade itself
