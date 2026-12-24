"""Encryption of what people and agents write, through the whole service (crypto/ has tests of its own). The rest of the
suite runs with WARDROOM_ENCRYPTION=file as well as without; what is here is what only shows when it is on."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import api as api_module, config, recovery_kit, sealing  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.crypto import DecryptError, PlaintextError, UnknownKey  # noqa: E402
from wardroom.db import DB, now  # noqa: E402
from wardroom.upgrade import DatabaseError  # noqa: E402

from helpers_crypto import CountingKMS  # noqa: E402
from helpers_lineage import call, crew, http, settled  # noqa: E402
from test_owners import records  # noqa: E402
from test_pipeline import until  # noqa: E402

pytestmark = pytest.mark.sqlite_only          # about the files; on a server: test_key_server.py

FILE = sealing.Encryption("file")
WORD = "zebrafinch"
# Text columns that are left readable, and hold nothing anybody wrote: ids, times, states, models, names the system gives.
READABLE = {
    "settings": "key value", "access_notices": "id namespace_id audience grant_id kind at ends_at ended_at due_at", "unlock_tickets": "hash user_id nonce session", "users": "id issuer subject email name role status created_at last_seen_at disabled_at data_until data_destroyed_at data_due_at data_moved_at", "people_log": "at by_id what about_id uid", "legal_holds": "user_id set_by set_at", "sessions": "id_hash user_id", "thread_reads": "user_id thread_id",
    "namespaces": "id kind created_by created_at", "members": "user_id namespace_id role added_at",
    "requests": "id namespace_id from_thread_id from_agent_id from_mission_id to_thread_id status mission_id created_at answered_at finished_at part_id",
    "goals": "id namespace_id thread_id status created_by created_at finished_at",
    "goal_parts": "id goal_id namespace_id thread_id status request_id created_at updated_at finished_at",
    "apps": "id namespace_id thread_id created_by created_at gone_at", "app_people": "app_id user_id added_by added_at", "app_told": "app_id user_id told_at",
    "visits": "id_hash session_hash user_id app_id created_at",
    "user_settings": "user_id key", "usage_daily": "user_id day model paid_by", "own_keys": "user_id version saved_at problem problem_at", "threads": "id created_at updated_at lead_agent_id agent_seq owner_id namespace_id",
    "messages": "id thread_id role agent_id created_at reply_to kind question_status answered_via question_id mission_id",
    "agents": "id thread_id mission_id task_id role name model effort status created_at last_active_at usage parent_id heir_id retired_at bequeathed_at legacy_deferred",
    "transcript": "agent_id role created_at", "inbox": "agent_id thread_id kind created_at available_at delivered_at uid",
    "missions": "id thread_id status director_agent_id created_by created_at started_at finished_at goal_id parent_mission_id parent_task_id hold_reason acceptance_state",
    "tasks": "id thread_id mission_id kind role status assignee_agent_id depends_on review_of reviewers created_by created_at updated_at assign_to",
    "bus": "id thread_id mission_id from_agent_id from_name to_addr to_name created_at reply_to other_thread_id",
    "sandboxes": "id thread_id name image runtime network status container created_by created_at last_used_at previews mode egress ip",
    "egress_log": "ts thread_id sandbox_id host action reason",
    "memory": "id kind scope thread_id source created_at updated_at role mission_id agent_id status stats namespace_id",
    "memory_events": "memory_id ts op agent_id agent_name uid", "memory_log": "ts op memory_id kind scope thread_id actor namespace_id uid",
    "schedules": "id thread_id agent_id next_run_at created_at", "decisions": "id thread_id mission_id kind status supersedes superseded_by agent_id author created_at",
    "workspace_versions": "id thread_id task_id manifest created_at",
    "jobs": "id thread_id agent_id sandbox_id pid log_path status started_at finished_at keep_until expect_until",
    "watch_signals": "id thread_id mission_id agent_id kind first_at last_at", "watch_log": "at what finding_id thread_id agent_id by_id uid",
    "watch_findings": "id thread_id mission_id agent_id scope source kinds level status verdict sure unlooked held held_at agreed_owner agreed_admin decided decided_by decided_at created_at updated_at owner_id agent_name",
    "watch_decoys": "thread_id created_at",
    "events": "ts thread_id agent_id type owner_id uid", "usage_log": "ts thread_id agent_id model paid_by"}


def cfg_at(tmp_path, encryption=FILE, home="home"):
    return replace(config.load(), home=tmp_path / home, llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off", encryption=encryption)


def raw(path: Path) -> dict[str, list[dict]]:
    """What is really in the file, past everything of Wardroom's."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    out = {t: [dict(r) for r in conn.execute(f"SELECT rowid AS rid, * FROM {t} ORDER BY rowid")]
           for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()}
    conn.close()
    return out


