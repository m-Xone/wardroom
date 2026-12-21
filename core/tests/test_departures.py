"""People who left (departures.py): what is destroyed, when, and above all when not. The days pass by a clock the tests move."""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import departures, sealing  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.crypto import KeysDestroyed, KeyStore  # noqa: E402
from wardroom.db import DB, LOCAL, Conflict, NotFound  # noqa: E402
from wardroom.departures import DAY, stamp, when  # noqa: E402

from helpers_crypto import CountingKMS  # noqa: E402
from helpers_lineage import crew  # noqa: E402
from helpers_oidc import sync  # noqa: E402
from test_owners import MARK, records  # noqa: E402
from test_sealing import cfg_at, close, raw  # noqa: E402
from test_shared import BOB, ROOT, Browser, install, me  # noqa: E402

KEEPS = {"users", "usage_daily", "members", "threads", "agents", "events", "transcript"}      # where the name of somebody who left may still be


class Office:
    """An install that people share, with a clock."""

    def __init__(self, tmp_path):
        self.tmp, self.time = tmp_path, time.time()
        self.app = self.open()

    def open(self) -> App:
        self.app = App(cfg_at(self.tmp))
        self.app.store.shared = True                          # as with WARDROOM_OIDC_ISSUER
        self.people = self.app.care.people
        self.people.clock, self.people.uptime = lambda: self.time, lambda: self.people.began + 1e6
        return self.app

    def look(self) -> None:
        asyncio.run(self.people.look())

    def days(self, count: float) -> None:
        """They pass one by one, with the service there."""
        while count > 0:
            self.time += min(1, count) * DAY
            count -= 1
            self.look()

    def row(self, user: str) -> dict:
        return self.app.db.one("SELECT * FROM main.users WHERE id=?", user)

    def there(self, user: str) -> bool:
        """Whether it can all still be read."""
        db, store = self.app.db, self.app.db.seal.ring.store
        if store.user(user)["state"] == "destroyed":
            return False
        assert db.val("SELECT COUNT(*) FROM memory WHERE namespace_id=?", user) and MARK[user] in db.val("SELECT title FROM threads WHERE namespace_id=?", user)
        assert (self.app.cfg.workspace(db.val("SELECT id FROM threads WHERE namespace_id=?", user)) / "f.txt").exists()
        return True


@pytest.fixture
def office(tmp_path):
    made = Office(tmp_path)
    for user in ("ann", "bob"):
        records(made.app, user)
        made.app.db.run("DELETE FROM legal_holds")
        made.app.db.run("DELETE FROM sessions")
        made.app.db.run("UPDATE sandboxes SET status='destroyed'")
    made.look()
    yield made
    close(made.app)


def files(office):
    return {name: office.tmp / "home" / name for name in ("wardroom.db", "keys/keys.db")}


def copy(office, *names) -> dict:
    office.app.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    return {name: shutil.copy(files(office)[name], office.tmp / f"{time.time_ns()}.copy") for name in names or files(office)}


def put_back(office, copies: dict) -> None:
    close(office.app)
    for name, path in copies.items():
        shutil.copy(path, files(office)[name])
    office.open()


# ------------------------------------------------------------------ the whole of it
def test_ninety_days_after_they_left(office, caplog):
    caplog.set_level(logging.INFO)
    app, db = office.app, office.app.db
    space = app.namespaces.create("bob", "Team")["id"]
    app.namespaces.set_member(space, "ann")
    shared = app.store.create_thread("what we did", "ann", space)["id"]
    message = app.store.add_message(shared, "user", "hers, for all of us")["id"]
    threads = [r["id"] for r in db.all("SELECT id FROM threads WHERE namespace_id='ann'")]
    bobs = {t: r for t, r in raw(app.cfg.db_path).items() if t in ("memory", "transcript", "tasks", "requests", "goals")}
    app.set_user_status("ann", "disabled")
    assert when(office.row("ann")["data_until"]) == pytest.approx(office.time + 90 * DAY, abs=1)
    office.days(45)
    app.set_user_status("ann", "disabled")                             # once more changes nothing
    office.days(44.9)
    assert office.there("ann") and [p["id"] for p in office.people.soon()] == ["ann"]
    office.days(0.2)
    assert not office.there("ann") and office.there("bob")
    assert app.store.message_row(message)["content"] == "hers, for all of us" and app.store.thread_obj(shared)["owner"] == {"id": "ann", "name": MARK["ann"], "left": True}
    held = {t for t, rows in raw(app.cfg.db_path).items() for r in rows if "ann" in map(str, r.values()) or set(threads) & set(map(str, r.values()))}
    assert held <= KEEPS and [r["namespace_id"] for r in db.all("SELECT namespace_id FROM members WHERE user_id='ann'")] == [space]
    for table, rows in bobs.items():
        assert [r for r in raw(app.cfg.db_path)[table] if r in rows and "bob" in json.dumps(r)] == [r for r in rows if "bob" in json.dumps(r)]
    assert not any((app.cfg.threads_dir / t).exists() for t in threads) and (app.cfg.threads_dir / db.val("SELECT id FROM threads WHERE namespace_id='bob'")).exists()
    assert "the private data of ann, who left, was destroyed: its key, 1 threads" in caplog.text and not any(w in caplog.text for w in MARK.values())
    office.look()
    assert db.get_setting(departures.REMAINS) == {"folders": [], "sandboxes": []}
    put_back(office, {})                                               # and the service starts as ever
    assert office.there("bob") and office.people.about("ann")["data_destroyed_at"] and office.people.about("ann")["data_until"] is None


