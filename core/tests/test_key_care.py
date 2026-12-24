"""Rotating and replacing keys (key_care.py, rekey.py): cut off at every point, with older files put back, with a key service
that comes and goes, and while a recovery kit is being replaced. The keyring's own part is in test_crypto_keyring.py."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config, history, key_care, recovery_kit, rekey, sealing  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.crypto import KeyStore, KeyStoreError, Keyring, KMSRefused, KMSUnavailable, LocalKeyFile, Mode, VaultTransit, recovery, shares, values  # noqa: E402
from wardroom.upgrade import DatabaseError  # noqa: E402

from helpers_crypto import CountingKMS, FakeTransit  # noqa: E402
from helpers_lineage import http  # noqa: E402
from test_crypto_keyring import CORE, CRASH, check, fill, rig  # noqa: E402, F401
from test_recovery_kit import kit, own_temporary_folder, run  # noqa: E402, F401
from test_sealing import FILE, cfg_at, close, files_of, lived_in, raw, told as told_all, two  # noqa: E402, F401

pytestmark = pytest.mark.sqlite_only          # about the files; on a server: test_key_server.py


class Versions(CountingKMS):
    """With versions of its key, as Vault has."""

    def __init__(self):
        super().__init__()
        self.version, self.lost = 1, set()

    async def wrap(self, key, context):
        version = self.version
        return f"{self.mark}v{version}:{(await super().wrap(key, context))[len(self.mark):]}"

    async def unwrap(self, wrapped, context):
        version, _, rest = wrapped[len(self.mark):].partition(":")
        if version in self.lost:
            raise KMSRefused("that version is gone")
        return await super().unwrap(self.mark + rest, context)

    def older(self, wrapped, newest):
        return int(wrapped.split(":")[1][1:]) < int(newest.split(":")[1][1:])


def told(app: App) -> dict:
    """All of it but the note of which threads have another key."""
    return {t: [r for r in rows if (t, r.get("key")) != ("settings", rekey.NOTE)] for t, rows in told_all(app).items()}


def under(store: KeyStore) -> list[str]:
    return [store.user(u)["wrapped"].split(":")[1] for u in store.users()] + [store.fact("check").split(":")[1]]


def command(monkeypatch, cfg, *argv) -> int:
    with monkeypatch.context() as m:
        m.setattr(config, "load", lambda: cfg)
        return key_care.main(list(argv))


# ------------------------------------------------------------------ an accepted loss
def test_an_accepted_loss_is_on_the_disk_before_it_goes_on(tmp_path):
    close(lived_in(tmp_path))
    close(App(cfg_at(tmp_path)))
    keys = tmp_path / "home" / "keys" / "keys.db"
    shutil.copy(keys, tmp_path / "older.db")
    app = App(cfg_at(tmp_path))
    app.store.add_user("late", "Late")
    close(app)
    shutil.copy(tmp_path / "older.db", keys)
    said, connect = [], sealing.open_seal

    def listening(conn, *args):
        conn.set_trace_callback(said.append)
        return connect(conn, *args)
    import wardroom.app
    original, wardroom.app.open_seal = wardroom.app.open_seal, listening
    try:
        app = App(cfg_at(tmp_path, replace(FILE, keys_are_lost="1")))
    finally:
        wardroom.app.open_seal = original
    marks = [i for i, s in enumerate(said) if "accepted-loss" in s and not s.startswith("SELECT")]
    before = [s for s in said[:marks[0]] if "synchronous" in s]
    assert len(marks) == 2 and before[-1] == "PRAGMA synchronous=FULL"                     # from before the mark until after it is gone
    assert not [s for s in said[marks[0]:marks[-1]] if "synchronous" in s] and "PRAGMA synchronous=NORMAL" in said[marks[-1]:]
    assert app.db.conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    close(app)


# ------------------------------------------------------------------ the organization key was rotated
def test_what_is_under_an_earlier_version_is_wrapped_again(rig, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    kms = Versions()

    async def go():
        ring = rig.ring(kms=kms)
        kept = await fill(ring, ("u1", "u2", "u3"))
        assert await ring.wrap_again() == (0, {}) and "rotated" not in caplog.text
        kms.version = 2
        await fill(ring, ("u4",))                                      # made since, so already under the newest
        assert await ring.wrap_again() == (3, {}) and set(under(rig.store)) == {"v2"} and await ring.all_newest()
        assert "3 namespaces" in caplog.text
        kms.lost = {"v1"}
        await check(rig.ring(kms=kms), kept)
        kms.version = 1                                                # a replica that is behind, or Vault from a backup: not taken for newer
        assert await ring.wrap_again() == (0, {})
    asyncio.run(go())


def test_wrapping_again_can_be_cut_off_at_any_point(rig):  # noqa: F811
    kms = Versions()

    async def go():
        kept, at = await fill(rig.ring(kms=kms), ("u1", "u2", "u3")), 0
        while True:
            kms.version += 1
            kms.away, kms.away_after = False, at
            try:
                await rig.ring(kms=kms).wrap_again()
                done = True
            except KMSUnavailable:
                done = False
            kms.away, kms.away_after = False, None
            await check(rig.ring(kms=kms), kept)
            if done:
                break
            await rig.ring(kms=kms).wrap_again()                       # and it goes on
            assert set(under(rig.store)) == {f"v{kms.version}"}
            at += 1
        assert at > 9
    asyncio.run(go())


def test_one_that_is_refused_does_not_stop_the_rest(rig, caplog):  # noqa: F811
    kms = Versions()

    async def go():
        ring = rig.ring(kms=kms)
        await fill(ring, ("u1", "u2", "u3"))
        kms.version, kms.refuse_context = 2, "user:u2"
        assert await ring.wrap_again() == (2, {"u2": "no"}) and under(rig.store) == ["v2", "v1", "v2", "v2"]
        kms.refuse_context, kms.refuse, kms.version = "", True, 3       # an expired token is not about any one of them
        with pytest.raises(KMSRefused):
            await ring.wrap_again()
        kms.refuse = False

        async def none(wrapped, context):                              # nor is a policy that allows wrapping and nothing else
            raise KMSRefused("no")
        kms.unwrap = none
        with pytest.raises(KMSUnavailable):
            await ring.wrap_again()
        assert under(rig.store) == ["v2", "v1", "v2", "v2"]
    asyncio.run(go())


def test_a_key_service_that_wraps_and_does_not_unwrap(rig):  # noqa: F811
    kms = Versions()

    async def go():
        ring = rig.ring(kms=kms)
        kept = await fill(ring)
        was = rig.store.user("u1")["wrapped"]
        kms.version, unwrap = 2, kms.unwrap

        async def half(wrapped, context):
            if ":v2:" in wrapped:
                raise KMSUnavailable("half working")
            return await unwrap(wrapped, context)
        kms.unwrap = half
        with pytest.raises(KMSUnavailable):
            await ring.wrap_again()
        assert rig.store.user("u1")["wrapped"] == was
        kms.unwrap = unwrap
        await check(rig.ring(kms=kms), kept)
    asyncio.run(go())


def test_a_key_that_was_wrapped_again_meanwhile_is_not_replaced_from_what_was_read_before(rig):  # noqa: F811
    async def go():
        ring = rig.ring()
        await fill(ring)
        before = rig.store.user("u1")
        await ring.rewrap_user("u1")
        assert rig.store.replace_user_key(before, "0" * 16, "x", None, lambda r: "x") is False and rig.store.user("u1")["key_id"] == before["key_id"]
    asyncio.run(go())


def test_two_processes_wrap_again_at_once(rig):  # noqa: F811
    kms = Versions()

    async def go():
        ring, other = rig.ring(kms=kms), rig.ring(kms=kms, store=KeyStore(rig.path))
        kept = await fill(ring, ("u1", "u2", "u3"))
        kms.version = 2
        await asyncio.gather(ring.wrap_again(), other.wrap_again(), other.rotate_user_key("u2"))
        assert set(under(rig.store)) == {"v2"}
        await check(ring, kept)
        await check(other, kept)
    asyncio.run(go())


def test_the_version_is_read_from_what_vault_makes(tmp_path):
    token = tmp_path / "token"
    token.write_text("good-token")

    async def go():
        async with FakeTransit() as vault:
            kms = VaultTransit(vault.address, "wardroom", token)
            ring = Keyring(Mode.REQUIRED, KeyStore(tmp_path / "keys.db"), kms)
            kept = await fill(ring, ("u1", "u2"))
            vault.versions.append(os.urandom(32))
            assert await ring.wrap_again() == (2, {}) and set(under(ring.store)) == {"v2"}
            vault.versions[0] = os.urandom(32)                         # the first one is of no more use
            await check(Keyring(Mode.REQUIRED, ring.store, kms), kept)
        assert kms.older("vault:v9:x", "vault:v10:x") and not kms.older("vault:v10:x", "vault:v9:x")
        assert not any(kms.older(a, b) for a, b in (("vault:v:x", "vault:v2:x"), ("other", "vault:v2:x"), ("vault:v1:x", "")))
    asyncio.run(go())


def test_the_service_does_it_by_itself(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    kms = Versions()
    monkeypatch.setattr(sealing.Encryption, "kms", lambda self, home: kms)
    monkeypatch.setattr(key_care, "STEP_SECONDS", 0)
    app = App(cfg_at(tmp_path))
    app.store.add_user("ann", "Ann")
    kms.version, kms.away = 2, True
    asyncio.run(app.care.round())
    assert "has to wait" in caplog.text
    kms.away, kms.refuse_context = False, "user:ann"
    for _ in range(2):
        asyncio.run(app.care.round())
    assert caplog.text.count("still needed") == 1                      # said once, and not every hour
    kms.refuse_context = ""

    async def as_it_runs():
        monkeypatch.setattr(key_care, "FIRST_SECONDS", 0)
        await app.start()
        for _ in range(200):
            await asyncio.sleep(0.01)
            if set(under(app.db.seal.ring.store)) == {"v2"}:
                break
        await app.stop()
        assert app._carer.cancelled() or app._carer.done()
    asyncio.run(as_it_runs())
    assert set(under(app.db.seal.ring.store)) == {"v2"} and "1 namespace keys are now wrapped" in caplog.text
    app.db.conn.close()


# ------------------------------------------------------------------ the organization key in a file
def test_a_new_organization_key(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    before = told(app := lived_in(tmp_path))
    close(app)
    close(App(cfg_at(tmp_path)))
    path, there = tmp_path / "home" / "keys" / "organization.json", cfg_at(tmp_path)
    old = json.loads(path.read_text())["current"]
    app = App(cfg_at(tmp_path))
    app.db.conn.execute("BEGIN IMMEDIATE")
    assert command(monkeypatch, there, "new-organization-key") == 1 and "Stop it first" in caplog.text
    app.db.conn.execute("ROLLBACK")
    close(app)
    assert json.loads(path.read_text())["current"] == old
    older_store = shutil.copy(path.parent / "keys.db", tmp_path / "older.db")
    assert command(monkeypatch, there, "new-organization-key") == 0
    now = json.loads(path.read_text())
    assert list(now["keys"]) == [now["current"]] != [old]
    app = App(cfg_at(tmp_path))
    assert told(app) == before
    close(app)
    kept = next(path.parent.glob("organization.json.before-*"))        # with which the older key store still opens
    if os.name == "posix":
        assert kept.stat().st_mode & 0o777 == 0o600
    shutil.copy(older_store, path.parent / "keys.db")
    with pytest.raises(DatabaseError):
        App(cfg_at(tmp_path))
    shutil.copy(kept, path)
    app = App(cfg_at(tmp_path))
    assert told(app) == before
    close(app)


def test_the_earlier_organization_key_stays_until_everything_is_moved(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    app = App(cfg_at(tmp_path))
    app.store.add_user("ann", "Ann")
    close(app)
    path, there = tmp_path / "home" / "keys" / "organization.json", cfg_at(tmp_path)
    good = KeyStore(path.parent / "keys.db")
    wrapped = good.user("ann")["wrapped"]
    first = json.loads(path.read_text())
    good._conn.execute("UPDATE users SET wrapped=? WHERE user_id='ann'", (wrapped[:-6] + "AAAAA=",))
    assert command(monkeypatch, there, "new-organization-key") == 1 and json.loads(path.read_text()) == first
    for said in ("No new organization key was made", "  ann", "recovery_kit restore", "sealing give-up"):
        assert said in caplog.text                                     # and not one more key with every try
    LocalKeyFile(path).rotate()
    assert command(monkeypatch, there, "new-organization-key") == 1 and len(json.loads(path.read_text())["keys"]) == 2
    good._conn.execute("UPDATE users SET wrapped=? WHERE user_id='ann'", (wrapped,))
    assert command(monkeypatch, there, "new-organization-key") == 0 and "going on with that one" in caplog.text        # and no third one is made
    assert len(json.loads(path.read_text())["keys"]) == 1 and set(under(good)) == {"1"}
    good.close()
    close(App(cfg_at(tmp_path)))


ROTATE = """
import os, sys
from pathlib import Path
import wardroom.crypto.kms as kms, wardroom.key_care as care, wardroom.config as config, wardroom.crypto.keystore as keystore
left = [int(sys.argv[1])]
def dying(real):
    def f(*a, **k):
        if left[0] == 0: os._exit(9)
        left[0] -= 1
        return real(*a, **k)
    return f
