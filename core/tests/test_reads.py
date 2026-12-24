"""How much of a thread is unread is each person's own (store.py, `thread_reads`): what came since they last had it open."""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402
from wardroom.db import LOCAL  # noqa: E402
from wardroom.upgrade import VERSION, version_of  # noqa: E402

from helpers_lineage import crew  # noqa: E402
from test_crews import CAT, team  # noqa: E402,F401
from test_long_mission import make_app  # noqa: E402
from test_owners import ANN, BOB, listen, world  # noqa: E402,F401


def unread(world, user, tid) -> list[int]:
    """As their list of threads has it, and as the thread itself does."""
    listed = {t["id"]: t["unread"] for t in json.loads(world.ask(user, "GET", "/api/threads")[1])}
    return [listed[tid], json.loads(world.ask(user, "GET", f"/api/threads/{tid}")[1])["unread"]]


def says(world, tid, *texts):
    for text in texts:
        world.app.store.add_message(tid, "agent", text)


def heard(stream: str) -> list[tuple[str, dict]]:
    return [(kind, json.loads(data)["data"]) for kind, data in re.findall(r"event: (\S+)\ndata: (.*)", stream)]


def test_reading_a_thread_reads_it_for_oneself_alone(team):
    tid = team.a["tid"]
    says(team, tid, "one", "two")
    team.app.store.add_message(tid, "user", "not something to be told of")
    assert unread(team, ANN, tid) == unread(team, BOB, tid) == [2, 2]
    assert team.ask(ANN, "POST", f"/api/threads/{tid}/read")[0] == 200
    assert unread(team, ANN, tid) == [0, 0] and unread(team, BOB, tid) == [2, 2]
    says(team, tid, "three")
    assert unread(team, ANN, tid) == [1, 1] and unread(team, BOB, tid) == [3, 3]
    assert team.ask(CAT, "POST", f"/api/threads/{tid}/read")[0] == 404 and not team.app.db.val("SELECT 1 FROM thread_reads WHERE user_id='cat'")


def test_every_page_of_the_reader_follows_and_nobody_else_hears_of_it(team):
    tid, start = team.a["tid"], team.app.db.val("SELECT MAX(id) FROM events")

    def reading():
        says(team, tid, "news")
        team.app.store.mark_read(tid, "ann")
        team.app.store.mark_read(tid, "ann")            # nothing left to read, so nothing to say
    for user, times in ((ANN, 1), (BOB, 0)):
        for query in ("", f"thread_id={tid}"):
            said = heard(listen(team, user, query, reading))
            assert [d for kind, d in said if kind == "thread.read"] == [{"thread_id": tid}] * times, user
        missed = heard(listen(team, user, f"after={start}", lambda: None))          # a page that was away meanwhile
        assert bool([d for kind, d in missed if kind == "thread.read"]) == bool(times), user
    # What is kept of an event that goes to everybody says nothing of who has read what.
    kept = [r["data"] for r in team.app.db.all("SELECT data FROM events WHERE type='thread.updated' AND thread_id=?", tid)]
    assert kept and not [d for d in kept if "unread" in d]


def test_a_live_page_is_told_its_own_count(team):
    tid, start = team.a["tid"], team.app.db.val("SELECT MAX(id) FROM events")
    counts = lambda said: [d["thread"]["unread"] for kind, d in said if kind == "thread.updated"]  # noqa: E731
    says(team, tid, "one", "two")
    team.app.store.mark_read(tid, "ann")
    assert counts(heard(listen(team, ANN, "", lambda: says(team, tid, "three")))) == [1]
    assert counts(heard(listen(team, BOB, "", lambda: says(team, tid, "four")))) == [4]
    for user, now in ((ANN, 2), (BOB, 4)):              # what was missed is told as it is now, not as it was then
        assert set(counts(heard(listen(team, user, f"after={start}", lambda: None)))) == {now}
    new = heard(listen(team, BOB, "", lambda: team.app.store.create_thread("new", "ann", team.ns)))
    assert [d["thread"]["unread"] for kind, d in new if kind == "thread.created"] == [0]