def test_enabling_somebody_cancels_it(office):
    office.app.set_user_status("ann", "disabled")
    office.days(89)
    assert office.app.set_user_status("ann", "active") and office.row("ann")["data_until"] is None
    office.days(100)
    assert office.there("ann")
    office.app.set_user_status("ann", "disabled")                      # it begins from the start
    office.days(89)
    assert office.there("ann")
    office.days(2)
    assert not office.there("ann")


def test_a_hold_keeps_it_for_as_long_as_it_is_there(office):
    people = office.people
    office.app.set_user_status("ann", "disabled")
    with pytest.raises(ValueError):
        people.hold("ann", "bob", "  ")
    people.hold("ann", "bob", "zebrafinch v. heron")
    stored = office.app.db.conn.execute("SELECT * FROM main.legal_holds").fetchone()
    assert stored["reason"].startswith("wr-enc:") and stored["set_by"] == "bob"
    assert people.about("ann")["hold"] == {"by": {"id": "bob", "name": MARK["bob"]}, "at": stamp(office.time), "reason": "zebrafinch v. heron"}
    office.days(200)
    assert office.there("ann") and people.soon() == []
    people.release("ann", "bob")
    with pytest.raises(NotFound):
        people.release("ann", "bob")
    office.days(6)                                                     # long past the date, and there is still a week to think again
    assert office.there("ann")
    office.days(2)
    assert not office.there("ann")
    with pytest.raises(Conflict):
        people.hold("ann", "bob", "too late")


def test_a_hold_does_not_depend_on_the_key_service(tmp_path, monkeypatch):
    kms = CountingKMS()
    monkeypatch.setattr(sealing.Encryption, "kms", lambda self, home: kms)
    office = Office(tmp_path)
    records(office.app, "ann")
    office.app.db.run("DELETE FROM legal_holds")
    office.app.set_user_status("ann", "disabled")
    office.app.db.seal.ring.evict("ann")
    kms.refuse_context = "user:ann"
    office.people.hold("ann", "bob", "why")
    assert office.people.held("ann") and office.people.about("ann")["hold"]["reason"] is None
    close(office.app)


# ------------------------------------------------------------------ when not
def due(office) -> None:
    office.app.set_user_status("ann", "disabled")
    office.days(89.5)
    office.time += DAY


def sql(text, *params):
    return lambda office: office.app.db.conn.execute(text, params)


BLOCKS = {
    "active": sql("UPDATE main.users SET status='active' WHERE id='ann'"),
    "set aside": sql("UPDATE main.users SET status='aside' WHERE id='ann'"),
    "held here": sql("INSERT INTO main.legal_holds VALUES ('ann', 'bob', 'x', 'not encrypted, so it cannot be read')"),
    "held in the key store": lambda o: o.people.store.set_fact("hold:ann", "x", instead_of=None),
    "the holds cannot be read": sql("DROP TABLE main.legal_holds"),
    "no date": sql("UPDATE main.users SET data_until='' WHERE id='ann'"),
    "a date that is none": sql("UPDATE main.users SET data_until='0000' WHERE id='ann'"),
    "a date in the future": sql("UPDATE main.users SET disabled_at='2990-01-01T00:00:00.000Z' WHERE id='ann'"),
    "less than 90 days": lambda o: o.app.db.conn.execute("UPDATE main.users SET disabled_at=? WHERE id='ann'", (stamp(o.time - 50 * DAY),)),
    "another date in the key store": lambda o: o.people._set_fact("leaving:ann", stamp(o.time - DAY)),
    "no date in the key store": lambda o: o.people.store.drop_fact("leaving:ann"),
    "just started": lambda o: setattr(o.people, "uptime", lambda: o.people.began + 60),
    "signed in": sql("INSERT INTO main.sessions VALUES ('h', 'ann', 1.0, 1.0)"),
    "somebody else is in it": sql("INSERT INTO main.members VALUES ('bob', 'ann', 'member', 'x')"),
    "it is shared": sql("UPDATE main.namespaces SET kind='shared' WHERE id='ann'"),
    "somebody else's thread is in it": sql("UPDATE main.threads SET owner_id='bob' WHERE namespace_id='ann'"),
    "a local install": lambda o: setattr(o.app.store, "shared", False),
}


