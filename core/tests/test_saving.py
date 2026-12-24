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
from wardroom.db import DB, now  # noqa: E402

pytestmark = pytest.mark.skipif(not helpers_postgres.URL, reason="WARDROOM_TEST_POSTGRES says where a server is")
OPEN = getattr(DB, "plain_init", DB.__init__)


class Worker:
    def __init__(self, server: postgres.Server, path: Path, start: bool = True):
        self.number, before = saving.take_over(server)
        self.db = DB.__new__(DB)
        OPEN(self.db, path)
        if before:
            saving.load(server, self.db.conn)
        saving.take_note(self.db.conn, not before)
        self.saver = saving.Saver(self.db.conn, path, server, self.number)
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
server, path, r = postgres.Server(sys.argv[1]), Path(sys.argv[2]), random.Random(int(sys.argv[3]))
number, before = saving.take_over(server)
db = DB(path)
if before:
    saving.load(server, db.conn)
else:
    for i in range(10):
        db.insert("agents", {{"id": f"ag_{{i}}", "thread_id": "t", "role": "x", "name": "n", "model": "m", "effort": "e", "created_at": now(), "last_active_at": now(), "turns": 100}})
saving.take_note(db.conn, not before)
saver = saving.Saver(db.conn, path, server, number)
saver.start()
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
    """Each moves turns between agents in transactions, so the sum shows a transaction that is there by half."""
    script = tmp_path / "busy.py"
    script.write_text(BUSY.format(core=str(Path(saving.__file__).resolve().parents[1]), tests=str(Path(__file__).parent)))
    r, told = random.Random(3), 0
    env = {k: v for k, v in os.environ.items() if k != "WARDROOM_TEST_POSTGRES"}
    for i in range(6):
        p = subprocess.Popen([sys.executable, str(script), server.url, str(tmp_path / f"w{i}.db"), str(i)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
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
