"""Users and sessions of a shared Wardroom (sessions.py), with a clock that the test moves."""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.db import DB  # noqa: E402
from wardroom.sessions import (ABSOLUTE_SECONDS, IDLE_SECONDS, SESSIONS_SCHEMA, TOUCH_SECONDS, USERS_SCHEMA, Disabled,  # noqa: E402
                               SessionStore)

from helpers_oidc import Clock, database  # noqa: E402

ISSUER = "https://login.example"


@pytest.fixture
def store():
    conn = database()
    yield SessionStore(conn, Clock())
    conn.close()


def sessions(store):
    return store.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]


def test_only_the_hash_is_stored(store):
    user, sid = store.sign_in(ISSUER, "a")
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", sid) and sid not in "\n".join(store.conn.iterdump())
    assert store.check(sid) == user and sid != store.sign_in(ISSUER, "a")[1]
    handle = store.sessions_of(user.id)[0]["handle"]
    assert store.check(handle) is None and store.check(handle[:43]) is None, "what is stored cannot be used to get in"


@pytest.mark.parametrize("sid", ["", "x", "A" * 43, "A" * 44, "é" * 43, "\ud800" * 43, "' OR 1=1 --", "A" * 42 + "\n", "A" * 100_000])
def test_what_is_not_a_session(store, sid):
    store.sign_in(ISSUER, "a")
    assert store.check(sid) is None and store.revoke(sid) is False


def test_eight_idle_hours_end_a_session(store):
    _, sid = store.sign_in(ISSUER, "a")
    store.clock.now += IDLE_SECONDS - 1
    assert store.check(sid)
    store.clock.now += IDLE_SECONDS - 1
    assert store.check(sid), "use puts the end off"
    store.clock.now += IDLE_SECONDS
    assert store.check(sid) is None and sessions(store) == 0


def test_a_day_ends_a_session_however_much_it_is_used(store):
    _, sid = store.sign_in(ISSUER, "a")
    for _ in range(ABSOLUTE_SECONDS // 3600 - 1):
        store.clock.now += 3600
        assert store.check(sid)
    store.clock.now += 3599
    assert store.check(sid)
    store.clock.now += 1
    assert store.check(sid) is None and sessions(store) == 0


def test_a_forgotten_tab_does_not_keep_a_session(store):
    _, sid = store.sign_in(ISSUER, "a")
    for _ in range(7):
        store.clock.now += 3600
        assert store.check(sid, touch=False)
    store.clock.now += 3600
    assert store.check(sid, touch=False) is None


def test_use_is_not_written_down_on_every_request(store):
    user, sid = store.sign_in(ISSUER, "a")
    before = store.conn.total_changes
    for _ in range(TOUCH_SECONDS - 1):
        store.clock.now += 1
        assert store.check(sid)
    assert store.conn.total_changes == before
    store.clock.now += 1
    store.check(sid)
    assert store.conn.total_changes == before + 2           # the session and the user
    assert store.user(user.id).last_seen_at > user.last_seen_at


def test_revoking(store):
    user, one = store.sign_in(ISSUER, "a")
    _, two = store.sign_in(ISSUER, "a")
    other, theirs = store.sign_in(ISSUER, "b")
    assert store.revoke(one) is True and store.check(one) is None and store.check(two)
    handle = store.sessions_of(other.id)[0]["handle"]
    assert store.revoke_listed(user.id, handle) is False and store.check(theirs), "not somebody else's"
    _, three = store.sign_in(ISSUER, "a")
    assert store.revoke_all(user.id) == 2 and store.check(two) is None and store.check(three) is None and store.check(theirs)
    assert store.revoke_listed(other.id, handle) is True and store.check(theirs) is None


def test_a_disabled_user(store):
    user, sid = store.sign_in(ISSUER, "a", name="A")
    store.conn.execute("UPDATE users SET status='disabled'")        # even when it was not set_status that did it
    assert store.check(sid) is None
    with pytest.raises(Disabled):
        store.sign_in(ISSUER, "a", name="B", replaces=sid)
    assert store.user(user.id).name == "A" and sessions(store) == 1
    store.set_status(user.id, "disabled")
    store.set_status(user.id, "active")
    assert store.check(sid) is None and sessions(store) == 0
    with pytest.raises(sqlite3.IntegrityError):
        store.set_status(user.id, "Disabled")


def test_who_a_user_is(store):
    a, _ = store.sign_in(ISSUER, "a", email="x@example.com")
    b, _ = store.sign_in(ISSUER, "b", email="x@example.com")
    c, _ = store.sign_in("https://other.example", "a", email="x@example.com")
    upper, _ = store.sign_in(ISSUER, "A")
    again, _ = store.sign_in(ISSUER, "a", email="y@example.com", email_verified=True, role="admin")
    assert len({a.id, b.id, c.id, upper.id}) == 4 and again.id == a.id
    assert (again.email, again.email_verified, again.role, again.created_at) == ("y@example.com", True, "admin", a.created_at)


def test_ended_sessions_are_cleared_away_at_the_next_sign_in(store):
    store.sign_in(ISSUER, "a")
    store.clock.now += IDLE_SECONDS
    store.sign_in(ISSUER, "b")
    assert sessions(store) == 1


def test_in_the_main_database_and_inside_its_transactions(tmp_path):
    """The statements go through db.py's own splitting, rows come as sqlite3.Row, and a caller's rollback takes all of it back."""
    db = DB(tmp_path / "w.db")
    statement = ""
    for line in (USERS_SCHEMA + SESSIONS_SCHEMA).splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.conn.execute(statement)
            statement = ""
    assert not statement.strip()
    store = SessionStore(db.conn, Clock())
    with pytest.raises(KeyError):
        with db.tx():
            user, sid = store.sign_in(ISSUER, "a")
            assert store.check(sid) == user
            store.set_status(user.id, "disabled")
            with pytest.raises(Disabled):
                store.sign_in(ISSUER, "a")
            raise KeyError
    assert db.val("SELECT COUNT(*) FROM users") == 0 and not db.conn.in_transaction
    user, sid = store.sign_in(ISSUER, "a")
    assert store.check(sid) == user
    db.conn.close()


def test_a_connection_that_does_not_commit_is_refused():
    conn = sqlite3.connect(":memory:")
    with pytest.raises(ValueError):
        SessionStore(conn)
    conn.close()
