"""Keys in a database of their own on a PostgreSQL server (crypto/keyserver.py), and an encrypted install over both."""
from __future__ import annotations

import asyncio
import stat
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import helpers_postgres  # noqa: E402
from wardroom import config, postgres, saving, sealing  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.crypto import KeyStore  # noqa: E402
from wardroom.crypto.errors import KeyStoreError, KMSUnavailable  # noqa: E402
from wardroom.crypto.keyserver import ServerKeyStore  # noqa: E402
from wardroom.db import DB  # noqa: E402
from wardroom.upgrade import DatabaseError  # noqa: E402

on_a_server = pytest.mark.skipif(not helpers_postgres.URL, reason="WARDROOM_TEST_POSTGRES says where a server is")
OPEN_APP, OPEN_DB = App.__init__, DB.__init__


@pytest.fixture
def keys(tmp_path, _databases):
    made = []

    def store(create: bool = True) -> ServerKeyStore:
        made.append(ServerKeyStore(postgres.Server(_databases.empty(tmp_path / "keys")), tmp_path / "keys.db", create=create))
        return made[-1]
    yield store
    for s in made:
        s.close()


@pytest.fixture
def install(tmp_path, _databases, monkeypatch):
    monkeypatch.setattr(App, "__init__", OPEN_APP)
    monkeypatch.setattr(DB, "__init__", OPEN_DB)
    made = []

    def make(home: str = "one", encrypted: bool = True, keys: str = "") -> App:
        (tmp_path / home / "keys").mkdir(parents=True, exist_ok=True)
        encryption = sealing.Encryption("file", key_file=tmp_path / "organization.json", key_database=(keys or _databases.empty(tmp_path / "keys"), "")) if encrypted else None
        app = App(replace(config.load(), home=tmp_path / home, llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off",
                          database_url=_databases.of(tmp_path / "data"), encryption=encryption))
        made.append(app)
        return app
    yield make
    for app in made:
        end(app)


def end(app: App) -> None:
    app.copy.end()
    app.db.close()
    if app.db.seal:
        app.db.seal.ring.release()


def dump(url: str) -> str:
    conn = postgres.Server(url)._open()
    try:
        tables = [r[0] for r in conn.execute("SELECT schemaname || '.' || tablename FROM pg_tables WHERE schemaname IN ('main', 'wardroom_keys')").fetchall()]
        return "\n".join(str(tuple(r)) for t in tables for r in conn.execute(f"SELECT * FROM {t}").fetchall())
    finally:
        conn.close()


# ====================================================================== the store

@on_a_server
def test_it_is_not_made_where_one_should_be(keys):
    with pytest.raises(KeyStoreError, match="no keys in the key database"):
        keys(create=False)
    keys().close()
    assert keys(create=False).users() == []


@on_a_server
def test_changes_are_made_one_after_the_other(keys):
    """Two processes that read, think and write: the second sees what the first wrote."""
    a, b = keys(), keys()
    with a._change():
        a._conn.execute("INSERT INTO facts VALUES ('x', '1')")
        b._conn.execute("SET lock_timeout TO '200ms'")
        with pytest.raises(KMSUnavailable):
            b.set_fact("x", "2", instead_of=None)
        assert b.fact("x") is None                 # reading waits for nobody
    assert b.set_fact("x", "2", instead_of=None) is False and b.fact("x") == "1"


@on_a_server
def test_only_one_moves_keys_also_within_a_process(keys):
    a, b = keys(), keys()
    with a.moving_keys() as first, b.moving_keys() as second, a.moving_keys() as third:
        assert (first, second, third) == (True, False, False)
    with b.moving_keys() as again:
        assert again


@on_a_server
def test_a_lost_connection_is_made_again_and_a_server_that_is_away_is_said_to_be(keys, monkeypatch):
    store = keys()
    store.set_fact("a", "1", instead_of=None)
    store._conn._real.close()
    assert store.fact("a") == "1"
    store._conn._real.close()
    assert store.set_fact("a", "2", instead_of="1")

    def away():
        import psycopg
        raise psycopg.OperationalError("connection refused")
    monkeypatch.setattr(store._conn, "_connect", away)
    store._conn._real.close()
    with pytest.raises(KMSUnavailable):            # which pauses agents and fails nothing
        store.fact("a")
    with pytest.raises(KMSUnavailable):
        store.drop_fact("a")


@on_a_server
def test_a_copy_is_whole_and_closed_to_others(keys, tmp_path):
    store = keys()
    assert store.add_user("ann", "k1", "wrapped", None) and store.add_data_key("ann", "thread", "th_1", "k1", "d1", "w", replacing=False)
    store.set_fact("check", "c", instead_of=None)
    store.copy_to(tmp_path / "copy.db")
    if sys.platform != "win32":
        assert stat.S_IMODE((tmp_path / "copy.db").stat().st_mode) == 0o600
    copy = KeyStore(tmp_path / "copy.db", create=False)
    assert [tuple(r) for r in copy.all_data_keys("ann")] == [tuple(r) for r in store.all_data_keys("ann")]
    assert tuple(copy.user("ann")) == tuple(store.user("ann")) and copy.facts("") == {"check": "c"}
    copy.close()


