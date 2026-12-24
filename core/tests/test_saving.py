"""A worker's working copy and what is saved of it on a PostgreSQL server (saving.py)."""
from __future__ import annotations

import asyncio
import os
import random
import signal
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import helpers_postgres  # noqa: E402
from wardroom import postgres, saving  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.db import DB, now  # noqa: E402

pytestmark = pytest.mark.skipif(not helpers_postgres.URL, reason="WARDROOM_TEST_POSTGRES says where a server is")
OPEN = getattr(DB, "plain_init", DB.__init__)
OPEN_APP = App.__init__


class Worker:
    def __init__(self, server: postgres.Server, path: Path, start: bool = True):
        self.there = server._open()
        self.number, before = saving.take_over(self.there)
        self.db = DB.__new__(DB)
        OPEN(self.db, path)
        if before:
            saving.load(server, self.db.conn)
        saving.take_note(self.db.conn, not before)
        self.saver = saving.Saver(self.db.conn, path, server, self.number, self.there)
        if start:
            self.saver.start()

    def save(self) -> None:
        asyncio.run(asyncio.wait_for(self.saver.saved(), 20))

    def agent(self, name: str, **more) -> None:
        self.db.insert("agents", {"id": name, "thread_id": "t", "role": "engineer", "name": name, "model": "m", "effort": "high", "created_at": now(), "last_active_at": now(), **more})

    def end(self) -> None:
        self.saver.stop()
        self.db.conn.close()


@pytest.fixture
def server(tmp_path, _databases):
    made = postgres.Server(_databases.of(tmp_path / "saved"))
    saving.prepare(made)
    yield made
    made.close()


@pytest.fixture
def worker(server, tmp_path):
    made = Worker(server, tmp_path / "one.db")
    yield made
    made.end()