def test_who_joins_starts_with_nothing_unread_and_who_leaves_takes_it_with_them(team):
    app, tid = team.app, team.a["tid"]
    kept = lambda: app.db.val("SELECT COUNT(*) FROM thread_reads WHERE user_id='cat'")  # noqa: E731
    says(team, tid, "one", "two")
    app.namespaces.set_member(team.ns, "cat")
    assert unread(team, CAT, tid) == [0, 0]
    says(team, tid, "three")
    later = app.store.create_thread("later", "ann", team.ns)["id"]
    says(team, later, "a thread that began when she was there")
    app.namespaces.set_member(team.ns, "cat", "manager")                   # another role is not another arrival
    assert unread(team, CAT, tid) == [1, 1] and unread(team, CAT, later) == [1, 1] and unread(team, BOB, tid) == [3, 3]
    own = app.store.create_thread("her own", "cat")["id"]
    says(team, own, "hello")
    for t in (tid, own):
        app.store.mark_read(t, "cat")
    assert kept() == 3 and app.db.val("SELECT COUNT(*) FROM events WHERE type='thread.read' AND owner_id='cat'") == 2
    app.namespaces.remove_member(team.ns, "cat")
    assert kept() == 1 and app.db.val("SELECT thread_id FROM events WHERE type='thread.read' AND owner_id='cat'") == own
    says(team, tid, "four")
    app.namespaces.set_member(team.ns, "cat")                              # back again
    assert unread(team, CAT, tid) == [0, 0]


def test_a_deleted_thread_leaves_nothing_of_who_read_it(team):
    says(team, team.a["tid"], "one")
    says(team, team.b["tid"], "one")
    for tid in (team.a["tid"], team.b["tid"]):
        for user in ("ann", "bob"):
            team.app.store.mark_read(tid, user)
    team.loop.run_until_complete(team.app.delete_thread(team.a["tid"]))
    left = lambda table, tid: team.app.db.val(f"SELECT COUNT(*) FROM {table} WHERE thread_id=?", tid)  # noqa: E731
    assert [left("thread_reads", c["tid"]) for c in (team.a, team.b)] == [0, 2]
    assert not team.app.db.val("SELECT COUNT(*) FROM events WHERE type='thread.read' AND thread_id=?", team.a["tid"])


def back_to_8(app, unread_of: dict[str, int]) -> None:
    """The database as version 8 had it: the thread knows how many of its messages are unread, for all alike."""
    app.db.conn.close()
    if app.db.seal:
        app.db.seal.ring.release()
    conn = sqlite3.connect(app.cfg.db_path, isolation_level=None)
    conn.execute("ALTER TABLE threads ADD COLUMN unread INTEGER NOT NULL DEFAULT 0")
    for tid, n in unread_of.items():
        conn.execute("UPDATE threads SET unread=? WHERE id=?", (n, tid))
    conn.execute("DROP TABLE thread_reads")
    conn.execute("PRAGMA user_version=8")
    conn.close()


@pytest.mark.sqlite_only
def test_what_was_unread_before_the_upgrade_still_is(tmp_path):
    app = make_app(tmp_path)
    app.store.add_user("ann", "Ann")
    ns = app.namespaces.create("ann", "Team")["id"]
    app.namespaces.set_member(ns, LOCAL)
    threads = {n: app.store.create_thread(str(n), LOCAL, ns if n == 1 else None)["id"] for n in range(4)}
    for tid in threads.values():
        for text in "abc":
            app.store.add_message(tid, "agent", text)
            app.store.add_message(tid, "user", text)
    empty = app.store.create_thread("nothing said")["id"]
    back_to_8(app, {tid: n for n, tid in threads.items()})
    app = App(app.cfg)
    assert version_of(app.db.conn) == VERSION and "unread" not in {r["name"] for r in app.db.conn.execute("PRAGMA main.table_info(threads)")}
    assert [app.store.unread_of(LOCAL, tid) for tid in (*threads.values(), empty)] == [0, 1, 2, 3, 0]
    assert app.store.unread_of("ann", threads[1]) == 1 and app.db.val("SELECT COUNT(*) FROM thread_reads WHERE user_id='ann'") == 1


def test_a_local_install_counts_as_it_did(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    for role, count in (("agent", 1), ("notice", 1), ("user", 1), ("agent", 2)):
        app.store.add_message(c["tid"], role, "x", c["lead"] if role == "agent" else None)
        assert app.store.unread_of(LOCAL, c["tid"]) == count
    app.store.mark_read(c["tid"], LOCAL)
    assert app.store.unread_of(LOCAL, c["tid"]) == 0