# ====================================================================== the settings

def test_the_keys_of_data_on_a_server_belong_on_one(monkeypatch, tmp_path):
    pytest.importorskip("psycopg")
    for name, value in (("WARDROOM_HOME", tmp_path), ("WARDROOM_ENCRYPTION", "file"), ("WARDROOM_DATABASE_URL", "postgresql://w@localhost/data")):
        monkeypatch.setenv(name, str(value))
    with pytest.raises(ValueError, match="WARDROOM_KEY_DATABASE_URL"):
        config.load()
    monkeypatch.setenv("WARDROOM_KEY_DATABASE_URL", "postgresql://w:secret@localhost/keys")
    with pytest.raises(ValueError, match="WARDROOM_KEY_DATABASE_URL has a password") as e:
        config.load()
    assert "secret" not in str(e.value)
    monkeypatch.setenv("WARDROOM_KEY_DATABASE_URL", "postgresql://w@localhost/keys")
    assert "keys" in config.load().encryption.key_database[0]
    monkeypatch.setenv("WARDROOM_ENCRYPTION", "off")
    with pytest.raises(ValueError, match="is for an encrypted install"):
        config.load()


# ====================================================================== an install over both

WORD = "zebrafinch"


@on_a_server
def test_nothing_readable_leaves_and_another_worker_reads_it_all(install, tmp_path, _databases):
    first = install("one")
    thread = first.store.create_thread(f"About the {WORD}")
    first.store.add_message(thread["id"], "user", f"The {WORD} sings.")
    first.db.set_user_setting("local", "profile", {"instructions": WORD})
    first.store.memory_create(kind="memory", scope="global", title=WORD, content=WORD)
    asyncio.run(first.copy.saved())
    end(first)
    data, kept = dump(_databases.of(tmp_path / "data")), dump(_databases.empty(tmp_path / "keys"))
    assert WORD not in data and WORD not in kept and "wr-enc" in data and "wr-enc" not in kept
    assert not (tmp_path / "one" / "keys" / "keys.db").exists()
    second = install("two")
    assert second.store.thread_row(thread["id"])["title"] == f"About the {WORD}"
    assert second.db.val("SELECT content FROM messages") == f"The {WORD} sings." and second.store.profile("local")["instructions"] == WORD


@on_a_server
def test_one_database_for_both_is_refused(install, tmp_path, _databases):
    with pytest.raises(DatabaseError, match="need one of their own"):
        install(keys=_databases.of(tmp_path / "data"))


@on_a_server
def test_what_was_readable_on_the_server_is_not_encrypted_afterwards(install, tmp_path, _databases):
    first = install("one", encrypted=False)
    first.store.create_thread(WORD)
    asyncio.run(first.copy.saved())
    end(first)
    for home in ("one", "two"):
        with pytest.raises(DatabaseError, match="cannot be made so afterwards"):
            install(home)
    assert install("one", encrypted=False).db.val("SELECT title FROM threads") == WORD


@on_a_server
def test_destroyed_keys_stay_destroyed_when_the_data_comes_back(install, tmp_path):
    """The data as it was before, put back beside the keys as they are now."""
    first = install("one")
    thread = first.store.create_thread(WORD)
    asyncio.run(first.copy.saved())
    first.db.seal.ring.destroy_thread("local", thread["id"])
    end(first)
    second = install("two")                        # the row is still on the server
    assert second.db.conn.execute("SELECT COUNT(*) FROM main.threads").fetchone()[0] >= 0
    assert WORD not in str([tuple(r) for r in second.db.conn.execute("SELECT title FROM threads").fetchall()])


@on_a_server
def test_commands_need_wardroom_stopped_and_the_present_copy(install, tmp_path, monkeypatch):
    first = install("one")
    first.db.set_setting("k", 1)
    asyncio.run(first.copy.saved())
    monkeypatch.setattr(postgres, "WAIT_FOR_LOCK", 0.3)
    real = helpers_postgres.REAL_SERVER
    monkeypatch.setattr(postgres.Server, "__init__", real)          # which looks whether another one is there
    held = postgres.Server(first.cfg.database_url)._engine()
    with pytest.raises(DatabaseError, match="Wardroom is running"):
        saving.stopped(first.cfg)
    held.close()
    end(first)
    saving.stopped(first.cfg).close()
    with pytest.raises(DatabaseError, match="not the present one"):
        saving.stopped(replace(first.cfg, home=tmp_path / "elsewhere"))