def told(app: App) -> dict:
    """Every row as the engine reads it, without what encryption adds."""
    out = {}
    for (table,) in app.db.conn.execute("SELECT name FROM main.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
        rows = app.db.all(f"SELECT * FROM {table} ORDER BY rowid")
        out[table] = [{k: v for k, v in r.items() if k != "uid" and (table, k) != ("workspace_versions", "manifest")} for r in rows
                      if (table, r.get("key")) != ("settings", sealing.MARK)]
    return out


def close(app: App) -> None:
    asyncio.run(app.stoa.close())
    if not app.db.server:
        app.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    app.db.conn.close()
    if app.db.seal:
        app.db.seal.ring.release()


def holds(folder: Path, word: str) -> list[str]:
    """Files with the word in them, live workspaces aside: sandboxes have to read those."""
    return [str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file() and "workspace" not in p.relative_to(folder).parts and word.encode() in p.read_bytes()]


# ------------------------------------------------------------------ what is in the files
def test_every_text_column_is_encrypted_or_known_to_hold_nothing(tmp_path):
    db = DB(tmp_path / "wardroom.db")
    for (table,) in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
        text = {r["name"] for r in db.conn.execute(f"PRAGMA table_info({table})") if r["type"] == "TEXT"}
        sealed = set(sealing.COLUMNS.get(table, ((),))[0])
        assert text - sealed == set(READABLE[table].split()), f"{table}: say in sealing.COLUMNS that a new column is encrypted, or here why it need not be"
        assert sealed <= text
    db.conn.close()


def test_nothing_that_was_written_is_in_the_database(tmp_path):
    app = App(cfg_at(tmp_path))
    ids = records(app, "ann")          # one of everything, with the word in every text of it
    app.store.memory_create(kind="note", scope="global", title="t", content="c", namespace_id="ann", source_ref=WORD)
    other = crew(app, tid=app.store.create_thread(f"{WORD} other", "ann")["id"])
    call(app, other["lead"], "send_message", to=app.store.thread_row(ids["thread_id"])["lead_agent_id"], body=WORD)
    call(app, app.db.val("SELECT id FROM agents WHERE role='engineer' LIMIT 1"), "fs_write", path="g.txt", content=WORD)
    close(app)
    found = {(t, c) for t, rows in raw(app.cfg.db_path).items() for r in rows for c, v in r.items() if WORD in str(v)}
    assert found == {("users", "name"), ("sandboxes", "name"), ("sandboxes", "container"), ("bus", "from_name"), ("egress_log", "host"), ("egress_log", "reason"),
                     ("jobs", "log_path"), ("sessions", "id_hash"), ("visits", "id_hash"), ("visits", "session_hash"), ("unlock_tickets", "hash")}         # what the test puts there; the service never puts content there
    for table, (columns, _, _) in sealing.COLUMNS.items():
        for r in raw(app.cfg.db_path)[table]:
            assert all(r[c] in (None, *sealing.EMPTY) or r[c].startswith("wr-enc:1:") for c in columns), table


def test_a_whole_mission_leaves_no_trace_on_disk_or_in_the_log(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    app = App(cfg_at(tmp_path))
    app.provider.delay = 0.001

    async def run():
        await app.start()
        thread = app.store.create_thread(f"{WORD} plan")
        app.db.set_user_setting("local", "profile", {"instructions": WORD})
        app.post_user_message(thread["id"], f"Research {WORD} and build a prototype of {WORD}")
        await until(lambda: app.db.val("SELECT status FROM missions") == "done", timeout=60, what="the mission")
        await settled(app, timeout=60)
        await app.stop()
        return thread
    thread = asyncio.run(run())
    assert WORD in app.db.val("SELECT report FROM missions") and WORD in app.db.val("SELECT GROUP_CONCAT(content) FROM transcript")
    tid = thread["id"]
    version = app.workspaces._version(tid, app.workspaces.scan(tid), WORD, None)
    path = next(iter(json.loads(app.workspaces._get(tid, app.db.val("SELECT manifest FROM workspace_versions WHERE id=?", version)))))
    known = app.workspaces.read_version(tid, version, path)[0]
    app.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    app.db.conn.close()
    assert holds(tmp_path, WORD) == [] and WORD not in caplog.text
    names = [p.name for p in tmp_path.rglob("*")]
    assert hashlib.sha256(known).hexdigest() not in names and (tmp_path / "home" / "threads" / tid / "history" / "sealed" / "blobs").is_dir()


# ------------------------------------------------------------------ turning it on and off
ODD = ["wr-enc:1:abc:xyz", "wr-plain:1:x", "wr-enc:", "é\u2028\x00 end"]


def lived_in(tmp_path) -> App:
    """An install without encryption that has been used, with text in it that looks like a ciphertext."""
    app = App(cfg_at(tmp_path, None))
    ids = records(app, "ann")
    for text in ODD:
        app.store.add_message(ids["thread_id"], "user", text)
        app.store.memory_create(kind="note", scope="global", title=text, content=text, namespace_id="ann")
    app.events.emit("settings.changed", {"x": WORD}, to="*")
    app.events.emit("x", {"x": WORD}, thread_id="th_gone")
    t = app.db.one("SELECT * FROM tasks WHERE kind='work'")
    m = app.workspaces.scan(ids["thread_id"])
    app.workspaces._version(ids["thread_id"], m, "one", None)
    app.workspaces._set_base(t, m)
    return app


def files_of(app: App) -> tuple:
    tid = app.db.val("SELECT thread_id FROM workspace_versions WHERE label='one'")
    t = app.db.one("SELECT * FROM tasks WHERE kind='work'")
    base = app.workspaces._base(t)
    return (app.workspaces.read_version(tid, app.db.val("SELECT id FROM workspace_versions WHERE label='one'"), "f.txt"),
            {p: app.workspaces._get(tid, e[0]) for p, e in base.items()})


def test_an_install_is_encrypted_and_decrypted_whole(tmp_path, monkeypatch, caplog):
    app = lived_in(tmp_path)
    before, files = told(app), files_of(app)
    close(app)
    assert holds(tmp_path, "zebrafinch says") and holds(tmp_path / "home" / "threads", WORD)
    app = App(cfg_at(tmp_path))
    assert app.db.conn.execute("SELECT content FROM main.messages").fetchone()[0].startswith("wr-enc:")
    assert told(app) == before and files_of(app) == files
    close(app)
    assert holds(tmp_path, "zebrafinch says") == [] and holds(tmp_path / "home" / "threads", WORD) == []      # not in free pages or the log either
    there = cfg_at(tmp_path)
    monkeypatch.setattr(config, "load", lambda: there)
    assert sealing.main(["decrypt"]) == 0
    monkeypatch.undo()
    app = App(cfg_at(tmp_path, None))
    assert before.pop("own_keys") and told(app).pop("own_keys") == []           # people's API keys are never there to be read
    before["own_keys"] = []
    assert app.db.seal is None and told(app) == before and files_of(app) == files
    close(app)
    monkeypatch.setattr(config, "load", lambda: there)
    assert sealing.main(["decrypt"]) == 1                              # there is nothing to decrypt
    monkeypatch.undo()
    app = App(cfg_at(tmp_path))                                        # and on again, with the keys there are
    assert told(app) == before
    close(app)


def test_what_was_there_is_not_in_what_is_left_of_the_file(tmp_path):
    """Where SQLite does not clear what it lets go of, which depends on how it was built."""
    app = lived_in(tmp_path)
    for n in range(200):
        app.store.add_message(app.db.val("SELECT id FROM threads"), "user", f"zebrafinch says {n} " * 40)
    close(app)
    cfg = cfg_at(tmp_path)
    conn = sqlite3.connect(cfg.db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA secure_delete=OFF").fetchall()
    sealing.open_seal(conn, cfg.home, FILE)
    assert (cfg.home / "wardroom.db-wal").exists() and holds(tmp_path, "zebrafinch says") == []       # while it is still open
    conn.close()


@pytest.mark.parametrize("stop_at", [1, 4, 9, 15, 30, "history", "vacuum"])
def test_turning_it_on_can_be_cut_off_anywhere(tmp_path, monkeypatch, stop_at):
    app = lived_in(tmp_path)
    before, files = told(app), files_of(app)
    close(app)
    monkeypatch.setattr(sealing, "BATCH", 2)
    done = []
    if stop_at == "history":
        from wardroom import history
        monkeypatch.setattr(history.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
    else:
        set_state = sealing._set_state

        def stopping(conn, state):
            if len(done) == stop_at or (stop_at == "vacuum" and (state or {}).get("state") == "on"):
                raise KeyboardInterrupt
            done.append(1)
            set_state(conn, state)
        monkeypatch.setattr(sealing, "_set_state", stopping)
    with pytest.raises(KeyboardInterrupt):
        App(cfg_at(tmp_path))
    monkeypatch.undo()
    with pytest.raises(DatabaseError, match="WARDROOM_ENCRYPTION is not set"):
        App(cfg_at(tmp_path, None))
    app = App(cfg_at(tmp_path))
    assert told(app) == before and files_of(app) == files
    close(app)
    assert holds(tmp_path, "zebrafinch says") == []


def test_it_does_not_start_without_the_right_keys(tmp_path):
    app = lived_in(tmp_path)
    close(app)
    close(App(cfg_at(tmp_path)))
    keys = tmp_path / "home" / "keys"
    with pytest.raises(DatabaseError, match="WARDROOM_ENCRYPTION is not set"):
        App(cfg_at(tmp_path, None))
    for name, said in (("keys.db", "key store"), ("organization.json", "organization key")):
        shutil.move(keys / name, tmp_path / name)
        with pytest.raises(DatabaseError, match=said):
            App(cfg_at(tmp_path))
        assert not (keys / name).exists()                               # nothing is made in its place
        shutil.move(tmp_path / name, keys / name)
    other = App(cfg_at(tmp_path, home="other"))
    close(other)
    with pytest.raises(DatabaseError):
        App(cfg_at(tmp_path, replace(FILE, key_file=tmp_path / "other" / "keys" / "organization.json")))
    close(App(cfg_at(tmp_path)))


# ------------------------------------------------------------------ values that were changed past the service
@pytest.fixture
def two(tmp_path):
    api = api_module.create_app(cfg_at(tmp_path))
    app = api.state.core
    yield api, app, crew(app, title="One"), crew(app, title="Two")
    asyncio.run(app.stoa.close())


def test_a_value_that_was_moved_or_replaced_is_refused_and_says_so(two):
    api, app, a, b = two
    first, second = (app.store.add_message(a["tid"], "user", t)["id"] for t in ("first", "second"))
    app.db.conn.execute("UPDATE main.messages SET content=(SELECT content FROM main.messages WHERE id=?) WHERE id=?", (first, second))
    with pytest.raises(DecryptError, match="messages.content"):
        app.store.message_row(second)
    status, said = asyncio.run(http(api, "GET", f"/api/threads/{a['tid']}/messages"))
    assert status == 500 and "cannot be read" in said["error"] and "first" not in said["error"]
    app.db.conn.execute("UPDATE main.messages SET content='planted' WHERE id=?", (second,))
    with pytest.raises(PlaintextError):
        app.store.message_row(second)
    assert app.store.message_row(first)["content"] == "first"
    assert asyncio.run(http(api, "GET", f"/api/threads/{b['tid']}/messages"))[0] == 200


def test_what_cannot_be_read_does_not_stop_the_others(two, caplog):
    """What it is in rests as a whole, so that nothing in there seems to be gone to the rest of it."""
    api, app, a, _ = two
    app.store.add_user("ann", "Ann")
    b = crew(app, tid=app.store.create_thread("b", "ann")["id"])
    for c in (a, b):
        app.store.push(c["worker"], "notice", "go")
    app.db.conn.execute("UPDATE main.agents SET state='planted' WHERE id=?", (a["worker"],))

    async def run():
        await app.start()
        await until(lambda: app.db.val("SELECT turns FROM agents WHERE id=?", b["worker"]), timeout=20, what="the other thread's agent to work")
        await app.runtime.shutdown()
    asyncio.run(run())
    assert app.db.val("SELECT COUNT(*) FROM threads") == 1 and caplog.text.count("cannot be read") == 1
    assert "unreadable" in {i["kind"] for i in asyncio.run(http(api, "GET", "/api/attention"))[1]["items"]}
    row = app.db.conn.execute("SELECT turns, state FROM main.agents WHERE id=?", (a["worker"],)).fetchone()
    assert tuple(row) == (0, "planted")                                # and it was not written over


def test_a_tool_that_meets_it_stops_the_turn_and_not_only_the_call(two):
    _, app, a, _ = two
    app.db.conn.execute("UPDATE main.tasks SET title='planted'")
    with pytest.raises(PlaintextError):
        call(app, a["worker"], "list_tasks")


def test_deleting_a_thread_destroys_its_key(two):
    _, app, a, b = two
    message = app.store.add_message(a["tid"], "user", "hello")["id"]
    kept = tuple(app.db.conn.execute("SELECT * FROM main.messages WHERE id=?", (message,)).fetchone())
    asyncio.run(app.delete_thread(a["tid"]))
    app.db.conn.execute(f"INSERT INTO main.messages VALUES ({','.join('?' * len(kept))})", kept)         # as from an old copy of the database
    with pytest.raises(UnknownKey):
        app.store.message_row(message)
    assert app.store.thread_row(b["tid"])["title"]


# ------------------------------------------------------------------ the key service
@pytest.fixture
def remote(tmp_path, monkeypatch):
    kms = CountingKMS()
    monkeypatch.setattr(sealing.Encryption, "kms", lambda self, home: kms)
    api = api_module.create_app(cfg_at(tmp_path))
    return api, api.state.core, kms


def test_nothing_fails_while_the_key_service_is_away(remote, caplog):
    api, app, kms = remote
    clock = [1000.0]
    app.db.seal.ring._clock = lambda: clock[0]
    c = crew(app)
    app.store.push(c["worker"], "notice", "go")
    real = app.provider.complete

    async def run():
        async def cut(*args, **kwargs):                               # it goes away in the middle of the first turn
            app.provider.complete = real
            kms.away, clock[0] = True, clock[0] + 7200
            return await real(*args, **kwargs)
        app.provider.complete = cut
        await app.start()
        await until(lambda: app.runtime.locked and not app.runtime.turns, timeout=20, what="the engine to pause")
        clock[0] += 10
        status, said = await http(api, "GET", f"/api/threads/{c['tid']}")
        assert status == 503 and "Nothing is lost" in said["error"]
        assert (await http(api, "GET", "/api/health"))[0] == 200
        assert tuple(app.db.conn.execute("SELECT status FROM main.agents WHERE id=?", (c["worker"],)).fetchone()) == ("running",)
        kms.away, clock[0] = False, clock[0] + 10
        await until(lambda: not app.runtime.locked and app.db.val("SELECT turns FROM agents WHERE id=?", c["worker"]), timeout=30, what="the engine to go on")
        await app.runtime.shutdown()
        await app.stoa.close()
    asyncio.run(run())
    assert "error" not in app.db.val("SELECT GROUP_CONCAT(status) FROM agents") and app.db.val("SELECT status FROM tasks WHERE id=?", c["task"]) != "failed"
    assert app.db.val("SELECT COUNT(*) FROM inbox WHERE body LIKE '%could not be opened%'") == 1
    assert caplog.text.count("agents are paused") == 1


def test_one_namespace_whose_key_is_refused_does_not_stop_the_others(remote):
    _, app, kms = remote
    clock = [1000.0]
    app.db.seal.ring._clock = lambda: clock[0]
    app.store.add_user("ann", "Ann")
    a, b = crew(app, tid=app.store.create_thread("a", "ann")["id"]), crew(app)
    clock[0] += 7200                                                   # nothing is in memory any more
    unwrap = kms.unwrap

    async def refusing(wrapped, context):
        if context == "user:ann":
            kms.refuse = True
        try:
            return await unwrap(wrapped, context)
        finally:
            kms.refuse = False
    kms.unwrap = refusing
    for c in (a, b):
        app.db.conn.execute("UPDATE main.agents SET status='running' WHERE id=?", (c["worker"],))

    async def run():
        await app.start()
        await until(lambda: app.db.val("SELECT turns FROM agents WHERE id=?", b["worker"]), timeout=20, what="the other namespace to work")
        assert app.db.val("SELECT COUNT(*) FROM threads WHERE namespace_id='ann'") == 0
        kms.unwrap = unwrap
        app.db.seal._looked -= 1000
        await until(lambda: app.db.val("SELECT COUNT(*) FROM threads WHERE namespace_id='ann'"), timeout=20, what="it to be tried again")
        await app.runtime.shutdown()
        await app.stoa.close()
    asyncio.run(run())


def test_the_key_service_is_seldom_asked(remote):
    api, app, kms = remote
    c = crew(app)
    asked = kms.unwraps
    for _ in range(20):
        assert asyncio.run(http(api, "GET", f"/api/threads/{c['tid']}/activity"))[0] == 200
    assert kms.unwraps - asked <= 1
    asyncio.run(app.stoa.close())


# ------------------------------------------------------------------ what an independent review found
def test_settings_that_cannot_be_read_are_not_replaced(two):
    api, app, a, _ = two
    app.db.set_user_setting("local", "profile", {"instructions": "keep me"})
    app.db.set_user_setting("local", "defaults", {"lead_effort": "low"})
    app.db.conn.execute("UPDATE main.user_settings SET value='planted' WHERE key='defaults'")
    with pytest.raises(PlaintextError) as e:
        app.store.defaults("local")
    assert app.db.seal.set_aside(e.value)
    app.db.shadow()
    assert app.db.val("SELECT COUNT(*) FROM threads") == 0
    assert asyncio.run(http(api, "PATCH", "/api/settings", {"profile": {"verbosity": "terse"}, "defaults": {"lead_effort": "high"}}))[0] == 500
    assert app.db.conn.execute("SELECT value FROM main.user_settings WHERE key='defaults'").fetchone()[0] == "planted"
    assert app.store.profile("local")["instructions"] == "keep me"


def test_threads_elsewhere_are_held_when_their_owners_settings_cannot_be_read(tmp_path):
    """Their limits decide what those may spend. The threads are still there for the others in that namespace."""
    app = App(cfg_at(tmp_path))
    for user in ("ann", "bob"):
        app.store.add_user(user, user)
    space = app.namespaces.create("ann", "Team")["id"]
    app.namespaces.set_member(space, "bob")
    hers, his = (crew(app, tid=app.store.create_thread("t", user, space)["id"]) for user in ("ann", "bob"))
    app.db.set_user_setting("ann", "limits", {"daily_budget_usd": 1})
    app.db.conn.execute("UPDATE main.user_settings SET value='planted'")
    with pytest.raises(PlaintextError) as e:
        app.store.limits("ann")
    app.db.seal.set_aside(e.value)
    app.db.shadow()
    assert app.orch.spending_hold(app.store.agent_row(hers["worker"])) == "unreadable" and app.orch.spending_hold(app.store.agent_row(his["worker"])) is None

    async def step():
        app.runtime.step()
        app.orch.watchdog()
        await app.runtime.shutdown()
    asyncio.run(step())                                                # and the engine's rounds, which ask for her limits, do not stop there
    with pytest.raises(PlaintextError):
        app.apply_global_settings({"limits": {"daily_budget_usd": 5}}, "ann")
    close(app)


def test_settings_survive_a_key_that_is_refused_for_a_while(remote):
    api, app, kms = remote
    app.db.set_user_setting("local", "profile", {"instructions": "keep me"})
    app.db.seal.broken = {"namespace": {"local"}}                       # as after a refusal that is over by now
    app.db.shadow()
    assert asyncio.run(http(api, "PATCH", "/api/settings", {"profile": {"verbosity": "terse"}}))[0] == 200
    assert app.store.profile("local")["instructions"] == "keep me"
    asyncio.run(app.stoa.close())


def test_nothing_of_others_is_decrypted_on_the_way_to_ones_own(tmp_path, monkeypatch):
    app = App(cfg_at(tmp_path))
    for user in ("ann", "bob"):
        records(app, user)
    seen, read = set(), app.db.seal.read

    def noting(table, column, stored, *bound):
        seen.add((table, bound))
        return read(table, column, stored, *bound)
    monkeypatch.setattr(app.db.seal, "read", noting)
    from wardroom.viewer import ReadDB
    db = ReadDB(app.cfg.db_path, {"id": "bob", "role": "member"}, app.db.seal)
    for table, (columns, bound, _) in sealing.COLUMNS.items():
        mine = {(table, tuple(r[b] for b in bound)) for r in db.all(f"SELECT * FROM {table}")}
        for sql in (f"SELECT * FROM {table} t WHERE {' OR '.join(f't.{c} LIKE ?' for c in columns)}", f"SELECT COUNT(*) FROM {table} WHERE {' OR '.join(f'{c} LIKE ?' for c in columns)}"):
            db.all(sql, *["%a%"] * len(columns))
        assert (mine or table in ("own_keys", "legal_holds", "people_log", "watch_decoys")) and {s for s in seen if s[0] == table} <= mine, table         # a hold is for administrators, and a person's API key is not opened for them either
    close(app)


def test_what_is_damaged_can_be_set_aside(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    app = lived_in(tmp_path)
    before = told(app)
    close(app)
    app = App(cfg_at(tmp_path))
    bad = "wr-enc:1:0011223344556677:AAAA"
    worker = app.db.val("SELECT agent_id FROM transcript LIMIT 1")
    for sql in ("messages SET content=? WHERE seq=1", "missions SET data=?", "tasks SET key=?, title=title", "goals SET report=?", "threads SET settings=?", "user_settings SET value=?",
                f"transcript SET content=? WHERE agent_id='{worker}' AND seq=1"):
        app.db.conn.execute(f"UPDATE main.{sql}", (bad,))
    blob = next((tmp_path / "home" / "threads").glob("*/history/sealed/blobs/*/*"))
    blob.write_bytes(b"wr-blob:1:0011223344556677:x")
    close(app)
    there = cfg_at(tmp_path)

    def command(name):
        with monkeypatch.context() as m:
            m.setattr(config, "load", lambda: there)
            return sealing.main([name])
    assert command("decrypt") == 1 and "messages.content" in caplog.text and str(blob) in caplog.text and "Nothing was changed" in caplog.text
    close(App(cfg_at(tmp_path)))                                       # so it still starts
    assert command("repair") == 0 and command("repair") == 0 and "nothing to repair" in caplog.text
    kept = [json.loads(line) for line in next((tmp_path / "home" / "unreadable").glob("*.jsonl")).read_text("utf-8").splitlines()]
    assert {r["table"] for r in kept} == {"messages", "missions", "tasks", "goals", "threads", "user_settings", "transcript"} and any(r["row"].get("content") == bad for r in kept)
    assert not blob.exists() and [p for p in (tmp_path / "home" / "unreadable").iterdir() if p.name.endswith(blob.name)]
    for encryption in (FILE, None):
        api = api_module.create_app(cfg_at(tmp_path, encryption))
        app = api.state.core
        after = told(app)
        assert after["messages"][0]["content"] == sealing.GONE and after["messages"][1:] == before["messages"][1:] and after["memory"] == before["memory"]
        assert app.db.val("SELECT COUNT(*) FROM transcript WHERE agent_id=?", worker) == 0 and "start afresh" in app.db.val("SELECT body FROM inbox WHERE agent_id=? ORDER BY id DESC", worker)
        assert app.db.val("SELECT report FROM goals") is None

        async def use():
            app.runtime.recover()
            app.runtime.step()
            for thread in app.db.all("SELECT id FROM threads"):
                assert app.store.thread_obj(thread["id"])["settings"] == {}
            await app.runtime.shutdown()
        asyncio.run(use())
        close(app)
        if encryption:
            assert command("decrypt") == 0


def test_an_agent_at_work_when_its_namespace_is_left_out_comes_back(tmp_path):
    """In the middle of a model call, it sees its own thread disappear. What it had been sent is not lost either."""
    app = App(cfg_at(tmp_path))
    app.store.add_user("ann", "Ann")
    a, b = crew(app), crew(app, title="Two")
    hers = crew(app, tid=app.store.create_thread("b", "ann")["id"])
    other = app.store.add_message(b["tid"], "user", "x")["id"]
    good = app.db.conn.execute("SELECT content FROM main.messages WHERE id=?", (other,)).fetchone()[0]
    real, calls = app.provider.complete, []

    async def run():
        async def slow(req, *args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                app.db.conn.execute("UPDATE main.messages SET content='planted' WHERE id=?", (other,))
                with pytest.raises(PlaintextError) as e:
                    app.store.message_row(other)
                app.runtime._cannot_read(e.value)                      # as when somebody else in the engine meets it
                await asyncio.sleep(60)                                # the call is not waited for
            return await real(req, *args, **kwargs)
        app.provider.complete = slow
        app.store.push(a["worker"], "notice", "the only copy of this")
        await app.start()
        await until(lambda: app.runtime._resting(a["worker"]) and a["worker"] not in app.runtime.turns, timeout=20, what="the turn to end")
        status = app.db.conn.execute("SELECT status FROM main.agents WHERE id=?", (a["worker"],)).fetchone()[0]
        assert status == "running"
        app.store.push(hers["worker"], "notice", "go")
        app.runtime.poke()
        await until(lambda: app.db.val("SELECT turns FROM agents WHERE id=?", hers["worker"]), timeout=20, what="the others to go on")
        app.db.conn.execute("UPDATE main.messages SET content=? WHERE id=?", (good, other))
        app.db.seal._looked -= 1000
        app.runtime.poke()
        await until(lambda: (app.db.val("SELECT turns FROM agents WHERE id=?", a["worker"]) or 0) >= 2, timeout=20, what="it to come back")
        await settled(app)
        await app.runtime.shutdown()
    asyncio.run(run())
    said = app.db.val("SELECT GROUP_CONCAT(content) FROM transcript WHERE agent_id=?", a["worker"])
    assert "the only copy of this" in said and "could not be opened for a while" in said
    assert app.db.val("SELECT status FROM agents WHERE id=?", a["worker"]) != "error"
    close(app)


def test_a_turn_that_finds_its_thread_gone_has_not_failed(two):
    """When it was left out in the very moment before the turn looked."""
    _, app, a, _ = two
    app.store.push(a["worker"], "notice", "x")

    async def turn(agent_id):
        app.db.seal.broken = {"namespace": {"local"}}
        app.db.shadow()
        app.store.agent_row(agent_id)
    app.runtime._turn = turn
    asyncio.run(app.runtime._guarded_turn(a["worker"]))
    app.db.seal.broken = {}
    app.db.shadow()
    assert app.store.agent_row(a["worker"])["status"] != "error" and app.db.val("SELECT status FROM tasks WHERE id=?", a["task"]) != "failed"


def test_what_an_agent_had_taken_from_its_queue_goes_back(two):
    """It is cut off after taking a message and before writing it down."""
    _, app, a, _ = two
    app.store.push(a["worker"], "notice", "the only copy")
    app.db.conn.execute("UPDATE main.memory_log SET title='x'")
    context = app.runtime._context

    def breaking(agent):
        app.db.conn.execute("UPDATE main.threads SET settings='planted' WHERE id=?", (a["tid"],))
        return context(agent)
    app.runtime._context = breaking

    async def run():
        await app.runtime._guarded_turn(a["worker"])
    asyncio.run(run())
    assert app.db.conn.execute("SELECT COUNT(*) FROM main.inbox WHERE agent_id=? AND delivered_at IS NULL", (a["worker"],)).fetchone()[0] >= 1


@pytest.mark.parametrize("cut", ["unlink", "rmtree"])
def test_history_survives_being_cut_off_while_the_old_one_is_deleted(tmp_path, monkeypatch, cut):
    app = lived_in(tmp_path)
    files = files_of(app)
    close(app)
    from wardroom import history

    def die(*args, **kwargs):
        raise KeyboardInterrupt
    if cut == "rmtree":
        monkeypatch.setattr(history.shutil, "rmtree", die)             # the bases are gone, the blobs are still there
    else:
        monkeypatch.setattr(Path, "unlink", die)
    with pytest.raises(KeyboardInterrupt):
        App(cfg_at(tmp_path))
    monkeypatch.undo()
    app = App(cfg_at(tmp_path))
    assert files_of(app) == files
    close(app)
    assert not list((tmp_path / "home" / "threads").glob("*/history/blobs")) and not list((tmp_path / "home" / "threads").glob("*/history/base-*"))


def test_the_old_text_is_not_left_behind_when_somebody_else_has_the_file_open(tmp_path):
    close(lived_in(tmp_path))
    other = sqlite3.connect(cfg_at(tmp_path).db_path, isolation_level=None)
    other.execute("BEGIN")
    other.execute("SELECT COUNT(*) FROM messages").fetchall()
    with pytest.raises(DatabaseError, match="could not be cleared"):
        App(cfg_at(tmp_path))
    other.close()
    close(App(cfg_at(tmp_path)))
    assert holds(tmp_path, "zebrafinch says") == []


def test_a_row_of_a_namespace_that_is_nowhere_else(tmp_path):
    app = lived_in(tmp_path)
    app.db.insert("memory_log", {"ts": now(), "op": "created", "memory_id": "me_x", "kind": "note", "scope": "global", "title": "t", "actor": "user", "namespace_id": "gone"})
    before = told(app)
    close(app)
    app = App(cfg_at(tmp_path))
    assert told(app) == before
    close(app)


def test_columns_that_are_encrypted_since_a_newer_version(tmp_path, monkeypatch):
    app = lived_in(tmp_path)
    before = told(app)
    close(app)
    columns, bound, where = sealing.COLUMNS["messages"]
    monkeypatch.setitem(sealing.COLUMNS, "messages", (("meta",), bound, where))
    app = App(cfg_at(tmp_path))
    assert told(app) == before and app.db.conn.execute("SELECT content FROM main.messages").fetchone()[0].startswith("zebrafinch")
    close(app)
    monkeypatch.undo()
    app = App(cfg_at(tmp_path))
    assert told(app) == before
    close(app)
    assert holds(tmp_path, "zebrafinch says") == []


def test_an_older_key_store_is_noticed(tmp_path):
    app = App(cfg_at(tmp_path))
    crew(app)
    close(app)
    keys = tmp_path / "home" / "keys" / "keys.db"
    shutil.copy(keys, tmp_path / "older.db")
    app = App(cfg_at(tmp_path))
    app.store.add_user("ann", "Ann")
    newer = app.store.create_thread("newer", "ann")["id"]
    close(app)
    shutil.copy(keys, tmp_path / "newest.db")
    shutil.copy(tmp_path / "older.db", keys)
    with pytest.raises(DatabaseError, match="1 threads and 1 namespaces"):
        App(cfg_at(tmp_path))
    shutil.copy(tmp_path / "newest.db", keys)
    app = App(cfg_at(tmp_path))
    assert app.store.thread_row(newer)["title"] == "newer"
    close(app)
    shutil.copy(tmp_path / "older.db", keys)
    with pytest.raises(DatabaseError, match="WARDROOM_KEYS_ARE_LOST=2"):
        App(cfg_at(tmp_path, replace(FILE, keys_are_lost="1")))
    api = api_module.create_app(cfg_at(tmp_path, replace(FILE, keys_are_lost="2")))
    app = api.state.core
    app.db.set_user_setting("ann", "profile", {"tone": "x"})
    assert app.store.profile("ann")["tone"] == "x" and app.store.thread_row(newer)["title"] == sealing.GONE

    async def ask():
        for method, path, body in (("GET", "/api/threads", None), ("GET", "/api/settings", None), ("PATCH", "/api/settings", {"profile": {"tone": "y"}}),
                                   ("GET", "/api/namespaces", None), ("GET", "/api/attention", None), ("POST", "/api/threads", {"title": "t"})):
            assert (await http(api, method, path, body))[0] == 200, path
        await app.stoa.close()
    asyncio.run(ask())
    app.db.conn.close()
    app.db.seal.ring.release()
    close(App(cfg_at(tmp_path)))                                       # the setting is not needed again


def test_repair_does_not_take_an_older_key_store_for_damage(tmp_path, monkeypatch, caplog):
    app = App(cfg_at(tmp_path))
    crew(app)
    close(app)
    keys = tmp_path / "home" / "keys" / "keys.db"
    shutil.copy(keys, tmp_path / "older.db")
    app = App(cfg_at(tmp_path))
    newer = app.store.create_thread("newer")["id"]
    close(app)
    shutil.copy(keys, tmp_path / "newest.db")
    shutil.copy(tmp_path / "older.db", keys)
    there = cfg_at(tmp_path)
    for name in ("repair", "decrypt"):
        with monkeypatch.context() as m:
            m.setattr(config, "load", lambda: there)
            assert sealing.main([name]) == 1
    assert caplog.text.count("older copy of the key store") == 2 and not (tmp_path / "home" / "unreadable").exists()
    shutil.copy(tmp_path / "newest.db", keys)
    app = App(cfg_at(tmp_path))
    assert app.store.thread_row(newer)["title"] == "newer"
    close(app)


@pytest.mark.parametrize("first", ["repair", "decrypt"])
def test_columns_that_are_not_encrypted_yet_are_not_damaged(tmp_path, monkeypatch, first):
    app = lived_in(tmp_path)
    before = told(app)
    close(app)
    columns, bound, where = sealing.COLUMNS["messages"]
    monkeypatch.setitem(sealing.COLUMNS, "messages", (("meta",), bound, where))
    close(App(cfg_at(tmp_path)))
    monkeypatch.undo()
    there = cfg_at(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(config, "load", lambda: there)
        assert sealing.main([first]) == 0                              # by the newer version, before it has ever started
    assert not (tmp_path / "home" / "unreadable").exists()
    app = App(cfg_at(tmp_path, FILE if first == "repair" else None))
    assert told(app) == {**before, **({} if first == "repair" else {"own_keys": []})}
    close(app)


def test_a_refused_namespace_is_not_asked_for_over_and_over(remote):
    _, app, kms = remote
    clock = [1000.0]
    app.db.seal.ring._clock = lambda: clock[0]
    app.store.add_user("ann", "Ann")
    a, b = crew(app, tid=app.store.create_thread("a", "ann")["id"]), crew(app)
    for c in (a, b):
        app.store.push(c["worker"], "notice", "go")
    clock[0] += 7200
    kms.refuse_context = "user:ann"

    async def run():
        await app.start()
        await until(lambda: app.db.val("SELECT turns FROM agents WHERE id=?", b["worker"]), timeout=20, what="the other namespace to work")
        await asyncio.sleep(0.5)
        asked = kms.unwraps
        await asyncio.sleep(1.5)
        assert kms.unwraps - asked < 10
        await app.runtime.shutdown()
        await app.stoa.close()
    asyncio.run(run())


def test_a_key_service_that_is_away_is_not_asked_over_and_over(remote):
    _, app, kms = remote
    clock = [1000.0]
    app.db.seal.ring._clock = lambda: clock[0]
    c = crew(app)
    app.store.push(c["worker"], "notice", "go")
    clock[0] += 7200
    kms.away = True

    async def run():
        await app.start()
        await until(lambda: app.runtime.locked, timeout=20, what="the engine to pause")
        asked = kms.unwraps
        for _ in range(150):
            app.runtime.poke()
            await asyncio.sleep(0.01)
        assert kms.unwraps - asked < 5
        await app.runtime.shutdown()
        await app.stoa.close()
    asyncio.run(run())


def test_a_refused_namespace_does_not_take_a_members_other_things(remote):
    api, app, kms = remote
    space = app.namespaces.create("local", "Team")["id"]
    theirs, mine = app.store.create_thread("theirs", "local", space)["id"], app.store.create_thread("mine")["id"]
    app.store.add_message(theirs, "agent", "?", meta={"kind": "question", "status": "open"})
    app.db.seal.ring.evict(space)
    kms.refuse_context = f"user:{space}"

    async def run():
        status, threads = await http(api, "GET", "/api/threads")
        assert status == 200 and {t["id"]: t["title"] for t in threads} == {theirs: "This thread cannot be read", mine: "mine"}
        for method, path, body in (("GET", f"/api/threads/{mine}", None), ("GET", f"/api/threads/{mine}/messages", None), ("GET", "/api/settings", None),
                                   ("POST", "/api/threads", {"title": "new"})):
            assert (await http(api, method, path, body))[0] == 200, path
        assert {n["name"] for n in (await http(api, "GET", "/api/namespaces"))[1]} == {"Private", "A namespace that cannot be read"}
        assert [i["kind"] for i in (await http(api, "GET", "/api/attention"))[1]["items"]] == ["unreadable"]
        assert (await http(api, "GET", f"/api/threads/{theirs}"))[0] == 500
        await app.stoa.close()
    asyncio.run(run())


def test_a_start_that_fails_lets_go_of_the_key_store(tmp_path, monkeypatch):
    closed, close_store = [], sealing.KeyStore.close
    monkeypatch.setattr(sealing.KeyStore, "close", lambda self: (closed.append(1), close_store(self)))
    app = App(cfg_at(tmp_path))
    crew(app)
    close(app)
    key = tmp_path / "home" / "keys" / "organization.json"
    key.rename(tmp_path / "away.json")
    with pytest.raises(DatabaseError):
        App(cfg_at(tmp_path))
    (tmp_path / "away.json").rename(key)
    monkeypatch.setattr(sealing, "_has_its_keys", lambda *a: (_ for _ in ()).throw(DatabaseError("no")))
    with pytest.raises(DatabaseError):
        App(cfg_at(tmp_path))
    assert len(closed) == 3


def test_a_thread_deleted_since_the_copy_of_the_database_was_made(tmp_path):
    app = App(cfg_at(tmp_path))
    a, b = crew(app), crew(app, title="Two")
    app.db.insert("requests", {"id": "rq_1", "namespace_id": "local", "from_thread_id": b["tid"], "from_agent_id": b["lead"], "to_thread_id": a["tid"], "title": "t",
                               "brief": "b", "done_when": "d", "status": "accepted", "created_at": now()})
    path = app.cfg.db_path
    app.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    shutil.copy(path, tmp_path / "copy.db")
    asyncio.run(app.delete_thread(a["tid"]))
    close(app)
    shutil.copy(tmp_path / "copy.db", path)
    app = App(cfg_at(tmp_path))
    assert [t["id"] for t in app.db.all("SELECT id FROM threads")] == [b["tid"]] and app.db.val("SELECT status FROM requests") == "cancelled"
    assert app.db.val("SELECT COUNT(*) FROM agents WHERE thread_id=?", a["tid"]) == 0
    close(app)


def test_a_damaged_thread_does_not_take_the_list_from_everybody(two):
    api, app, a, b = two
    app.db.conn.execute("UPDATE main.threads SET title='planted' WHERE id=?", (a["tid"],))
    status, threads = asyncio.run(http(api, "GET", "/api/threads"))
    assert status == 200 and {t["id"]: t.get("unreadable", False) for t in threads} == {a["tid"]: True, b["tid"]: False}


def test_what_was_begun_by_one_version_is_finished_by_the_next(tmp_path, monkeypatch):
    app = lived_in(tmp_path)
    before = told(app)
    close(app)
    columns, bound, where = sealing.COLUMNS["messages"]
    monkeypatch.setitem(sealing.COLUMNS, "messages", (("meta",), bound, where))
    from wardroom import history

    def die(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(history, "convert_history", die)               # every table is done, the end is not
    with pytest.raises(KeyboardInterrupt):
        App(cfg_at(tmp_path))
    monkeypatch.undo()
    app = App(cfg_at(tmp_path))
    assert told(app) == before
    close(app)
    assert holds(tmp_path, "zebrafinch says") == []


def test_a_namespace_that_rests_loses_nothing_meanwhile(two):
    _, app, a, b = two

    async def step():
        app.runtime.step()
        await app.runtime.shutdown()
    sandbox = {"id": "sb_1", "thread_id": a["tid"], "name": "main", "image": "i", "runtime": "docker", "network": "none", "status": "running", "container": "c",
               "created_at": now(-90_000), "last_used_at": now(-90_000)}
    app.db.insert("sandboxes", sandbox)
    app.db.insert("jobs", {"id": "jo_1", "thread_id": a["tid"], "agent_id": a["worker"], "sandbox_id": "sb_1", "command": "train", "pid": "1", "log_path": "l",
                           "status": "running", "started_at": now(), "keep_until": now(3600)})
    app.db.insert("goals", {"id": "go_1", "namespace_id": "local", "thread_id": a["tid"], "title": "g", "brief": "b", "done_when": "d", "status": "active", "created_at": now()})
    app.db.conn.execute("UPDATE main.agents SET state='planted' WHERE id=?", (a["worker"],))
    with pytest.raises(PlaintextError) as e:
        app.store.agent_row(a["worker"])
    assert app.db.seal.set_aside(e.value)
    app.db.shadow()
    assert app.jobs.keeps_alive("sb_1") and not app.store.is_shared(a["tid"])
    asyncio.run(step())                                                # nothing in the engine trips over what is not there
    asyncio.run(app.delete_thread(a["tid"]))                           # and the thread can be deleted, which cures the rest
    assert app.db.val("SELECT COUNT(*) FROM threads") == 1 and app.db.val("SELECT COUNT(*) FROM goals") == 0
    assert app.store.thread_row(b["tid"]) and (("thread", a["tid"]) not in app.db.seal.ring.scopes())
    asyncio.run(step())


def test_nobodys_profile_goes_into_a_thread_whose_namespace_cannot_be_read(two):
    _, app, _, _ = two
    space = app.namespaces.create("local", "Team")["id"]
    thread = app.store.create_thread("t", "local", space)["id"]
    app.db.conn.execute("UPDATE main.namespaces SET name='planted' WHERE id=?", (space,))
    with pytest.raises(PlaintextError) as e:
        app.db.one("SELECT * FROM namespaces WHERE id=?", space)
    app.db.seal.set_aside(e.value)
    app.db.shadow()
    assert app.store.is_shared(thread) and app.store.is_shared("th_unknown")


def test_an_event_that_comes_late_does_not_get_in_the_way(two):
    api, app, a, b = two
    app.db.seal.scope_of("events", {"thread_id": a["tid"]})            # its namespace is remembered
    asyncio.run(app.delete_thread(a["tid"]))
    app.db.insert("events", {"ts": now(), "thread_id": a["tid"], "type": "x", "data": '{"x":1}', "owner_id": "local"})
    assert app.db.all("SELECT data FROM events")[-1]["data"] == '{"x":1}'


# ------------------------------------------------------------------ settings
def test_the_settings():
    read = sealing.from_environment
    assert read({}, shared=False) is None and read({"WARDROOM_ENCRYPTION": "file"}, shared=False) == FILE
    with pytest.raises(ValueError, match="shared install"):
        read({}, shared=True)
    with pytest.raises(ValueError, match="must be file, vault"):
        read({"WARDROOM_ENCRYPTION": "yes"}, shared=False)
    vault = {"WARDROOM_ENCRYPTION": "vault", "WARDROOM_VAULT_URL": "https://vault.example:8200", "WARDROOM_VAULT_KEY": "wardroom", "WARDROOM_VAULT_TOKEN_FILE": "/t",
             "WARDROOM_RECOVERY_KEY": recovery_kit.setting(b"k" * 32)}
    made = read(vault, shared=True)
    assert made.kind == "vault" and made.vault_mount == "transit" and repr(made.kms(Path())) == "VaultTransit('https://vault.example:8200', 'transit/wardroom')"
    for name in ("URL", "KEY", "TOKEN_FILE"):
        with pytest.raises(ValueError, match=f"WARDROOM_VAULT_{name}"):
            read({k: v for k, v in vault.items() if k != f"WARDROOM_VAULT_{name}"}, shared=True)
    with pytest.raises(ValueError, match="https"):
        read({**vault, "WARDROOM_VAULT_URL": "http://vault.example"}, shared=True)
    assert now()