kms.write_private = dying(kms.write_private)
keystore.KeyStore.rewrap_user = dying(keystore.KeyStore.rewrap_user)
keystore.KeyStore.set_fact = dying(keystore.KeyStore.set_fact)
sys.exit(care.main(["new-organization-key"]))
"""


def test_a_new_organization_key_killed_before_every_write(tmp_path):
    app = App(cfg_at(tmp_path))
    for user in ("ann", "bob"):
        app.store.add_user(user, user)
    close(app)
    env, codes = {**os.environ, "PYTHONPATH": CORE, "WARDROOM_HOME": str(tmp_path / "home"), "WARDROOM_ENCRYPTION": "file"}, []
    lock = tmp_path / "home" / "keys" / ".organization.json.lock"
    for step in range(20):
        done = subprocess.run([sys.executable, "-c", ROTATE, str(step)], env=env, capture_output=True, text=True, timeout=60)
        codes.append(done.returncode)
        assert done.returncode in (0, 9), done.stderr
        lock.unlink(missing_ok=True)                                   # as it says to do
        app = App(cfg_at(tmp_path))                                    # everything opens, whatever there is
        for user in ("ann", "bob"):
            app.db.seal.ring.open_now(user, "personal", user)
        close(app)
        if done.returncode == 0:
            break
    assert codes[-1] == 0 and len(codes) > 3 and len(json.loads((tmp_path / "home" / "keys" / "organization.json").read_text())["keys"]) == 1


def test_a_new_organization_key_and_a_new_namespace_key_at_once(tmp_path, monkeypatch, caplog):
    """One of them waits for another time. And were there no lock, the namespace would still not get under a key that is taken away."""
    caplog.set_level(logging.INFO)
    app = App(cfg_at(tmp_path))
    app.store.add_user("ann", "Ann")
    close(app)
    real, inner = KeyStore.replace_user_key, []

    def slow(self, *args):
        if len(inner) < 2:
            inner.append(None)
            inner[-1] = command(monkeypatch, cfg_at(tmp_path), "new-organization-key")
        return real(self, *args)
    monkeypatch.setattr(KeyStore, "replace_user_key", slow)
    assert command(monkeypatch, cfg_at(tmp_path), "replace", "ann") == 0 and inner == [1] and "Try again in a minute" in caplog.text
    inner[:] = [1]
    monkeypatch.setattr(KeyStore, "moving_keys", lambda self: contextlib.nullcontext(True))
    assert command(monkeypatch, cfg_at(tmp_path), "replace", "ann") == 0 and inner == [1, 0]
    app = App(cfg_at(tmp_path))
    app.db.seal.ring.open_now("ann", "personal", "ann")
    assert len(json.loads((tmp_path / "home" / "keys" / "organization.json").read_text())["keys"]) == 1
    close(app)


def test_every_write_asks_whether_the_organization_key_is_still_the_one(tmp_path):
    async def go():
        store, kms = KeyStore(tmp_path / "keys.db"), LocalKeyFile(tmp_path / "org.key")
        ring = Keyring(Mode.REQUIRED, store, kms)
        kept = await fill(ring)
        real, left = kms.wrap, [0]

        async def then_another(key, context):
            wrapped = await real(key, context)
            if left[0]:
                left[0] -= 1
                if left[0] == 0:                                       # after it was wrapped and before it is stored
                    kms.rotate()
                    kms.forget_older()
            return wrapped
        kms.wrap = then_another
        rows = lambda: {u: store.user(u)["wrapped"].split(":")[2] for u in store.users()}  # noqa: E731
        for act in (lambda: ring.rewrap_user("u1"), lambda: ring.rotate_user_key("u1"), lambda: ring.open_personal("u2", create=True)):
            kms.rotate()
            await ring.wrap_again()                                    # so that nothing but the race can go wrong
            unwrap, first = kms.unwrap, json.loads(kms.path.read_text())

            async def lenient(wrapped, context):                       # what it reads is still in its hands
                return await unwrap(wrapped, context) if wrapped.split(":")[2] in json.loads(kms.path.read_text())["keys"] else await old.unwrap(wrapped, context)
            (tmp_path / "old.key").write_text(json.dumps(first))
            os.chmod(tmp_path / "old.key", 0o600)
            old, kms.unwrap, left[0] = LocalKeyFile(tmp_path / "old.key"), lenient, 1
            await act()
            kms.unwrap = unwrap
            current = json.loads(kms.path.read_text())["current"]
            changed = "u2" if "u2" in rows() else "u1"
            assert rows()[changed] == current
            for user in rows():                                        # the rest is put right as the command would have, before it took the key away
                if rows()[user] != current:
                    store._conn.execute("UPDATE users SET wrapped=? WHERE user_id=?", (await real(await old.unwrap(store.user(user)["wrapped"], f"user:{user}"), f"user:{user}"), user))
            store._conn.execute("UPDATE facts SET value=? WHERE name='check'", (await real(b"x" * 32, "check:key-store"),))
        await check(Keyring(Mode.REQUIRED, store, kms), kept)
    asyncio.run(go())


def test_nothing_is_written_between_the_last_look_and_the_end_of_the_earlier_key(tmp_path, monkeypatch):
    app = App(cfg_at(tmp_path))
    close(app)
    tried, forget = [], LocalKeyFile.forget_older
    other = KeyStore(tmp_path / "home" / "keys" / "keys.db")

    def while_it_goes(self):
        other._conn.execute("PRAGMA busy_timeout=10").fetchall()
        with pytest.raises(sqlite3.OperationalError):
            other.set_fact("x", "y", instead_of=None)
        tried.append(1)
        return forget(self)
    monkeypatch.setattr(LocalKeyFile, "forget_older", while_it_goes)
    assert command(monkeypatch, cfg_at(tmp_path), "new-organization-key") == 0 and tried
    other.close()


def test_the_service_and_the_commands_keep_out_of_each_others_way(tmp_path, monkeypatch, caplog):
    kms = Versions()
    monkeypatch.setattr(sealing.Encryption, "kms", lambda self, home: kms)
    app = App(cfg_at(tmp_path))
    store = app.db.seal.ring.store
    kms.version = 2
    with store.moving_keys() as mine:
        assert mine
        asyncio.run(app.care.round())
        assert set(under(store)) == {"v1"}
        for argv in (["rewrap"], ["replace", "local"]):
            assert command(monkeypatch, cfg_at(tmp_path), *argv) == 1
        assert caplog.text.count("Try again in a minute") == 2
    asyncio.run(app.care.round())
    assert set(under(store)) == {"v2"}
    app.db.conn.close()


def test_every_copy_of_an_earlier_organization_key_is_named(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    close(App(cfg_at(tmp_path)))
    from wardroom.crypto import kms as module
    keys, real, count = tmp_path / "home" / "keys", module.write_private, []
    old = json.loads((keys / "organization.json").read_text())["current"]

    def full(path, text):
        count.append(1)
        if len(count) == 3:                                            # the new key, the copy, and then the disk is full
            raise OSError(28, "No space left on device")
        return real(path, text)
    monkeypatch.setattr(module, "write_private", full)
    assert command(monkeypatch, cfg_at(tmp_path), "new-organization-key") == 1
    monkeypatch.setattr(module, "write_private", real)
    shutil.copy(keys / "organization.json", keys / ".organization.json.0123.tmp")       # of one that was killed while it wrote
    caplog.clear()
    assert command(monkeypatch, cfg_at(tmp_path), "new-organization-key") == 0
    there = [p for p in keys.iterdir() if p.is_file() and old.encode() in p.read_bytes()]
    assert len(there) == 2 and all(str(p) in caplog.text for p in there)


def test_the_test_value_is_read_back_as_well(rig):  # noqa: F811
    kms = Versions()

    async def go():
        ring = rig.ring(kms=kms)
        await fill(ring)
        kms.version, wrap = 2, kms.wrap
        was = rig.store.fact("check")

        async def rubbish(key, context):
            return await wrap(b"x" * 32 if context == "check:key-store" else key, context)
        kms.wrap = rubbish
        with pytest.raises(KMSUnavailable):
            await ring.wrap_again()
        assert rig.store.fact("check") == was
        kms.wrap = wrap
        assert await ring.wrap_again() == (0, {}) and set(under(rig.store)) == {"v2"}
    asyncio.run(go())


def test_wrapping_again_killed_before_every_write(tmp_path):
    def ring():
        return Keyring(Mode.REQUIRED, KeyStore(tmp_path / "keys.db"), LocalKeyFile(tmp_path / "org.key"))
    kept, codes = asyncio.run(fill(ring(), ("u1", "u2"))), []
    LocalKeyFile(tmp_path / "org.key").rotate()
    for step in range(20):
        done = subprocess.run([sys.executable, "-c", CRASH + 'if what == "again": asyncio.run(ring.wrap_again())\n', str(tmp_path), "again", str(step)],
                              env={**os.environ, "PYTHONPATH": CORE}, capture_output=True, text=True, timeout=60)
        codes.append(done.returncode)
        assert done.returncode in (0, 9), done.stderr
        asyncio.run(check(ring(), kept))
        if done.returncode == 0:
            break
    assert codes[-1] == 0 and len(codes) > 2 and asyncio.run(ring().all_newest())


# ------------------------------------------------------------------ another key for a namespace, and the recovery kit
def test_a_new_namespace_key_is_not_made_while_only_an_older_kit_was_tried(tmp_path, monkeypatch, kit, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    public, five = kit
    before = told(app := lived_in(tmp_path))
    close(app)
    first = replace(FILE, recovery_key=public)
    close(App(cfg_at(tmp_path, first)))
    assert run(monkeypatch, cfg_at(tmp_path, first), "practise", *five[:3])[0] == 0
    store = KeyStore(first.store_path(tmp_path / "home"))
    was = store.user("ann")["key_id"]
    assert command(monkeypatch, cfg_at(tmp_path, first), "replace", "ann") == 0 and store.user("ann")["key_id"] != was
    was = store.user("ann")["key_id"]
    newer, theirs = shares.make()
    second = replace(FILE, recovery_key=newer)
    close(App(cfg_at(tmp_path, second)))
    for wanted, why in ((second, "practise` first"), (FILE, "is not set")):
        assert command(monkeypatch, cfg_at(tmp_path, wanted), "replace", "ann") == 1 and why in caplog.text
    assert store.user("ann")["key_id"] == was and len(recovery.forms(store.user("ann")["recovery"])) == 2
    assert not recovery_kit.look(store, shares.join(five[:3], public))[1]                                        # so it still opens everything
    assert run(monkeypatch, cfg_at(tmp_path, second), "practise", *theirs[:3])[0] == 0
    assert command(monkeypatch, cfg_at(tmp_path, second), "replace", "ann") == 0 and store.user("ann")["key_id"] != was
    store.close()
    (tmp_path / "home" / "keys" / "organization.json").unlink()        # and the new key is in the new kit
    assert run(monkeypatch, cfg_at(tmp_path, second), "restore", *theirs[1:4])[0] == 0
    app = App(cfg_at(tmp_path, second))
    after = told(app)
    assert after["memory"] == before["memory"] and after["messages"] == before["messages"]
    close(app)


def test_a_kit_that_changes_while_a_key_is_replaced(rig):  # noqa: F811
    """Another process has a new kit, and adds a form for it in the middle. It is not lost, and nor is the old one."""
    (_, one), (_, two_) = recovery.generate(), recovery.generate()

    async def go():
        ring, other = rig.ring(recovery_key=one), rig.ring(recovery_key=two_, store=KeyStore(rig.path))
        kept = await fill(ring)
        wrap, was = ring._wrap_user_key, rig.store.user("u1")["key_id"]

        async def meanwhile(*args):
            made = await wrap(*args)
            await other._cover("u1")
            return made
        ring._wrap_user_key = meanwhile
        with pytest.raises(KeyStoreError, match="practise"):
            await ring.rotate_user_key("u1")
        row = rig.store.user("u1")
        assert row["key_id"] == was and all(recovery.for_kit(row["recovery"], k) for k in (one, two_))
        await check(ring, kept)
        # The same with forms: what was read before somebody else wrote is not written over it.
        rig.store.set_recovery("u1", was, None)
        stale = rig.store.user("u1")
        await other._cover("u1")
        ring._keep_covered(stale, await ring._unwrap_user_key(stale))
        assert recovery.for_kit(rig.store.user("u1")["recovery"], two_)
    asyncio.run(go())


def test_a_namespace_key_is_replaced_while_the_service_runs(tmp_path, monkeypatch, caplog):
    before = told(app := lived_in(tmp_path))
    close(app)
    app = App(cfg_at(tmp_path))
    assert told(app) == before
    was = app.db.seal.ring.store.user("ann")["key_id"]
    assert command(monkeypatch, cfg_at(tmp_path), "replace", "ann") == 0 and app.db.seal.ring.store.user("ann")["key_id"] != was
    assert told(app) == before and app.store.create_thread("new", "ann")
    assert command(monkeypatch, cfg_at(tmp_path), "replace", "nobody") == 1 and "no key" in caplog.text
    assert command(monkeypatch, cfg_at(tmp_path), "rewrap") == 0
    close(app)


# ------------------------------------------------------------------ another key for a thread
def with_history(tmp_path) -> tuple[App, str, dict, tuple]:
    """Encrypted, with two versions of the workspace, one of them with a file that is byte for byte a manifest."""
    app = lived_in(tmp_path)
    tid = app.db.val("SELECT thread_id FROM workspace_versions WHERE label='one'")
    close(app)
    app = App(cfg_at(tmp_path))
    manifest = app.workspaces._get(tid, app.db.val("SELECT manifest FROM workspace_versions WHERE label='one'"))
    (app.cfg.workspace(tid) / "odd.json").write_bytes(manifest)
    app.workspaces._version(tid, app.workspaces.scan(tid), "two", None)
    return app, tid, told(app), everything(app, tid)


def everything(app, tid) -> dict:
    """The content of every version, by its label, and the base."""
    out = {}
    for r in app.db.all("SELECT label, manifest FROM workspace_versions WHERE thread_id=? AND manifest != '{}' ORDER BY rowid", tid):
        out[r["label"]] = {p: (app.workspaces._get(tid, e[0]), e[1]) for p, e in json.loads(app.workspaces._get(tid, r["manifest"])).items()}
    return {**out, "base": files_of(app)}


def keys_in_use(app, tid) -> set[str]:
    """Of every value and file of the thread."""
    seal, found = app.db.seal, set()
    for table, (columns, _, _) in sealing.COLUMNS.items():
        for r in app.db.conn.execute(f"SELECT * FROM main.{table}").fetchall():
            if seal.scope_of(table, dict(r))[2] == tid:
                found |= {r[c].split(":")[2] for c in columns if r[c] not in (None, *sealing.EMPTY)}
    root = app.cfg.threads_dir / tid / "history" / "sealed"
    return found | {values.blob_key_id(p.read_bytes()) for p in root.rglob("*") if p.is_file()}


def test_everything_in_a_thread_goes_under_another_key(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    app, tid, before, kept = with_history(tmp_path)
    old = keys_in_use(app, tid)
    others = {t: [r for r in rows if tid not in map(str, r.values())] for t, rows in raw(app.cfg.db_path).items() if t in ("memory", "goals", "user_settings")}
    assert len(old) == 1
    app.db.conn.execute("BEGIN IMMEDIATE")
    assert command(monkeypatch, cfg_at(tmp_path), "replace-thread", tid) == 1 and "Stop it first" in caplog.text
    app.db.conn.execute("ROLLBACK")
    close(app)
    assert command(monkeypatch, cfg_at(tmp_path), "replace-thread", tid) == 0
    data = cfg_at(tmp_path).db_path.read_bytes()
    assert next(iter(old)).encode() not in data                        # not in free pages either
    app = App(cfg_at(tmp_path))
    now = keys_in_use(app, tid)
    assert told(app) == before and everything(app, tid) == kept and len(now) == 1 and now != old
    assert {t: [r for r in rows if tid not in map(str, r.values())] for t, rows in raw(app.cfg.db_path).items() if t in others} == others
    app.store.add_message(tid, "user", "and on")
    close(app)
    assert command(monkeypatch, cfg_at(tmp_path), "replace-thread", tid) == 0                    # and once more
    app = App(cfg_at(tmp_path))
    assert everything(app, tid) == kept and not keys_in_use(app, tid) & (now | old)
    assert len(app.db.seal.ring.store.data_keys("ann", "thread", tid)) == 3
    asyncio.run(app.delete_thread(tid))
    assert not app.db.seal.ring.store.data_keys("ann", "thread", tid)                            # they go with the thread
    close(app)
    close(App(cfg_at(tmp_path)))
    assert command(monkeypatch, cfg_at(tmp_path), "replace-thread", "th_none") == 1 and "no thread th_none" in caplog.text


class Dies(BaseException):
    pass


def test_replacing_a_thread_key_cut_off_before_every_step(tmp_path, monkeypatch):
    """Each write to the database, the key store or a file in turn, and each file that is deleted. Whatever there is then can be read,
    and the next start finishes it."""
    app, tid, before, kept = with_history(tmp_path)
    close(app)
    monkeypatch.setattr(rekey, "BATCH", 5)
    shutil.copytree(tmp_path / "home", tmp_path / "start")
    left, steps, seen = [0], 0, set()

    def dying(real, name):
        def f(*args, **kwargs):
            if left[0] == 0:
                seen.add(name)
                raise Dies
            left[0] -= 1
            return real(*args, **kwargs)
        return f

    class Conn:
        def __init__(self, real):
            self.real = real

        def execute(self, sql, *args):
            if sql.split()[0] in ("UPDATE", "INSERT", "DELETE", "COMMIT", "VACUUM"):
                return dying(self.real.execute, sql.split()[0])(sql, *args)
            return self.real.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.real, name)
    while True:
        shutil.rmtree(tmp_path / "home")
        shutil.copytree(tmp_path / "start", tmp_path / "home")
        app = App(cfg_at(tmp_path))
        left[0], done = steps, False
        with monkeypatch.context() as m:
            m.setattr(history.Files, "_write", dying(history.Files._write, "write"))
            m.setattr(Path, "unlink", dying(Path.unlink, "unlink"))
            m.setattr(KeyStore, "add_data_key", dying(KeyStore.add_data_key, "key"))
            try:
                rekey.replace(Conn(app.db.conn), app.db.seal, app.cfg.home, sealing.state_of(app.db.conn)["columns"], tid)
                done = True
            except Dies:
                pass
        left[0] = -1
        rows, files, said = sealing.damaged(app.db.conn, app.db.seal, app.cfg.home, sealing.state_of(app.db.conn)["columns"], {})
        assert not said and everything(app, tid) == kept, steps
        close(app)
        app = App(cfg_at(tmp_path))
        assert told(app) == before and everything(app, tid) == kept, steps
        in_use = keys_in_use(app, tid)
        assert len(in_use) == 1 and (steps == 0 or in_use == {json.loads(app.db.val("SELECT value FROM main.settings WHERE key=?", rekey.NOTE))[tid]["key"]}), steps
        close(app)
        if done:
            break
        steps += 1
    assert steps > 25 and seen == {"write", "unlink", "key", "UPDATE", "INSERT", "COMMIT", "VACUUM"}


def test_replacing_a_thread_key_when_one_thing_is_damaged(tmp_path, monkeypatch, caplog):
    app, tid, before, kept = with_history(tmp_path)
    seq = app.db.val("SELECT seq FROM messages WHERE thread_id=? ORDER BY seq LIMIT 1", tid)
    good = app.db.conn.execute("SELECT content FROM main.messages WHERE thread_id=? AND seq=?", (tid, seq)).fetchone()[0]
    app.db.conn.execute("UPDATE main.messages SET content=? WHERE thread_id=? AND seq=?", (good[:-8] + "AAAAAAA=", tid, seq))
    close(app)
    assert command(monkeypatch, cfg_at(tmp_path), "replace-thread", tid) == 1 and "messages.content" in caplog.text
    app = App(cfg_at(tmp_path))
    old = f"wr-enc:1:{good.split(':')[2]}:"                            # it is the only thing that did not go over
    assert [r["seq"] for r in app.db.conn.execute("SELECT seq FROM main.messages WHERE thread_id=? AND substr(content, 1, ?)=?", (tid, len(old), old))] == [seq]
    assert not app.db.conn.execute("SELECT title FROM main.threads WHERE id=?", (tid,)).fetchone()[0].startswith(old) and "sets them aside" in caplog.text
    app.db.conn.execute("UPDATE main.messages SET content=? WHERE thread_id=? AND seq=?", (good, tid, seq))
    assert told(app) == before and everything(app, tid) == kept        # the earlier key is still there, for when it is put right
    close(app)


def test_older_files_after_a_thread_key_was_replaced(tmp_path, monkeypatch):
    app, tid, before, kept = with_history(tmp_path)
    close(app)
    files = {n: tmp_path / "home" / n for n in ("wardroom.db", "keys/keys.db")}
    older = {n: shutil.copy(p, tmp_path / f"older-{p.name}") for n, p in files.items()}
    assert command(monkeypatch, cfg_at(tmp_path), "replace-thread", tid) == 0
    newer = {n: shutil.copy(p, tmp_path / f"newer-{p.name}") for n, p in files.items()}
    # An older key store has a key for the thread, but not the one it is under. That is not damage.
    shutil.copy(older["keys/keys.db"], files["keys/keys.db"])
    with pytest.raises(DatabaseError, match="no keys for 1 threads"):
        App(cfg_at(tmp_path))
    there = cfg_at(tmp_path)
    for name in ("repair", "decrypt"):
        with monkeypatch.context() as m:
            m.setattr(config, "load", lambda: there)
            assert sealing.main([name]) == 1
    shutil.copy(newer["keys/keys.db"], files["keys/keys.db"])
    app = App(cfg_at(tmp_path))
    assert told(app) == before
    close(app)
    # An older database is under the earlier key, and asks for files by their earlier names.
    shutil.copy(older["wardroom.db"], files["wardroom.db"])
    app = App(cfg_at(tmp_path))
    assert told(app) == before and everything(app, tid) == kept
    close(app)
    # And if the newest key store is lost, going on without it is possible, once and for this thread alone.
    shutil.copy(newer["wardroom.db"], files["wardroom.db"])
    shutil.copy(older["keys/keys.db"], files["keys/keys.db"])
    app = App(cfg_at(tmp_path, replace(FILE, keys_are_lost="1")))
    assert app.store.thread_row(tid)["title"] == sealing.GONE and app.store.add_message(tid, "user", "again")
    assert told(app)["memory"] == before["memory"]
    close(app)
    close(App(cfg_at(tmp_path)))


def test_an_older_key_store_in_the_middle_of_it(tmp_path, monkeypatch):
    app, tid, before, kept = with_history(tmp_path)
    keys = tmp_path / "home" / "keys" / "keys.db"
    app.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    older = shutil.copy(keys, tmp_path / "older.db")
    monkeypatch.setattr(rekey, "rekey_history", lambda *a: (_ for _ in ()).throw(Dies()))
    with pytest.raises(Dies):
        rekey.replace(app.db.conn, app.db.seal, app.cfg.home, sealing.state_of(app.db.conn)["columns"], tid)
    monkeypatch.undo()
    close(app)
    newer = shutil.copy(keys, tmp_path / "newer.db")
    shutil.copy(older, keys)
    with pytest.raises(DatabaseError, match="no keys for 1 threads"):
        App(cfg_at(tmp_path))
    shutil.copy(newer, keys)
    app = App(cfg_at(tmp_path))
    assert told(app) == before and everything(app, tid) == kept
    close(app)


def test_a_start_goes_on_though_it_cannot_be_finished(tmp_path, monkeypatch, caplog):
    app, tid, before, kept = with_history(tmp_path)
    rekey._note(app.db.conn, {tid: {"key": "00112233aabbccdd", "done": False}})
    close(app)
    monkeypatch.setattr(rekey, "rekey_history", lambda *a: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    app = App(cfg_at(tmp_path))
    assert "the next start tries again" in caplog.text and told(app) == before and everything(app, tid) == kept
    close(app)
    monkeypatch.undo()
    app = App(cfg_at(tmp_path))
    assert told(app) == before and everything(app, tid) == kept and keys_in_use(app, tid) == {"00112233aabbccdd"}
    close(app)


def test_a_thread_with_a_new_key_comes_back_with_the_kit(tmp_path, monkeypatch, kit):  # noqa: F811
    public, five = kit
    app, tid, before, kept = with_history(tmp_path)
    close(app)
    wanted = replace(FILE, recovery_key=public)
    close(App(cfg_at(tmp_path, wanted)))
    assert command(monkeypatch, cfg_at(tmp_path, wanted), "replace-thread", tid) == 0
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "practise", *five[:3])[0] == 0
    (tmp_path / "home" / "keys" / "organization.json").unlink()
    assert run(monkeypatch, cfg_at(tmp_path, wanted), "restore", *five[2:])[0] == 0
    app = App(cfg_at(tmp_path, wanted))
    assert told(app) == before and everything(app, tid) == kept
    close(app)


# ------------------------------------------------------------------ the rest
def test_the_commands_explain_themselves(tmp_path, monkeypatch, capsys, caplog):
    for argv in ([], ["replace"], ["list", "x"], ["other"]):
        assert key_care.main(argv) == 2
    assert command(monkeypatch, cfg_at(tmp_path, None), "rewrap") == 1 and "WARDROOM_ENCRYPTION is not set" in caplog.text
    assert command(monkeypatch, cfg_at(tmp_path), "replace-thread", "x") == 1 and command(monkeypatch, cfg_at(tmp_path), "list") == 1
    assert not (tmp_path / "home").exists()                            # nothing is made by asking
    app = App(cfg_at(tmp_path))
    app.store.add_user("ann", "Ann", email="ann@example.com")
    space = app.namespaces.create("ann", "Secret name")["id"]
    capsys.readouterr()
    assert command(monkeypatch, cfg_at(tmp_path), "list") == 0
    said = capsys.readouterr().out
    assert f"{space}  shared" in said and "ann  private  of Ann <ann@example.com>" in said and "Secret name" not in said
    vault = sealing.Encryption("vault", vault_url="https://v.example", vault_key="w", vault_token_file=tmp_path / "t")
    assert command(monkeypatch, cfg_at(tmp_path, vault), "new-organization-key") == 1 and "vault write -f transit/keys/w/rotate" in caplog.text
    close(app)


def test_a_reminder_to_practise(two, monkeypatch):  # noqa: F811
    api, app, _, _ = two
    public = shares.make()[0]
    app.cfg = replace(app.cfg, encryption=replace(FILE, recovery_key=public))
    store, fact = app.db.seal.ring.store, recovery_kit.PRACTISED + recovery.fingerprint(public)

    def kinds():
        return [i["kind"] for i in asyncio.run(http(api, "GET", "/api/attention"))[1]["items"]]
    assert "practice" not in kinds()                                   # never tried: that is said, or insisted on, elsewhere
    ago = lambda days: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86_400))  # noqa: E731
    for last, wanted in ((ago(366), True), (ago(364), False), ("2099-01-01T00:00:00Z", False), ("not a date", True)):
        store.set_fact(fact, last, instead_of=store.fact(fact))
        assert ("practice" in kinds()) is wanted, last
    member = {"id": "local", "role": "member"}
    monkeypatch.setattr("wardroom.api.identify", lambda request, access: member)
    assert "practice" not in kinds()
