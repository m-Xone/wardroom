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

from wardroom import api as api_module, config, sealing  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.crypto import DecryptError, PlaintextError, UnknownKey  # noqa: E402
from wardroom.db import DB, now  # noqa: E402
from wardroom.upgrade import DatabaseError  # noqa: E402

from helpers_crypto import CountingKMS  # noqa: E402
from helpers_lineage import call, crew, http, settled  # noqa: E402
from test_owners import records  # noqa: E402
from test_pipeline import until  # noqa: E402

FILE = sealing.Encryption("file")
WORD = "zebrafinch"
# Text columns that are left readable, and hold nothing anybody wrote: ids, times, states, models, names the system gives.
READABLE = {
    "settings": "key value", "users": "id issuer subject email name role status created_at last_seen_at", "sessions": "id_hash user_id",
    "namespaces": "id kind created_by created_at", "members": "user_id namespace_id role added_at",
    "requests": "id namespace_id from_thread_id from_agent_id from_mission_id to_thread_id status mission_id created_at answered_at finished_at part_id",
    "goals": "id namespace_id thread_id status created_by created_at finished_at",
    "goal_parts": "id goal_id namespace_id thread_id status request_id created_at updated_at finished_at",
    "user_settings": "user_id key", "usage_daily": "user_id day model", "threads": "id created_at updated_at lead_agent_id agent_seq owner_id namespace_id",
    "messages": "id thread_id role agent_id created_at reply_to kind question_status answered_via question_id mission_id",
    "agents": "id thread_id mission_id task_id role name model effort status created_at last_active_at usage parent_id heir_id retired_at bequeathed_at legacy_deferred",
    "transcript": "agent_id role created_at", "inbox": "agent_id thread_id kind sender created_at available_at delivered_at uid",
    "missions": "id thread_id status director_agent_id created_by created_at started_at finished_at goal_id parent_mission_id parent_task_id hold_reason acceptance_state",
    "tasks": "id thread_id mission_id kind role status assignee_agent_id depends_on review_of reviewers created_by created_at updated_at assign_to",
    "bus": "id thread_id mission_id from_agent_id from_name to_addr to_name created_at reply_to other_thread_id",
    "sandboxes": "id thread_id name image runtime network status container created_by created_at last_used_at previews mode egress ip",
    "egress_log": "ts thread_id sandbox_id host action reason",
    "memory": "id kind scope thread_id source created_at updated_at role mission_id agent_id status stats source_ref namespace_id",
    "memory_events": "memory_id ts op agent_id agent_name uid", "memory_log": "ts op memory_id kind scope thread_id actor namespace_id uid",
    "schedules": "id thread_id agent_id next_run_at created_at", "decisions": "id thread_id mission_id kind status supersedes superseded_by agent_id author created_at",
    "workspace_versions": "id thread_id task_id manifest created_at",
    "jobs": "id thread_id agent_id sandbox_id pid log_path status started_at finished_at keep_until expect_until",
    "events": "ts thread_id agent_id type owner_id uid", "usage_log": "ts thread_id agent_id model"}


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
    app.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    app.db.conn.close()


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
    records(app, "ann")                # one of everything, with the word in every text of it
    call(app, app.db.val("SELECT id FROM agents WHERE role='engineer' LIMIT 1"), "fs_write", path="g.txt", content=WORD)
    close(app)
    found = {(t, c) for t, rows in raw(app.cfg.db_path).items() for r in rows for c, v in r.items() if WORD in str(v)}
    assert found == {("users", "name"), ("sandboxes", "name"), ("sandboxes", "container"), ("bus", "from_name"), ("egress_log", "host"), ("egress_log", "reason"),
                     ("jobs", "log_path"), ("sessions", "id_hash")}         # what the test puts there; the service never puts content there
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
            if len(done) == stop_at or (stop_at == "vacuum" and state == {"state": "on"}):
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
    _, app, a, b = two
    for c in (a, b):
        app.store.push(c["worker"], "notice", "go")
    app.db.conn.execute("UPDATE main.agents SET state='planted' WHERE id=?", (a["worker"],))

    async def run():
        await app.start()
        await until(lambda: app.db.val("SELECT turns FROM agents WHERE id=?", b["worker"]), timeout=20, what="the other thread's agent to work")
        await app.runtime.shutdown()
    asyncio.run(run())
    assert app.db.val("SELECT 1 FROM threads WHERE id=?", a["tid"]) is None and "left out" in caplog.text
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
        assert tuple(app.db.conn.execute("SELECT status FROM main.agents WHERE id=?", (c["worker"],)).fetchone()) == ("idle",)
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
        app.db.seal._refused_at -= 1000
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


# ------------------------------------------------------------------ settings
def test_the_settings():
    read = sealing.from_environment
    assert read({}, shared=False) is None and read({"WARDROOM_ENCRYPTION": "file"}, shared=False) == FILE
    with pytest.raises(ValueError, match="shared install"):
        read({}, shared=True)
    with pytest.raises(ValueError, match="must be file, vault"):
        read({"WARDROOM_ENCRYPTION": "yes"}, shared=False)
    vault = {"WARDROOM_ENCRYPTION": "vault", "WARDROOM_VAULT_URL": "https://vault.example:8200", "WARDROOM_VAULT_KEY": "wardroom", "WARDROOM_VAULT_TOKEN_FILE": "/t"}
    made = read(vault, shared=True)
    assert made.kind == "vault" and made.vault_mount == "transit" and repr(made.kms(Path())) == "VaultTransit('https://vault.example:8200', 'transit/wardroom')"
    for name in ("URL", "KEY", "TOKEN_FILE"):
        with pytest.raises(ValueError, match=f"WARDROOM_VAULT_{name}"):
            read({k: v for k, v in vault.items() if k != f"WARDROOM_VAULT_{name}"}, shared=True)
    with pytest.raises(ValueError, match="https"):
        read({**vault, "WARDROOM_VAULT_URL": "http://vault.example"}, shared=True)
    assert now()
