"""The recovery kit, with people who type (recovery_kit.py). The shares themselves are in test_crypto_shares.py."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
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


def test_a_practice_finds_what_would_be_missing(tmp_path, monkeypatch, kit, caplog):
    public, five = kit
    _, wanted = used(tmp_path, public)
    path = wanted.store_path(tmp_path / "home")
    with sqlite3.connect(path) as conn:
        good = conn.execute("SELECT recovery FROM users WHERE user_id='ann'").fetchone()[0]
        conn.execute("UPDATE users SET recovery=NULL WHERE user_id='ann'")
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[:3])[0] == 1 and "ann is not in the kit" in caplog.text
    forged = recovery.wrap(public, b"0" * 16 + b"x" * 32, "user:ann")
    with sqlite3.connect(path) as conn:
        key_id = conn.execute("SELECT key_id FROM users WHERE user_id='ann'").fetchone()[0]
        conn.execute("UPDATE users SET recovery=? WHERE user_id='ann'", (recovery.wrap(public, key_id.encode() + b"x" * 32, "user:ann"),))
    caplog.clear()
    for command in ("practise", "restore"):
        assert run(monkeypatch, cfg_at(tmp_path, wanted), command, *five[:3])[0] == 1
    assert caplog.text.count("does not open what is under it") == 2 and forged
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE users SET recovery=? WHERE user_id='ann'", (good,))
        conn.execute("DELETE FROM data_keys WHERE kind='thread'")
    caplog.clear()
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[:3])[0] == 1 and "not everything opens" in caplog.text
    store = KeyStore(path)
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
    mark = recovery.MARK + recovery.fingerprint(newer)
    assert all(store.user(u)["recovery"].startswith(mark) for u in store.users())
    with pytest.raises(CryptoError):
        recovery_kit.recover(store, shares.join(five[:3], public), CountingKMS())
    store.close()
    assert run(monkeypatch, cfg_at(tmp_path, replace(wanted, recovery_key=newer)), "practise", *theirs[:3])[0] == 0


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


# ------------------------------------------------------------------ nobody in before it was tried
@sync
async def test_nobody_signs_in_before_the_kit_was_practised(tmp_path, monkeypatch, kit):
    import time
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