@pytest.mark.parametrize("what", BLOCKS)
def test_nothing_is_destroyed_if_anything_is_unclear(office, what, caplog):
    due(office)
    BLOCKS[what](office)
    asyncio.run(office.app.care.round())                               # as the service does it
    assert office.app.db.seal.ring.store.user("ann")["state"] == "active"
    try:                                                               # and the last look on its own, without what comes before
        asyncio.run(office.people._destroy("ann", office.time))
    except sqlite3.Error:
        assert what == "the holds cannot be read"
    assert office.app.db.seal.ring.store.user("ann")["state"] == "active"
    assert office.app.db.conn.execute("SELECT COUNT(*) FROM main.threads WHERE namespace_id='ann'").fetchone()[0] == 1


@pytest.mark.parametrize("what", [w for w in BLOCKS if w not in ("active", "a local install")])
def test_the_last_look_alone_is_enough(office, what):
    """Whatever comes before it. (`just started` and the like are not mended by the count that a round begins with.)"""
    due(office)
    BLOCKS[what](office)
    if what == "the holds cannot be read":
        with pytest.raises(sqlite3.Error):
            office.people._why_not("ann", office.time)
    else:
        assert office.people._why_not("ann", office.time)


def test_without_any_of_that_it_is(office):
    """Or the two tests above would say nothing."""
    due(office)
    assert office.people._why_not("ann", office.time) is None
    office.look()
    assert not office.there("ann")


def test_the_user_of_a_former_local_install_is_never_somebody_who_left(office):
    db = office.app.db
    db.run("UPDATE users SET status='disabled' WHERE id=?", LOCAL)     # as on every start of a shared install
    office.days(200)
    assert office.row(LOCAL)["data_until"] is None and office.people._why_not(LOCAL, office.time)
    with pytest.raises(NotFound):
        office.people.hold(LOCAL, "bob", "x")


@pytest.mark.parametrize("act", ["enable", "hold"])
def test_changing_ones_mind_at_the_last_moment(office, act):
    """While the agents of the namespace are being stopped, which is the only time anything else can happen."""
    due(office)
    app, agent = office.app, office.app.db.val("SELECT a.id FROM agents a JOIN threads t ON t.id=a.thread_id WHERE t.namespace_id='ann'")

    async def go():
        async def turn():
            try:
                await asyncio.sleep(60)
            finally:
                app.set_user_status("ann", "active") if act == "enable" else office.people.hold("ann", "bob", "wait")
                app.runtime.turns.pop(agent)
        app.runtime.turns[agent] = asyncio.create_task(turn())
        await asyncio.sleep(0)
        await office.people.look()
    asyncio.run(go())
    assert office.there("ann")


def test_a_clock_that_jumps(office):
    office.app.set_user_status("ann", "disabled")
    office.days(10)
    until = when(office.row("ann")["data_until"])
    office.time += 300 * DAY                                           # it is wrong now
    office.look()
    assert office.there("ann") and when(office.row("ann")["data_until"]) == pytest.approx(until + 300 * DAY, abs=1)
    office.days(3)
    office.time -= 300 * DAY                                           # and right again
    office.look()
    assert office.there("ann") and when(office.row("ann")["data_until"]) == pytest.approx(office.time + 90 * DAY, abs=1)
    office.days(80)
    assert office.there("ann")
    office.days(11)
    assert not office.there("ann")


def test_a_clock_that_jumps_between_two_looks_at_it(office):
    due(office)
    times = iter([office.time, office.time + 9 * DAY])
    office.people.clock = lambda: next(times, office.time + 9 * DAY)
    office.look()
    assert office.there("ann")


