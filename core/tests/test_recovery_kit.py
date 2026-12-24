"""The recovery kit, with people who type (recovery_kit.py). The shares themselves are in test_crypto_shares.py."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config, recovery_kit, sealing  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.crypto import CryptoError, KeyStore, UnknownKey, recovery, shares  # noqa: E402
from wardroom.upgrade import DatabaseError  # noqa: E402

from helpers_crypto import CountingKMS  # noqa: E402
from helpers_lineage import crew  # noqa: E402
from helpers_oidc import provider, sync  # noqa: E402
from test_sealing import FILE, cfg_at, close, holds, lived_in, told  # noqa: E402

pytestmark = pytest.mark.sqlite_only          # about the files; on a server: test_key_server.py


@pytest.fixture(autouse=True)
def own_temporary_folder(tmp_path_factory, monkeypatch):
    monkeypatch.setattr(recovery_kit.tempfile, "tempdir", str(tmp_path_factory.mktemp("tmp")))


class People:
    """Read what is on the screen, and type. `answers` are given in order, after which they type what they were shown."""

    def __init__(self, *answers):
        self.answers, self.shown, self.said = list(answers), [], []

    def ask(self, text):
        self.said.append(text)
        self.shown += re.findall(r"WR1-[A-Z0-9-]+", text)
        if self.answers:
            return self.answers.pop(0)
        return self.shown[-1] if "Type share" in text else ""

    def say(self, text):
        self.said.append(text)

    @property
    def text(self):
        return "\n".join(self.said)


@pytest.fixture
def kit():
    people = People()
    public = recovery_kit.create(people.ask, people.say)
    return public, people.shown


def run(monkeypatch, cfg, command, *answers):
    people = People(*answers)
    with monkeypatch.context() as m:
        m.setattr(config, "load", lambda: cfg)
        return recovery_kit.main([command], people.ask, people.say), people.text


def used(tmp_path, public) -> tuple[dict, sealing.Encryption]:
    """An install that was used without encryption, then with it, and then with a kit."""
    app = lived_in(tmp_path)
    before = told(app)
    close(app)
    close(App(cfg_at(tmp_path)))
    wanted = replace(FILE, recovery_key=public)
    close(App(cfg_at(tmp_path, wanted)))
    return before, wanted


# ------------------------------------------------------------------ making one
def test_each_holder_confirms_their_own_share():
    people = People("", "", "WR1-NONSENSE", "")
    public = recovery_kit.create(people.ask, people.say)
    assert len(people.shown) == 6 and people.shown[0] == people.shown[1] and len(set(people.shown)) == 5         # the first was mistyped, and shown again
    assert "not the same" in people.text and f"WARDROOM_RECOVERY_KEY={recovery_kit.setting(public)}" in people.text
    last = people.said[-1]
    assert not any(s in last for s in people.shown)
    assert recovery_kit.from_setting(recovery_kit.setting(public)) == public
    assert shares.join(sorted(set(people.shown))[1:4], public)
    for i, text in enumerate(people.said):                             # a share leaves the screen before the next person sits down
        if any(s in text for s in people.shown):
            assert people.said[i + 1].startswith(recovery_kit.CLEAR)
        if "Type share" in text and "again" not in people.said[i + 1]:
            assert people.said[i + 1].startswith(recovery_kit.CLEAR)   # what was typed is on it as well


def test_the_setting(monkeypatch):
    for bad in ("x", "", recovery_kit.setting(b"short"), "é"):
        with pytest.raises(ValueError, match="WARDROOM_RECOVERY_KEY"):
            recovery_kit.from_setting(bad)
    vault = {"WARDROOM_ENCRYPTION": "vault", "WARDROOM_VAULT_URL": "https://v.example", "WARDROOM_VAULT_KEY": "w", "WARDROOM_VAULT_TOKEN_FILE": "/t"}
    with pytest.raises(ValueError, match="recovery kit"):
        sealing.from_environment(vault, shared=True)
    assert sealing.from_environment(vault, shared=False).recovery_key is None
    assert sealing.from_environment({**vault, "WARDROOM_RECOVERY_KEY": recovery_kit.setting(b"k" * 32)}, shared=True).recovery_key == b"k" * 32
    assert recovery_kit.main(["other"], None, lambda t: None) == 2


# ------------------------------------------------------------------ using one
def test_everything_comes_back_with_the_organization_key_gone(tmp_path, monkeypatch, kit):
    public, five = kit
    before, wanted = used(tmp_path, public)
    app = App(cfg_at(tmp_path, wanted))                                # what is made later is in the kit as well
    app.store.add_user("late", "Late")
    late = app.store.create_thread("made later", "late")["id"]
    close(app)
    home = tmp_path / "home"
    (home / "keys" / "organization.json").unlink()                     # lost, for good
    with pytest.raises(DatabaseError):
        App(cfg_at(tmp_path, wanted))
    code, said = run(monkeypatch, cfg_at(tmp_path, wanted), "restore", five[4], five[0], five[2])
    assert code == 0, said
    app = App(cfg_at(tmp_path, wanted))
    after = told(app)
    assert app.store.thread_row(late)["title"] == "made later"
    assert all(r in after[t] for t in ("messages", "memory", "transcript", "tasks", "user_settings") for r in before[t])
    app.store.add_message(late, "user", "and it goes on")
    app.store.add_user("after", "After")                               # new keys are made under it too
    asyncio.run(app.db.seal.ring.answers())
    close(app)
    assert len(list((home / "keys").glob("keys.db.before-restore-*"))) == 1
    close(App(cfg_at(tmp_path, wanted)))


def test_a_practice_changes_nothing_in_use(tmp_path, monkeypatch, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    path = wanted.store_path(tmp_path / "home")
    store = KeyStore(path)
    wrapped = [tuple(r) for r in store._rows("SELECT * FROM users ORDER BY user_id")]
    assert recovery_kit.practised(store, public) is None
    app = App(cfg_at(tmp_path, wanted))                                # with the service running
    code, said = run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[1:4])
    assert code == 0 and "It works" in said
    assert [tuple(r) for r in store._rows("SELECT * FROM users ORDER BY user_id")] == wrapped and recovery_kit.practised(store, public)
    close(app)
    store.close()
    for share in five:                                                 # and nobody's share is anywhere
        assert holds(tmp_path, share) == [] and holds(tmp_path, share[15:].replace("-", "")) == []
    assert not list(Path(recovery_kit.tempfile.gettempdir()).glob("wardroom-practice-*"))


def test_a_practice_mends_the_kit_and_finds_what_is_damaged(tmp_path, monkeypatch, kit, caplog):
    public, five = kit
    _, wanted = used(tmp_path, public)
    path = wanted.store_path(tmp_path / "home")
    store, private = KeyStore(path), shares.join(five[:3], public)
    key_id = store.user("ann")["key_id"]
    for bad in (None, recovery.wrap(public, key_id.encode() + b"x" * 32, "user:ann")):       # left out, or exchanged
        store.set_recovery("ann", key_id, bad)
        code, said = run(monkeypatch, cfg_at(tmp_path, wanted), "restore", *five[:3], "")
        assert code == 1 and "ann: " in said                           # a restore could not know it, but the organization key does
        assert run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[:3])[0] == 0 and not recovery_kit.look(store, private)[1]
    store.drop_fact(recovery_kit.PRACTISED + recovery.fingerprint(public))
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM data_keys WHERE kind='thread'")
    conn.close()
    caplog.clear()
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[:3])[0] == 1 and "not everything opens" in caplog.text
    assert recovery_kit.practised(store, public) is None
    store.close()


def test_two_people_or_the_wrong_ones_are_not_enough(tmp_path, monkeypatch, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    _, others = shares.make()

    class Leaves(People):
        def ask(self, text):
            if not self.answers:
                raise EOFError
            return super().ask(text)
    people = Leaves(five[0], five[0], others[1], "nonsense", five[1])
    there = cfg_at(tmp_path, wanted)
    with monkeypatch.context() as m:
        m.setattr(config, "load", lambda: there)
        assert recovery_kit.main(["restore"], people.ask, people.say) == 1
    assert "given already" in people.text and "belongs to another kit" in people.text and "mistyped" in people.text and people.said[-1].endswith("Nothing was changed.")
    close(App(cfg_at(tmp_path, wanted)))


def test_a_restore_waits_until_the_service_is_stopped(tmp_path, monkeypatch, kit, caplog):
    public, five = kit
    _, wanted = used(tmp_path, public)
    app = App(cfg_at(tmp_path, wanted))
    app.db.conn.execute("BEGIN IMMEDIATE")
    path = wanted.store_path(tmp_path / "home")
    was = path.read_bytes()
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "restore", *five[:3])[0] == 1 and "Stop it first" in caplog.text
    app.db.conn.execute("ROLLBACK")
    close(app)
    assert path.read_bytes() == was


def test_a_restore_that_fails_halfway_changes_nothing(tmp_path, monkeypatch, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    path, kms = wanted.store_path(tmp_path / "home"), CountingKMS()
    kms.away_after = 3
    store = KeyStore(path)
    was = [tuple(r) for r in store._rows("SELECT * FROM users")]
    with pytest.raises(CryptoError):
        recovery_kit.recover(store, shares.join(five[:3], public), kms)
    assert [tuple(r) for r in store._rows("SELECT * FROM users")] == was
    store.close()
    close(App(cfg_at(tmp_path, wanted)))


def test_a_new_kit_replaces_the_old_one(tmp_path, monkeypatch, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    newer, theirs = shares.make()
    close(App(cfg_at(tmp_path, replace(wanted, recovery_key=newer))))
    store = KeyStore(wanted.store_path(tmp_path / "home"))
    for private in (shares.join(five[:3], public), shares.join(theirs[2:], newer)):        # until it was tried, both kits work
        found, lost = recovery_kit.look(store, private)
        assert len(found) == len(store.users()) and not lost
    assert run(monkeypatch, cfg_at(tmp_path, replace(wanted, recovery_key=newer)), "practise", *theirs[:3])[0] == 0
    assert not recovery_kit.look(store, shares.join(five[:3], public))[0] and not recovery_kit.look(store, shares.join(theirs[2:], newer))[1]
    assert list(store.facts(recovery_kit.PRACTISED)) == [recovery_kit.PRACTISED + recovery.fingerprint(newer)]
    store.close()


def test_a_deleted_thread_does_not_come_back_with_it(tmp_path, monkeypatch, kit):
    public, five = kit
    wanted = replace(FILE, recovery_key=public)
    app = App(cfg_at(tmp_path, wanted))
    c = crew(app)
    message = app.store.add_message(c["tid"], "user", "gone")["id"]
    kept = tuple(app.db.conn.execute("SELECT * FROM main.messages WHERE id=?", (message,)).fetchone())
    asyncio.run(app.delete_thread(c["tid"]))
    close(app)
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "restore", *five[:3])[0] == 0
    app = App(cfg_at(tmp_path, wanted))
    app.db.conn.execute(f"INSERT INTO main.messages VALUES ({','.join('?' * len(kept))})", kept)
    with pytest.raises(UnknownKey):
        app.store.message_row(message)
    close(app)


# ------------------------------------------------------------------ what an independent review found
def lose_the_key(tmp_path):
    (tmp_path / "home" / "keys" / "organization.json").unlink()


def test_damaged_content_does_not_stop_a_restore(tmp_path, monkeypatch, kit, caplog):
    public, five = kit
    before, wanted = used(tmp_path, public)
    with sqlite3.connect(cfg_at(tmp_path).db_path) as conn:
        conn.execute("UPDATE messages SET content='planted' WHERE seq=1")
    conn.close()
    lose_the_key(tmp_path)
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[:3])[0] == 1 and "would not stop a restore" in caplog.text
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "restore", *five[:3])[0] == 0
    app = App(cfg_at(tmp_path, wanted))
    assert app.db.all("SELECT * FROM memory ORDER BY rowid") and [r["content"] for r in app.db.all("SELECT content FROM memory ORDER BY rowid")] == [r["content"] for r in before["memory"]]
    close(app)


def test_a_restore_can_go_on_without_a_namespace_but_only_if_told(tmp_path, monkeypatch, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    app = App(cfg_at(tmp_path, wanted))
    app.store.add_user("bob", "Bob")
    his = app.store.create_thread("his", "bob")["id"]
    close(app)
    with sqlite3.connect(wanted.store_path(tmp_path / "home")) as conn:
        conn.execute("UPDATE users SET recovery=NULL WHERE user_id IN ('ann', '@install')")
    lose_the_key(tmp_path)
    for answer in ("", "yes", "1"):
        code, said = run(monkeypatch, cfg_at(tmp_path, wanted), "restore", *five[:3], answer)
        assert code == 1 and "ann: it was made before" in said
    assert not (tmp_path / "home" / "keys" / "organization.json").exists()
    code, said = run(monkeypatch, cfg_at(tmp_path, wanted), "restore", *five[:3], "2")
    assert code == 0, said
    with pytest.raises(DatabaseError, match="WARDROOM_KEYS_ARE_LOST=") as e:     # the usual way for keys that are lost
        App(cfg_at(tmp_path, wanted))
    app = App(cfg_at(tmp_path, replace(wanted, keys_are_lost=re.search(r"ARE_LOST=(\d+)", str(e.value))[1])))
    assert app.store.thread_row(his)["title"] == "his" and app.store.add_message(his, "user", "goes on")
    app.events.emit("settings.changed", {"x": 1}, to="*")              # what belongs to nobody has a key again, and what it had is gone
    assert app.db.all("SELECT data FROM events ORDER BY id")
    app.store.create_thread("anew", "ann")
    close(app)
    code, said = run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[:3])        # and nobody is shut out for it
    assert code == 0, said


def test_a_restore_without_the_installs_key_is_one_step(tmp_path, monkeypatch, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    store = KeyStore(wanted.store_path(tmp_path / "home"))
    store.set_recovery("@install", store.user("@install")["key_id"], None)
    was, private = [tuple(r) for r in store._rows("SELECT * FROM users ORDER BY user_id")], shares.join(five[:3], public)
    asked = CountingKMS()
    recovery_kit.recover(KeyStore(shutil.copy(store.path, tmp_path / "copy.db")), private, asked, 1)
    for n in range(asked.wraps + asked.unwraps):                                       # the KMS goes away at any point
        kms = CountingKMS()
        kms.away_after = n
        with pytest.raises(CryptoError):
            recovery_kit.recover(store, private, kms, 1)
        assert [tuple(r) for r in store._rows("SELECT * FROM users ORDER BY user_id")] == was
    store.close()


def test_a_namespace_that_is_refused_shuts_nobody_out(tmp_path, monkeypatch, kit, caplog):
    public, five = kit
    app = lived_in(tmp_path)
    app.store.add_user("bob", "Bob")
    close(app)
    close(App(cfg_at(tmp_path)))
    wanted, home = replace(FILE, recovery_key=public), tmp_path / "home"
    with sqlite3.connect(FILE.store_path(home)) as conn:
        conn.execute("UPDATE users SET wrapped=(SELECT wrapped FROM users WHERE user_id='bob') WHERE user_id='ann'")
    conn.close()
    close(App(cfg_at(tmp_path, wanted)))
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[:3], "no")[0] == 1 and "give-up" in caplog.text
    code, said = run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[:3], "1")
    assert code == 0 and "you left out" in said
    cfg = cfg_at(tmp_path, wanted)
    with monkeypatch.context() as m:
        m.setattr(config, "load", lambda: cfg)
        assert sealing.main(["repair"]) == 0 and "left alone: ann" in caplog.text
        assert sealing.main(["give-up", "bob"]) == 1 and sealing.main(["give-up", "nobody"]) == 1 and sealing.main(["give-up", "@install"]) == 1
        assert sealing.main(["give-up", "ann"], lambda t: "yes") == 1
        assert sealing.main(["give-up", "ann"], lambda t: "ann") == 0 and len(list((home / "keys").glob("keys.db.before-give-up-*"))) == 1
    with pytest.raises(DatabaseError) as e:
        App(cfg_at(tmp_path, wanted))
    app = App(cfg_at(tmp_path, replace(wanted, keys_are_lost=re.search(r"ARE_LOST=(\d+)", str(e.value))[1])))
    app.store.create_thread("anew", "ann")
    close(app)
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[:3])[0] == 0


def test_what_the_kit_can_save_is_not_given_up(tmp_path, monkeypatch, kit, caplog):
    public, five = kit
    before, wanted = used(tmp_path, public)
    cfg = cfg_at(tmp_path, wanted)
    with sqlite3.connect(wanted.store_path(cfg.home)) as conn:
        conn.execute("UPDATE users SET wrapped=(SELECT wrapped FROM users WHERE user_id='@install') WHERE user_id='ann'")
    conn.close()
    with monkeypatch.context() as m:
        m.setattr(config, "load", lambda: cfg)
        assert sealing.main(["give-up", "ann"], lambda t: "ann") == 1 and "can probably be saved" in caplog.text
        assert sealing.main(["give-up", "ann", "please"]) == 2
    assert run(monkeypatch, cfg, "restore", *five[:3])[0] == 0
    app = App(cfg)
    assert [r["content"] for r in app.db.all("SELECT content FROM memory ORDER BY rowid")] == [r["content"] for r in before["memory"]]
    close(app)


def test_accepting_a_loss_can_be_cut_off(tmp_path, monkeypatch, kit):
    _, wanted = used(tmp_path, kit[0])
    KeyStore(wanted.store_path(tmp_path / "home")).forget_users(["ann"])
    with pytest.raises(DatabaseError) as e:
        App(cfg_at(tmp_path, wanted))
    agreed = replace(wanted, keys_are_lost=re.search(r"ARE_LOST=(\d+)", str(e.value))[1])
    with monkeypatch.context() as m:
        m.setattr(sealing, "repair", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            App(cfg_at(tmp_path, agreed))
    keys = wanted.store_path(tmp_path / "home")
    KeyStore(keys).close()
    with sqlite3.connect(keys) as a, sqlite3.connect(tmp_path / "meanwhile.db") as b:
        a.backup(b)
    a.close()
    b.close()
    app = App(cfg_at(tmp_path, wanted))
    assert app.db.all("SELECT * FROM memory") and app.db.all("SELECT * FROM threads") and app.db.seal.ring.store.fact(sealing.ACCEPTED) is None
    assert app.db.val("SELECT COUNT(*) FROM settings WHERE key=?", sealing.ACCEPTED) == 0
    newer = app.store.create_thread("newer", "ann")["id"]
    app.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    close(app)
    for f in keys.parent.glob("keys.db-*"):
        f.unlink()
    now = shutil.copy(keys, tmp_path / "now.db")
    shutil.copy(tmp_path / "meanwhile.db", keys)                       # a copy from while it was going on agrees to nothing later
    with pytest.raises(DatabaseError, match="put the newest one back"):
        App(cfg_at(tmp_path, wanted))
    for f in keys.parent.glob("keys.db-*"):
        f.unlink()
    shutil.copy(now, keys)
    app = App(cfg_at(tmp_path, wanted))
    assert app.store.thread_row(newer)["title"] == "newer"
    close(app)


def test_clearing_events_leaves_what_has_a_key(tmp_path, kit):
    _, wanted = used(tmp_path, kit[0])
    app = App(cfg_at(tmp_path, wanted))
    thread = app.store.create_thread("t", "ann")["id"]
    app.db.insert("events", {"ts": time.time(), "thread_id": thread, "agent_id": None, "type": "kept", "data": '{"kept": 1}', "owner_id": "*"})
    close(app)
    app = App(cfg_at(tmp_path, wanted))
    assert app.db.val("SELECT data FROM events WHERE type='kept'") == '{"kept": 1}'
    close(app)


def test_the_older_kit_stays_known_while_it_still_opens_something(tmp_path, monkeypatch, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[:3])[0] == 0
    newer, theirs = shares.make()
    after = cfg_at(tmp_path, replace(wanted, recovery_key=newer))
    close(App(after))
    with monkeypatch.context() as m:
        m.setattr(recovery_kit.Keyring, "drop_older_kits", lambda self: (_ for _ in ()).throw(CryptoError("away")))
        code, said = run(m, after, "practise", *theirs[:3])
    store = KeyStore(wanted.store_path(tmp_path / "home"))
    assert code == 0 and "still open some" in said and len(store.facts(recovery_kit.PRACTISED)) == 2
    assert run(monkeypatch, after, "practise", *theirs[:3])[0] == 0 and len(store.facts(recovery_kit.PRACTISED)) == 1
    store.close()


def test_a_restore_when_only_half_of_the_installs_key_is_there(tmp_path, monkeypatch, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    for what in ("DELETE FROM users WHERE user_id='@install'", "DELETE FROM data_keys WHERE user_id='@install'"):
        with sqlite3.connect(wanted.store_path(tmp_path / "home")) as conn:
            conn.execute(what)
        conn.close()
        if "data_keys" in what:
            with sqlite3.connect(wanted.store_path(tmp_path / "home")) as conn:
                conn.execute("DELETE FROM users WHERE user_id='@install'")
            conn.close()
        assert run(monkeypatch, cfg_at(tmp_path, wanted), "restore", *five[:3])[0] == 0
        app = App(cfg_at(tmp_path, wanted))
        app.events.emit("settings.changed", {"x": 1}, to="*")
        assert app.db.all("SELECT data FROM events ORDER BY id")
        close(app)


def test_one_damaged_thread_key_does_not_give_up_a_namespace(tmp_path, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    store = KeyStore(wanted.store_path(tmp_path / "home"))
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE data_keys SET wrapped='enc:1:x:x' WHERE kind='thread'")
    conn.close()
    assert not recovery_kit.look(store, shares.join(five[:3], public))[1]
    store.close()


def test_a_missing_database_is_not_made(tmp_path, monkeypatch, kit, caplog):
    public, five = kit
    _, wanted = used(tmp_path, public)
    cfg = cfg_at(tmp_path, wanted)
    for f in cfg.home.glob("wardroom.db*"):
        f.unlink()
    for command in ("practise", "restore"):
        assert run(monkeypatch, cfg, command, *five[:3])[0] == 1 and not cfg.db_path.exists()
    assert caplog.text.count("There is no database") == 2


def test_a_restore_with_a_database_or_key_store_from_a_backup(tmp_path, monkeypatch, kit):
    public, five = kit
    wanted = replace(FILE, recovery_key=public)
    path, keys = cfg_at(tmp_path).db_path, wanted.store_path(tmp_path / "home")
    app = App(cfg_at(tmp_path, wanted))
    c = crew(app)
    app.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    shutil.copy(path, tmp_path / "older.db")
    asyncio.run(app.delete_thread(c["tid"]))
    close(app)
    shutil.copy(keys, tmp_path / "older-keys.db")
    shutil.copy(tmp_path / "older.db", path)                           # a database from before the thread was deleted
    lose_the_key(tmp_path)
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "restore", *five[:3])[0] == 0
    app = App(cfg_at(tmp_path, wanted))
    assert app.db.val("SELECT COUNT(*) FROM threads") == 0
    app.store.create_thread("newer")
    close(app)
    shutil.copy(tmp_path / "older-keys.db", keys)                      # keys from before one was made
    lose_the_key(tmp_path)
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "restore", *five[:3])[0] == 0
    with pytest.raises(DatabaseError, match="WARDROOM_KEYS_ARE_LOST=1"):
        App(cfg_at(tmp_path, wanted))
    close(App(cfg_at(tmp_path, replace(wanted, keys_are_lost="1"))))


def test_a_practice_that_is_killed_leaves_nothing_that_opens(tmp_path, monkeypatch, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    left = tmp_path / "left"

    def killed(*args, **kw):
        shutil.copytree(next(Path(recovery_kit.tempfile.gettempdir()).glob(recovery_kit.FOLDER + "*")), left)
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(sealing, "damaged", killed)
        code, said = run(m, cfg_at(tmp_path, wanted), "practise", *five[:3])
    assert code == 1 and said.endswith("Nothing was changed.")
    assert [p.name for p in left.iterdir()] == ["keys-0.db"] and (left / "keys-0.db").stat().st_mode & 0o077 == (0 if sys.platform != "win32" else (left / "keys-0.db").stat().st_mode & 0o077)
    store = KeyStore(left / "keys-0.db")
    assert {store.user(u)["wrapped"].split(":")[0] for u in store.users()} == {"memory"}
    store.close()
    assert not list(Path(recovery_kit.tempfile.gettempdir()).glob(recovery_kit.FOLDER + "*"))


def test_only_what_an_earlier_practice_left_is_tidied_away(tmp_path, monkeypatch, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    left, going_on = (Path(recovery_kit.tempfile.gettempdir()) / f"{recovery_kit.FOLDER}{n}" for n in "ab")
    left.mkdir()
    going_on.mkdir()
    os.utime(left, (1, 1))
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[:3])[0] == 0
    assert not left.exists() and going_on.exists()


def test_a_mistyped_setting_does_not_cost_the_kit(tmp_path, kit, caplog):
    public, five = kit
    text = recovery_kit.setting(public)
    for i in range(len(text)):
        with pytest.raises(ValueError):
            recovery_kit.from_setting(text[:i] + ("A" if text[i] != "A" else "B") + text[i + 1:])
    _, wanted = used(tmp_path, public)
    store = KeyStore(wanted.store_path(tmp_path / "home"))
    store.set_fact(recovery_kit.PRACTISED + recovery.fingerprint(public), "2026-01-01", instead_of=None)
    close(App(cfg_at(tmp_path, replace(wanted, recovery_key=shares.make()[0]))))
    assert "has never been tried, instead of one that was, on 2026-01-01" in caplog.text
    assert not recovery_kit.look(store, shares.join(five[:3], public))[1]
    store.close()


def test_one_refused_namespace_does_not_keep_a_kit_from_the_others(tmp_path, kit):
    public, five = kit
    app = lived_in(tmp_path)
    app.store.add_user("bob", "Bob")
    close(app)
    close(App(cfg_at(tmp_path)))
    path = FILE.store_path(tmp_path / "home")
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE users SET wrapped=(SELECT wrapped FROM users WHERE user_id='bob') WHERE user_id='ann'")
    close(App(cfg_at(tmp_path, replace(FILE, recovery_key=public))))
    store = KeyStore(path)
    found, lost = recovery_kit.look(store, shares.join(five[:3], public))
    assert [who for who, _ in lost] == ["ann"] and len(found) == len(store.users()) - 1
    store.close()


def test_a_damaged_form_is_noticed_when_its_key_is_used(tmp_path, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    path = wanted.store_path(tmp_path / "home")
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE users SET recovery=? WHERE user_id='ann'", (f"{recovery.MARK}{recovery.fingerprint(public)}:junk",))
    store, private = KeyStore(path), shares.join(five[:3], public)
    assert [who for who, _ in recovery_kit.look(store, private)[1]] == ["ann"]
    app = App(cfg_at(tmp_path, wanted))
    assert app.store.profile("ann")
    close(app)
    assert not recovery_kit.look(store, private)[1]
    store.close()


def test_what_ctrl_c_says_is_true(tmp_path, monkeypatch, kit):
    public, five = kit
    _, wanted = used(tmp_path, public)
    real = recovery_kit._restore

    def and_then(*args):
        real(*args)
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(KeyStore, "replace_wrapping", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
        assert run(m, cfg_at(tmp_path, wanted), "restore", *five[:3])[1].endswith("Nothing was changed.")
    with monkeypatch.context() as m:
        m.setattr(recovery_kit, "_restore", and_then)
        assert "Nothing was changed" not in run(m, cfg_at(tmp_path, wanted), "restore", *five[:3])[1]


# ------------------------------------------------------------------ nobody in before it was tried
@sync
async def test_nobody_signs_in_before_the_kit_was_practised(tmp_path, monkeypatch, kit):
    from test_shared import PUBLIC, Browser, Install
    from wardroom import api as api_module
    public, five = kit
    kms = CountingKMS()
    monkeypatch.setattr(sealing.Encryption, "kms", lambda self, home: kms)
    async with provider(tmp_path, time.time) as (fake, settings):
        cfg = replace(cfg_at(tmp_path, sealing.Encryption("vault", recovery_key=public)), public_url=PUBLIC, oidc=settings)
        api = api_module.create_app(cfg)
        status, _, text = await Browser(api).ask("GET", "/auth/sign-in")
        assert status == 503 and "recovery kit has not been tried" in text
        assert json.loads((await Browser(api).ask("GET", "/api/health"))[2])["ok"]
        code, said = await asyncio.to_thread(run, monkeypatch, cfg, "practise", *five[:3])
        assert code == 0, said
        assert (await (await Install(api, fake).sign_in()).get("/api/threads"))[0] == 200
        await api.state.core.stoa.close()
