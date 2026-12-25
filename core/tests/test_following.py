"""A copy that follows what a worker saves (following.py)."""
from __future__ import annotations

import asyncio
import random
import time

import helpers_postgres
import pytest
from test_saving import OPEN, Worker, everything, server, there, worker  # noqa: F401
from wardroom import following, saving
from wardroom.db import DB, now

pytestmark = pytest.mark.skipif(not helpers_postgres.URL, reason="WARDROOM_TEST_POSTGRES says where a server is")


class Reader:
    def __init__(self, server, path):
        self.db = DB.__new__(DB)
        OPEN(self.db, path)
        self.told: list = []
        self.follower = following.Follower(path, server, lambda tables, lost: self.told.append(tables))

    def reach(self, worker: Worker) -> None:
        worker.save()
        asyncio.run(asyncio.wait_for(self.follower.reached(worker.saver.batch), 20))

    def end(self) -> None:
        self.follower.stop()
        self.db.conn.close()


@pytest.fixture
def reader(server, worker, tmp_path):
    worker.agent("ag_first")
    worker.save()
    made = Reader(server, tmp_path / "reader.db")
    made.follower.start()
    yield made
    made.end()


def test_a_reader_has_what_was_saved_before_and_after_it_came(worker, reader):
    assert [r["id"] for r in reader.db.all("SELECT id FROM agents")] == ["ag_first"]
    worker.agent("ag_2", state="Größe 😀")
    worker.db.update("agents", "ag_first", turns=4)
    reader.reach(worker)
    assert everything(reader.db.conn) == everything(worker.db.conn)
    assert reader.follower.loads == 1 and any(t and "agents" in t for t in reader.told)


def test_it_hears_of_a_change_at_once(worker, reader, monkeypatch):
    """And does not only find it when it looks."""
    monkeypatch.setattr(following, "LOOK", 8)
    worker.agent("ag_2")
    reader.reach(worker)
    began = time.monotonic()
    worker.agent("ag_3")
    reader.reach(worker)
    assert time.monotonic() - began < 4


def test_rows_that_went_or_changed_places(worker, reader):
    for i in (1, 2):
        worker.db.insert("goal_parts", {"id": f"p{i}", "goal_id": "g", "namespace_id": "n", "key": f"k{i}", "title": "t", "brief": "b", "done_when": "d", "status": "waiting", "created_at": now(), "updated_at": now()})
    worker.db.insert("people_log", {"at": now(), "by_id": "local", "what": "looked", "about_id": "u", "reason": "because"})
    reader.reach(worker)
    with worker.db.tx():
        for part, key in (("p1", "aside"), ("p2", "k1"), ("p1", "k2")):
            worker.db.update("goal_parts", part, key=key)
    worker.db.run("DELETE FROM agents")
    worker.db.run("UPDATE people_log SET reason=''")
    reader.reach(worker)
    assert everything(reader.db.conn) == everything(worker.db.conn)
    assert reader.db.val("SELECT COUNT(*) FROM agents") == 0 and reader.follower.loads == 1


def test_it_goes_on_with_the_next_worker(server, worker, reader, tmp_path):
    second = Worker(server, tmp_path / "two.db")
    second.agent("ag_2")
    reader.reach(second)
    assert everything(reader.db.conn) == everything(second.db.conn) and reader.follower.loads == 1
    second.end()


@pytest.mark.parametrize("what", ["away for too long", "another history", "everything changed"])
def test_it_loads_everything_when_it_cannot_follow(server, worker, reader, what, monkeypatch):
    worker.db.insert("people_log", {"at": now(), "by_id": "local", "what": "looked", "about_id": "u", "reason": "because"})
    reader.reach(worker)
    if what == "another history":
        there(server, "UPDATE wr_feed SET mark='other' RETURNING 1")
    elif what == "away for too long":
        there(server, "DELETE FROM wr_feed WHERE batch <= (SELECT batch FROM wr_worker) RETURNING 1")
    else:
        monkeypatch.setattr(saving, "TOLD", 0)
    worker.agent("ag_2")
    reader.reach(worker)
    until = time.monotonic() + 20
    while reader.follower.loads == 1 and time.monotonic() < until:
        time.sleep(0.05)
    assert reader.follower.loads >= 2 and everything(reader.db.conn) == everything(worker.db.conn)