# ------------------------------------------------------------------ older copies of the files
def test_an_older_database_does_not_know_that_somebody_is_back(office):
    office.app.set_user_status("ann", "disabled")
    office.days(89)
    older = copy(office, "wardroom.db")
    office.app.set_user_status("ann", "active")
    office.time += 1.5 * DAY                                           # short enough not to look like lost time
    put_back(office, older)
    assert office.row("ann")["status"] == "disabled"
    office.look()
    assert office.there("ann")
    office.days(80)                                                    # an administrator has all this time to notice
    assert office.there("ann")


def test_an_older_database_does_not_know_of_a_hold(office):
    office.app.set_user_status("ann", "disabled")
    office.days(89)
    older = copy(office, "wardroom.db")
    office.people.hold("ann", "bob", "case 1")
    office.time += 1.5 * DAY
    put_back(office, older)
    office.days(30)
    assert office.there("ann") and office.people.about("ann")["hold"] == {"by": None, "at": office.people.store.fact("hold:ann"), "reason": None}
    office.people.release("ann", "bob")
    office.days(8)
    assert not office.there("ann")


def test_an_older_key_store_does_not_know_of_a_hold_either(office):
    office.app.set_user_status("ann", "disabled")
    older = copy(office, "keys/keys.db")
    office.people.hold("ann", "bob", "case 1")
    put_back(office, older)
    office.look()
    assert office.people.store.fact("hold:ann")                        # it is told again
    office.days(100)
    assert office.there("ann")


def test_a_backup_of_both_from_long_ago(office):
    office.app.set_user_status("ann", "disabled")
    office.days(89)
    older = copy(office)
    office.app.set_user_status("ann", "active")
    office.time += 40 * DAY
    put_back(office, older)
    office.look()
    assert office.there("ann") and when(office.row("ann")["data_until"]) >= office.time + 7 * DAY - 1


def test_an_older_database_does_not_bring_back_what_was_destroyed(office):
    active = copy(office, "wardroom.db")
    due(office)
    office.look()
    assert not office.there("ann")
    threads = [r["id"] for r in raw(Path(active["wardroom.db"]))["threads"] if r["namespace_id"] == "ann"]
    (office.app.cfg.threads_dir / threads[0]).mkdir()                  # from the same backup
    put_back(office, active)                                           # which starts, and does not take it for keys that were lost
    assert office.row("ann")["status"] == "disabled" and office.row("ann")["data_destroyed_at"]
    assert not [r for r in raw(office.app.cfg.db_path)["threads"] if r["namespace_id"] == "ann"] and office.there("bob")
    office.look()
    assert not (office.app.cfg.threads_dir / threads[0]).exists()


def test_an_older_key_store_does_not_bring_the_key_back(office):
    due(office)
    older = copy(office, "keys/keys.db")
    office.look()
    put_back(office, older)
    assert office.people.store.user("ann")["state"] == "active"
    office.look()
    assert not office.there("ann")


# ------------------------------------------------------------------ cut off
@pytest.mark.parametrize("again", ["the next round", "the next start"])
@pytest.mark.parametrize("statement", range(0, 24, 3))
def test_cut_off_after_the_key_is_gone(office, monkeypatch, statement, again):
    due(office)
    real = departures.clear

    class Dies:
        def __init__(self, conn):
            self.conn, self.left = conn, statement

        def execute(self, *args):
            self.left -= 1
            if self.left < 0:
                raise KeyboardInterrupt
            return self.conn.execute(*args)
    monkeypatch.setattr(departures, "clear", lambda conn, user: real(Dies(conn), user))
    with pytest.raises(KeyboardInterrupt):
        office.look()
    monkeypatch.undo()
    assert office.people.store.user("ann")["state"] == "destroyed"
    assert office.app.db.conn.execute("SELECT COUNT(*) FROM main.threads WHERE namespace_id='ann'").fetchone()[0] == 1       # all of it or nothing
    if again == "the next start":
        put_back(office, {})
        assert not office.app.db.conn.execute("SELECT COUNT(*) FROM main.threads WHERE namespace_id='ann'").fetchone()[0]
    office.look()
    assert not (office.app.db.conn.execute("SELECT COUNT(*) FROM main.threads WHERE namespace_id='ann'").fetchone()[0])
    assert office.row("ann")["data_destroyed_at"] and office.app.db.get_setting(departures.REMAINS) == {"folders": [], "sandboxes": []} and office.there("bob")