def there(server: postgres.Server, sql: str) -> list[tuple]:
    conn = server._open()
    try:
        return [tuple(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def everything(conn) -> dict:
    return {t: [tuple(r) for r in conn.execute(f"SELECT rowid, * FROM main.{t} ORDER BY rowid")] for t in saving.tables(conn)}


def test_a_new_worker_has_all_that_was_saved(server, worker, tmp_path):
    worker.agent("ag_1", state='{"text": "Größe \\u0000 😀"}', turns=3)
    worker.db.set_setting("limits", {"daily": 1.5})
    worker.db.insert("transcript", {"agent_id": "ag_1", "seq": 1, "role": "user", "content": "x" * 300_000, "created_at": now()})
    worker.db.insert("usage_log", {"ts": now(), "thread_id": "t", "agent_id": "ag_1", "model": "m", "cost_usd": 0.1 + 0.2})
    worker.save()
    had = everything(worker.db.conn)
    second = Worker(server, tmp_path / "two.db")
    assert everything(second.db.conn) == had and len(had["agents"]) == 1
    second.end()


def test_a_later_start_changes_nothing_on_the_server(server, monkeypatch):
    """Neither the tables nor the rules, which would stop whoever is saving at that moment."""
    made = []
    monkeypatch.setattr(postgres.Server, "_make_reader", staticmethod(lambda conn: made.append(1)))
    saving.prepare(server)
    assert made == [] and "wr_worker" not in [r[0] for r in there(server, "SELECT tablename FROM pg_policies")]


def test_a_change_that_is_taken_back_is_not_saved(server, worker):
    worker.agent("ag_1")
    worker.save()
    with pytest.raises(RuntimeError):
        with worker.db.tx():
            worker.agent("ag_2")
            worker.db.update("agents", "ag_1", turns=9)
            raise RuntimeError
    worker.db.set_setting("later", 1)
    worker.save()
    assert there(server, "SELECT id, turns FROM agents") == [("ag_1", 0)]


def test_names_that_change_places_and_rows_that_are_replaced(server, worker):
    """In one batch each: the server has the same unique names, and sees only how it ended."""
    for i in (1, 2):
        worker.db.insert("goal_parts", {"id": f"p{i}", "goal_id": "g", "namespace_id": "n", "key": f"k{i}", "title": "t", "brief": "b", "done_when": "d", "status": "waiting", "created_at": now(), "updated_at": now()})
    worker.save()
    with worker.db.tx():
        for part, key in (("p1", "aside"), ("p2", "k1"), ("p1", "k2")):
            worker.db.update("goal_parts", part, key=key)
    worker.save()
    assert there(server, "SELECT id, key FROM goal_parts ORDER BY id") == [("p1", "k2"), ("p2", "k1")]
    worker.db.conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('a', '1')")
    worker.save()
    worker.db.conn.execute("INSERT OR REPLACE INTO settings (rowid, key, value) VALUES (900, 'a', '2')")
    worker.save()
    assert there(server, "SELECT value FROM settings WHERE key='a'") == [("2",)]


def test_what_is_only_added_to_can_lose_its_words_and_nothing_else(server, worker):
    row = {"at": now(), "by_id": "local", "what": "looked", "about_id": "u", "reason": "because"}
    worker.db.insert("people_log", row)
    worker.save()
    worker.db.run("UPDATE people_log SET reason='' WHERE about_id='u'")
    worker.save()
    assert there(server, "SELECT what, reason FROM people_log WHERE about_id='u'") == [("looked", "")]


def test_whoever_was_before_is_refused(server, worker, tmp_path):
    worker.agent("ag_1")
    worker.save()
    second = Worker(server, tmp_path / "two.db")
    worker.agent("ag_late")
    with pytest.raises(saving.Fenced):
        worker.save()
    with pytest.raises(saving.Fenced):                 # and stays so, also for who asks later
        worker.save()
    second.agent("ag_2")
    second.save()
    assert there(server, "SELECT id FROM agents ORDER BY id") == [("ag_1",), ("ag_2",)]
    second.end()


def test_whoever_was_before_is_told_so_also_when_their_rows_clash(server, worker, tmp_path):
    second = Worker(server, tmp_path / "two.db")
    second.agent("ag_1")
    second.agent("ag_2")
    second.save()
    worker.agent("ag_2")               # here it is the first row, and there the second
    with pytest.raises(saving.Fenced):
        worker.save()
    assert there(server, "SELECT id FROM agents ORDER BY rowid") == [("ag_1",), ("ag_2",)]
    second.end()


def test_a_server_that_goes_away_is_waited_for(server, worker, _databases):
    worker.agent("ag_1")
    worker.save()
    name = there(server, "SELECT current_database()")[0][0]
    _databases.admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s", (name,))
    worker.agent("ag_2")
    worker.save()
    assert there(server, "SELECT COUNT(*) FROM agents") == [(2,)]


def test_what_is_saved_need_not_be_noted_any_more(server, worker):
    for i in range(20):
        worker.agent(f"ag_{i}")
    worker.save()
    worker.saver.tidy()
    assert worker.db.conn.execute("SELECT COUNT(*) FROM wr_changed").fetchone()[0] <= 1
    worker.agent("ag_more")                            # numbers go on, so this is seen as new
    worker.save()
    assert there(server, "SELECT COUNT(*) FROM agents") == [(21,)]


BUSY = """
import asyncio, random, sys
from pathlib import Path
sys.path[:0] = [{core!r}, {tests!r}]
from wardroom import postgres, saving
from wardroom.db import DB, now
path, r = Path(sys.argv[2]), random.Random(int(sys.argv[3]))
copy = saving.Copy(path, sys.argv[1])
db = DB(path)
copy.begin(db)
copy.start()
saver = copy.saver
if db.get_setting("k") is None:
    for i in range(10):
        db.insert("agents", {{"id": f"ag_{{i}}", "thread_id": "t", "role": "x", "name": "n", "model": "m", "effort": "e", "created_at": now(), "last_active_at": now(), "turns": 100}})
async def go():
    k = db.get_setting("k", 0)
    while True:
        for _ in range(r.randint(1, 12)):
            k += 1
            a, b = r.sample(range(10), 2)
            with db.tx():
                db.run("UPDATE agents SET turns=turns-1 WHERE id=?", f"ag_{{a}}")
                db.run("UPDATE agents SET turns=turns+1 WHERE id=?", f"ag_{{b}}")
                db.insert("transcript", {{"agent_id": f"ag_{{a}}", "seq": k, "role": "user", "content": str(k), "created_at": now()}})
                db.set_setting("k", k)
        await saver.saved()
        print(k, flush=True)
        saver.tidy()
asyncio.run(go())
"""


def test_workers_that_are_killed_lose_nothing_that_was_confirmed(server, tmp_path):
    """Each moves turns between agents in transactions, so the sum shows a transaction that is there by half. Every other one finds the file of
    the one before and goes on with it; the others start with nothing but the server."""
    script = tmp_path / "busy.py"
    script.write_text(BUSY.format(core=str(Path(saving.__file__).resolve().parents[1]), tests=str(Path(__file__).parent)))
    r, told = random.Random(3), 0
    env = {k: v for k, v in os.environ.items() if k != "WARDROOM_TEST_POSTGRES"}
    for i in range(8):
        p = subprocess.Popen([sys.executable, str(script), server.url, str(tmp_path / f"w{i // 2}.db"), str(i)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        first = p.stdout.readline()
        assert first, p.stderr.read()
        asyncio.run(asyncio.sleep(r.random() * 0.2))
        p.send_signal(signal.SIGKILL)
        lines = [first, *p.stdout.readlines()]
        p.wait()
        p.stderr.close()
        confirmed = int([line for line in lines if line.endswith("\n")][-1])
        saved = int(there(server, "SELECT value FROM settings WHERE key='k'")[0][0])
        assert saved >= confirmed > told
        assert there(server, "SELECT SUM(turns) FROM agents") == [(1000,)] and there(server, "SELECT COUNT(*), MAX(seq) FROM transcript") == [(saved, saved)]
        told = confirmed


# ====================================================================== the application over it

@pytest.fixture
def made(tmp_path, _databases, monkeypatch):
    """Makes the application on a data folder, over one database on the server."""
    monkeypatch.setattr(DB, "__init__", OPEN)
    monkeypatch.setattr(App, "__init__", OPEN_APP)
    url, open_apps = _databases.of(tmp_path / "saved"), []

    def make(home: str = "home") -> App:
        from dataclasses import replace

        from wardroom import config
        app = App(replace(config.load(), home=tmp_path / home, llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off", database_url=url))
        app.provider.delay = 0
        open_apps.append(app)
        return app
    yield make
    for app in open_apps:
        app.copy.end()
        app.db.close()


def test_a_mission_goes_on_with_another_worker(made, tmp_path):
    from test_pipeline import until
    first = made("one")

    async def ask():
        await first.start()
        thread = first.store.create_thread("Work")
        first.post_user_message(thread["id"], "build a small thing")
        await until(lambda: first.db.val("SELECT status FROM missions") == "done", 60)
        await first.stop()
        return thread["id"]
    tid = asyncio.run(ask())
    second = made("two")
    assert first.db.val("SELECT COUNT(*) FROM transcript") == second.db.val("SELECT COUNT(*) FROM transcript") > 10
    assert second.db.val("SELECT status FROM missions") == "done" and second.store.thread_row(tid)["title"]
    assert not (tmp_path / "two" / "wardroom.db").exists()             # where a local install has its own


def test_the_file_is_used_again_unless_somebody_else_was_there(made, caplog):
    caplog.set_level("INFO")
    first = made("one")
    first.db.set_setting("mine", 1)
    first.copy.end()
    again = made("one")
    assert again.db.get_setting("mine") == 1 and "the working copy was made" not in caplog.text
    again.db.set_setting("mine", 2)
    again.copy.end()
    other = made("two")
    other.db.set_setting("mine", 3)
    other.copy.end()
    assert made("one").db.get_setting("mine") == 3 and "another worker has used the database since" in caplog.text


def test_a_file_that_is_older_than_the_server_is_not_used(made, tmp_path):
    """As after a power cut: the server has what the disk here had not written yet."""
    first = made("one")
    first.db.set_setting("k", "kept")
    first.copy.end()
    first.db.conn.execute("DELETE FROM wr_changed")
    first.db.conn.execute("DELETE FROM main.settings WHERE key='k'")
    first.db.conn.execute("DELETE FROM wr_changed")
    first.db.close()
    assert made("one").db.get_setting("k") == "kept"


def test_a_backup_that_was_put_back_on_the_server_counts(made):
    """The file here has the same name and number and more changes than the server knows of, but not the changes in between."""
    first = made("one")
    first.db.set_setting("k", "early")
    asyncio.run(first.copy.saved())
    conn = first.copy.server._open()
    early = conn.execute("SELECT worker, saved FROM wr_worker").fetchone()
    for i in range(5):
        first.db.set_setting("k", f"late {i}")
    asyncio.run(first.copy.saved())
    first.copy.saver.tidy()
    first.copy.end()
    first.db.close()
    conn.execute("UPDATE wr_worker SET worker=%s, saved=%s", tuple(early))
    conn.execute("UPDATE settings SET value='\"early\"' WHERE key='k'")
    conn.close()
    assert made("one").db.get_setting("k") == "early"


def test_a_tool_and_an_answer_wait_until_it_is_saved(made, monkeypatch):
    from wardroom import tools
    app = made()
    thread = app.store.create_thread("T")
    lead = app.store.agent_row(thread["lead_agent_id"])
    seen = []

    async def saved():
        seen.append("saved")
    monkeypatch.setattr(app.copy, "saved", saved)

    async def run(*a):
        seen.append("done")
        return "ok", False
    monkeypatch.setattr(tools, "_execute", run)
    asyncio.run(tools.execute(app, lead, "list_tasks", {}))
    assert seen == ["saved", "done"]


@pytest.mark.parametrize("busy", [True, False])
def test_a_worker_that_was_taken_over_stops(made, monkeypatch, busy):
    """One with nothing to do as well: it would show people what is not so any more."""
    monkeypatch.setattr(saving, "LOOK", 0.2)
    stopped = []
    monkeypatch.setattr(saving.signal, "raise_signal", stopped.append)
    first = made("one")

    async def go():
        watching = asyncio.create_task(first.copy.watch())
        made("two")
        if busy:
            first.db.set_setting("late", 1)
        await asyncio.wait_for(watching, 20)
    asyncio.run(go())
    assert stopped == [signal.SIGTERM]
    assert made("three").db.get_setting("late") is None


def test_an_answer_over_the_web_waits_as_well(made, monkeypatch):
    from dataclasses import replace

    from test_goals import http
    from wardroom import api as api_module
    first = made("one")
    first.copy.end()
    first.db.close()
    api = api_module.create_app(replace(first.cfg))
    app = api.state.core
    asked, real = [], app.copy.saved

    async def saved():
        asked.append(1)
        await real()
    monkeypatch.setattr(app.copy, "saved", saved)

    async def go():
        assert (await http(api, "POST", "/api/threads", {"title": "New"}))[0] == 200
        assert asked == [1]
        assert (await http(api, "GET", "/api/threads"))[0] == 200 and asked == [1]
    asyncio.run(go())
    assert there(app.copy.server, "SELECT COUNT(*) FROM threads WHERE title='New'") == [(1,)]
    app.copy.end()
    app.db.close()


def test_the_unlock_service_can_write_its_notices_and_nothing_else(made):
    """It has a connection of its own, which may change one table. That a notice is to be saved is noted by that table's trigger alone."""
    import sqlite3

    from wardroom.unlock.service import _only_notices
    app = made()
    conn = sqlite3.connect(app.cfg.db_path, isolation_level=None)
    conn.set_authorizer(_only_notices)
    names = [r[1] for r in app.db.conn.execute("PRAGMA table_info(access_notices)") if r[3] or r[5]]
    conn.execute(f"INSERT INTO access_notices ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})", ["x"] * len(names))
    conn.execute("UPDATE access_notices SET kind='closed' WHERE id='x'")
    for sql in ("INSERT INTO wr_changed (t, r) VALUES ('users', 1)", "DELETE FROM wr_changed", "UPDATE users SET role='admin'", "DELETE FROM access_notices"):
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            conn.execute(sql)
    conn.close()
    asyncio.run(app.copy.saved())
    assert there(app.copy.server, "SELECT id, kind FROM access_notices") == [("x", "closed")]


# ====================================================================== what a review found

def test_what_an_earlier_version_kept_on_the_server_is_still_there(made, tmp_path, _databases):
    """For one version Wardroom asked the server itself. Its tables hold everything, and nothing says who writes."""
    url = _databases.empty(tmp_path / "earlier")
    before = DB.__new__(DB)
    OPEN(before, Path("unused"), url)
    before.insert("threads", {"id": "th_1", "title": "From before", "owner_id": "local", "namespace_id": "local", "created_at": now(), "updated_at": now()})
    before.close()
    from dataclasses import replace
    app = App(replace(made("aside").cfg, home=tmp_path / "home", database_url=url))
    assert app.db.val("SELECT title FROM threads") == "From before"
    app.db.set_setting("k", 1)
    asyncio.run(app.copy.saved())
    assert there(app.copy.server, "SELECT id FROM threads") == [("th_1",)]
    app.copy.end()
    app.db.close()


def test_a_data_folder_is_one_processs(made, monkeypatch):
    """Whatever the server says about who is at work: here it lets a second one in, as after a lost connection."""
    first = made("one")
    monkeypatch.setattr(postgres, "WAIT_FOR_LOCK", 0.3)
    from wardroom.upgrade import DatabaseError
    with pytest.raises(DatabaseError, match="using this data folder"):
        made("one")
    first.db.set_setting("k", 1)
    asyncio.run(first.copy.saved())                    # it was not disturbed
    first.copy.end()
    assert made("one").db.get_setting("k") == 1


def test_a_start_that_fails_leaves_the_folder_free(made, monkeypatch):
    def fail(*a):
        raise RuntimeError("no")
    with monkeypatch.context() as m:
        m.setattr("wardroom.app.open_seal", fail)
        with pytest.raises(RuntimeError):
            made("one")
    monkeypatch.setattr(postgres, "WAIT_FOR_LOCK", 0.3)
    made("one")


def test_a_server_that_lost_what_it_had_confirmed_gets_all_of_it_again(server, worker, _databases):
    """As when a standby takes over that was behind: rows, changes and deletions of before are missing there."""
    for i in range(3):
        worker.agent(f"ag_{i}")
    worker.save()
    early = there(server, "SELECT saved FROM wr_worker")[0][0]
    worker.agent("ag_late")
    worker.db.update("agents", "ag_0", turns=5)
    worker.db.run("DELETE FROM agents WHERE id='ag_1'")
    worker.save()
    worker.saver.tidy()
    name = there(server, "SELECT current_database()")[0][0]
    conn = server._open()
    conn.execute("UPDATE agents SET turns=0 WHERE id='ag_0'")
    conn.execute("DELETE FROM agents WHERE id='ag_late'")
    conn.execute("CREATE TEMP TABLE again AS SELECT * FROM agents WHERE id='ag_2'")
    conn.execute("UPDATE again SET id='ag_1', rowid=50")
    conn.execute("INSERT INTO agents SELECT * FROM again")                        # which had been deleted
    conn.execute("UPDATE wr_worker SET saved=%s", (early,))
    conn.close()
    _databases.admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s", (name,))
    worker.agent("ag_after")
    worker.save()
    assert there(server, "SELECT id, turns FROM agents ORDER BY id") == [("ag_0", 5), ("ag_2", 0), ("ag_after", 0), ("ag_late", 0)]


def test_a_lock_that_the_server_keeps_for_a_lost_connection_is_waited_for(server, worker, monkeypatch, caplog):
    worker.agent("ag_1")
    worker.save()
    free = []
    monkeypatch.setattr(server, "locked", lambda conn: bool(free))
    worker.there.close()
    worker.agent("ag_2")

    async def go():
        waiting = asyncio.create_task(worker.saver.saved())
        await asyncio.sleep(1.2)
        assert not waiting.done() and worker.saver.trouble is None and "still with the connection that was lost" in caplog.text
        free.append(1)
        await asyncio.wait_for(waiting, 10)
    asyncio.run(go())
    assert there(server, "SELECT COUNT(*) FROM agents") == [(2,)]