def test_the_feed_does_not_grow_for_ever(server, worker, monkeypatch):
    monkeypatch.setattr(saving, "FEED", 3)
    for i in range(8):
        worker.agent(f"ag_{i}")
        worker.save()
    assert [r[0] for r in there(server, "SELECT batch FROM wr_feed ORDER BY 1")] == [worker.saver.batch - i for i in (2, 1, 0)]


def test_a_server_that_goes_away_is_waited_for(worker, reader, _databases):
    _databases.admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = ANY(%s)", (list(_databases.made.values()),))
    worker.agent("ag_2")
    reader.reach(worker)
    assert everything(reader.db.conn) == everything(worker.db.conn)


def test_a_reader_never_sees_half_of_a_change(worker, reader):
    """The worker always changes both agents in one transaction, and the reader looks all the time."""
    worker.agent("ag_2")
    rng, seen = random.Random(5), set()
    for i in range(300):
        with worker.db.tx():
            for name in ("ag_first", "ag_2"):
                worker.db.update("agents", name, turns=i)
        if rng.random() < 0.3:
            time.sleep(0.005)
        got = [r[0] for r in reader.db.conn.execute("SELECT turns FROM agents ORDER BY id")]
        assert len(set(got)) == 1 or len(got) == 1, got
        seen.add(got[0])
    reader.reach(worker)
    assert len(seen) > 5 and everything(reader.db.conn) == everything(worker.db.conn)


def do(server, sql: str) -> None:
    conn = server._open()
    conn.execute(sql)
    conn.close()


def until(what) -> None:
    end = time.monotonic() + 20
    while not what() and time.monotonic() < end:
        time.sleep(0.02)
    assert what()


@pytest.mark.parametrize("trouble", ["the feed is gone", "the feed is empty", "it cannot write"])
def test_it_goes_on_after_any_trouble(server, worker, reader, trouble, monkeypatch):
    """As while a backup is put back, or the disk is full."""
    if trouble == "it cannot write":
        def full(rows):
            raise RuntimeError("disk full")
        monkeypatch.setattr(reader.follower, "_write", full)
        worker.agent("ag_2")
        worker.save()
        until(lambda: reader.follower.batch == -1 or reader.follower.loads > 1)
        monkeypatch.undo()
    else:
        do(server, "ALTER TABLE wr_feed RENAME TO aside" if "gone" in trouble else "CREATE TABLE aside AS SELECT * FROM wr_feed; DELETE FROM wr_feed")
        until(lambda: reader.follower.batch == -1 or time.monotonic() - reader.follower.seen > 2)
        do(server, "ALTER TABLE aside RENAME TO wr_feed" if "gone" in trouble else "INSERT INTO wr_feed SELECT * FROM aside")
    worker.agent("ag_3")
    reader.reach(worker)
    assert everything(reader.db.conn) == everything(worker.db.conn)


def test_nobody_is_kept_in_mind_who_does_not_wait_any_more(reader):
    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(reader.follower.reached(10**9), 0.05)
    asyncio.run(go())
    assert not reader.follower._waiting


def test_a_worker_of_another_version_is_not_followed(server, reader):
    there(server, "UPDATE wardroom_facts SET value='9999' WHERE name='version' RETURNING 1")
    seen = reader.follower.seen
    time.sleep(2.5)
    assert reader.follower.seen - seen < 2 and reader.follower._thread.is_alive()


def test_what_was_written_does_not_pile_up(worker, reader):
    for i in range(30):
        worker.db.insert("transcript", {"agent_id": "ag_first", "seq": i, "role": "user", "content": "x" * 400_000, "created_at": now()})
        reader.reach(worker)
    log = reader.follower.path.with_name(reader.follower.path.name + "-wal")
    assert log.stat().st_size < 10_000_000