def test_files_and_sandboxes_that_cannot_be_removed_yet_are_not_forgotten(office, monkeypatch, caplog):
    app = office.app
    app.db.run("UPDATE sandboxes SET status='stopped', mode='container' WHERE id='sb_ann'")
    tid = app.db.val("SELECT id FROM threads WHERE namespace_id='ann'")
    due(office)
    monkeypatch.setattr(departures.shutil, "rmtree", lambda *a, **k: None)
    office.look()                                                      # there is no docker here, so that fails as well
    office.time += 60
    office.look()
    assert not office.there("ann") and (app.cfg.threads_dir / tid).exists()
    assert caplog.text.count("could not be removed") == 1 and caplog.text.count("could not be deleted altogether") == 1
    monkeypatch.undo()
    removed = []

    async def remove(row):
        removed.append(row["container"])
        return True
    put_back(office, {})
    office.app.sandboxes.remove_left = remove
    office.look()
    assert removed == [MARK["ann"]] and not (app.cfg.threads_dir / tid).exists()


@pytest.mark.parametrize("bad", ["", ".", "..", "../x", "a/b"])
def test_only_folders_of_threads_are_deleted(office, bad):
    office.app.db.set_setting(departures.REMAINS, {"folders": [bad], "sandboxes": []})
    office.look()
    assert office.there("ann") and office.app.cfg.threads_dir.exists() and office.app.cfg.db_path.exists()


def test_a_folder_that_a_thread_has_is_not_deleted(office):
    tid = office.app.db.val("SELECT id FROM threads WHERE namespace_id='bob'")
    office.app.db.set_setting(departures.REMAINS, {"folders": [tid], "sandboxes": []})
    office.look()
    assert office.there("bob")


def test_another_process_that_enables_them(office):
    """One of the two is first, and the other finds out."""
    due(office)
    other = App(cfg_at(office.tmp))
    other.store.shared = True
    office.look()
    assert not office.there("ann") and other.set_user_status("ann", "active") is False
    assert office.row("ann")["status"] == "disabled"
    with pytest.raises(KeysDestroyed):
        other.db.seal._open(("ann", "personal", ""))
    other.db.conn.close()
    other.db.seal.ring.release()


def test_disabling_works_though_the_key_store_does_not(office, monkeypatch):
    def full(*a, **k):
        raise sqlite3.OperationalError("disk full")
    monkeypatch.setattr(KeyStore, "set_fact", full)
    office.app.set_user_status("ann", "disabled")
    assert office.row("ann")["status"] == "disabled"
    monkeypatch.undo()
    office.time += DAY
    office.look()
    assert when(office.row("ann")["data_until"]) == pytest.approx(office.time + 90 * DAY, abs=1)


# ------------------------------------------------------------------ the upgrade
def test_an_upgrade_begins_to_count(tmp_path):
    office = Office(tmp_path)
    for user in ("ann", "bob"):
        office.app.store.add_user(user, user)
    office.app.db.run("UPDATE users SET status='disabled' WHERE id IN ('ann', ?)", LOCAL)
    close(office.app)
    path = office.app.cfg.db_path
    with sqlite3.connect(path) as conn:
        for column in ("disabled_at", "data_until", "data_destroyed_at"):
            conn.execute(f"ALTER TABLE users DROP COLUMN {column}")
        conn.execute("DROP TABLE legal_holds")
        conn.execute("PRAGMA user_version=8")
    conn.close()
    db = DB(path)
    rows = {r["id"]: r for r in map(dict, db.conn.execute("SELECT * FROM users"))}
    assert when(rows["ann"]["data_until"]) == pytest.approx(time.time() + 90 * DAY, abs=60) and when(rows["ann"]["disabled_at"]) == pytest.approx(time.time(), abs=60)
    assert rows["bob"]["data_until"] is None and rows[LOCAL]["data_until"] is None
    assert db.conn.execute("SELECT COUNT(*) FROM legal_holds").fetchone()[0] == 0
    db.conn.close()
    assert len(list((path.parent / "backups").glob("wardroom-v8-*"))) == 1
    office.open()
    office.days(89)
    assert office.people.store.user("ann")["state"] == "active"
    office.days(2)
    assert office.people.store.user("ann")["state"] == "destroyed"
    close(office.app)


# ------------------------------------------------------------------ through the API
@sync
async def test_what_administrators_see_and_do(tmp_path, monkeypatch):
    monkeypatch.setenv("WARDROOM_ENCRYPTION", "file")
    async with install(tmp_path) as it:
        bob, root = await it.sign_in(BOB), await it.sign_in(ROOT)
        him, boss = (await me(bob))["id"], (await me(root))["id"]
        await bob.change("POST", "/api/threads", {"title": "private"})
        path, people = f"/api/people/{him}", it.core.care.people
        for method, end, body in (("PUT", "/hold", {"reason": "x"}), ("DELETE", "/hold", None)):
            assert (await bob.change(method, path + end, body))[0] == 403
        said = (await root.change("PATCH", path, {"status": "disabled"}))[1]
        assert when(said["data_until"]) == pytest.approx(time.time() + 90 * DAY, abs=60) and said["hold"] is None
        assert (await root.change("PUT", path + "/hold", {}))[0] == 400
        assert (await root.change("PUT", "/api/people/usr_none/hold", {"reason": "x"}))[0] == 404
        status, said = await root.change("PUT", path + "/hold", {"reason": "case 7"})
        assert status == 200 and said["hold"]["by"] == {"id": boss, "name": "Root"} and said["hold"]["reason"] == "case 7" and when(said["hold"]["at"])
        status, said = await root.change("DELETE", path + "/hold")
        assert status == 200 and said["hold"] is None and (await root.change("DELETE", path + "/hold"))[0] == 404
        assert "leaving" not in [i["kind"] for i in (await root.get("/api/attention"))[1]["items"]]
        # The days pass.
        t = [time.time()]
        people.clock, people.uptime = lambda: t[0], lambda: people.began + 1e6
        for _ in range(85):
            t[0] += DAY
            await people.look()
        items = [i for i in (await root.get("/api/attention"))[1]["items"] if i["kind"] == "leaving"]
        assert len(items) == 1 and "Bob" in items[0]["detail"]
        for _ in range(6):
            t[0] += DAY
            await people.look()
        mine = next(p for p in (await root.get("/api/people"))[1] if p["id"] == him)
        assert mine["data_destroyed_at"] and mine["data_until"] is None and mine["status"] == "disabled"
        assert (await root.change("PUT", path + "/hold", {"reason": "x"}))[0] == 409
        browser = Browser(it.api)                                      # still out
        it.fake.person = BOB
        _, head, _ = await browser.ask("GET", "/auth/sign-in")
        assert (await browser.ask("GET", "/auth/callback?" + it.fake.authorize(head["location"])))[0] == 403
        assert (await root.change("PATCH", path, {"status": "active"}))[0] == 200
        assert [p["name"] for p in (await root.get("/api/people"))[1]] == ["Root"]
        again = await it.sign_in(BOB)                                  # with a new account, and everything works
        assert (await me(again))["id"] != him and (await again.change("POST", "/api/threads", {"title": "anew"}))[0] == 200
        assert [x["title"] for x in (await again.get("/api/threads"))[1]] == ["anew"]


def test_a_backup_brings_it_back_and_leaves_time_to_keep_it(office):
    """Of everything, from just before: what SHARED.md says to do about a mistake."""
    due(office)
    office.app.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    shutil.copytree(office.tmp / "home", office.tmp / "backup")
    office.look()
    assert not office.there("ann")
    close(office.app)
    shutil.rmtree(office.tmp / "home")
    shutil.copytree(office.tmp / "backup", office.tmp / "home")
    office.open()
    office.people.uptime = lambda: office.people.began + 1800
    office.look()
    assert office.there("ann")
    office.people.hold("ann", "bob", "that was a mistake")
    office.days(10)
    assert office.there("ann")


def test_a_namespace_with_a_crew_at_rest(office, monkeypatch):
    """One that the engine leaves out, because something in it is damaged. Its hold is seen all the same."""
    crew(office.app, tid=office.app.store.create_thread("t", "ann")["id"])
    office.app.set_user_status("ann", "disabled")
    office.people.hold("ann", "bob", "x")
    office.app.db.seal.broken = {"namespace": {"ann"}}
    office.app.db.shadow()
    assert office.app.db.seal.left_out("legal_holds") == "1" and office.people.about("ann")["hold"]["reason"] == "x"
    monkeypatch.setattr(sealing, "NEVER_LEFT_OUT", ())                 # and it would be seen even so
    office.app.db.shadow()
    office.people.store.drop_fact("hold:ann")
    assert office.people.held("ann")
    office.days(100)
    assert office.people.store.user("ann")["state"] == "active"
    office.people.release("ann", "bob")
    office.days(8)
    assert office.people.store.user("ann")["state"] == "destroyed"
