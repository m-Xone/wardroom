"""Keys in memory and in the key store (crypto/keyring.py, keystore.py): loading, expiry, rotation, destruction."""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.crypto import (DecryptError, KeysDestroyed, KeysNotLoaded, KeyStore, KeyStoreError, Keyring, KMSError, KMSRefused,  # noqa: E402
                             KMSUnavailable, LocalKeyFile, Mode, NoKeys, UnknownKey, recovery, values)

from helpers_crypto import Clock, CountingKMS  # noqa: E402

PLACE = ("messages", "m1", "content")
CORE = str(Path(__file__).resolve().parents[1])
KEYS_AT = None                    # over PostgreSQL (conftest.py): the address of the database that stands for a key file
STORE = """
def KeyStore(path):
    from wardroom import crypto
    if "KEYS_URL" not in os.environ: return crypto.KeyStore(path)
    from wardroom.crypto.keyserver import ServerKeyStore
    from wardroom.postgres import Server
    return ServerKeyStore(Server(os.environ["KEYS_URL"]), path)
"""


def env_for(tmp_path) -> dict:
    return {**os.environ, "PYTHONPATH": CORE, **({"KEYS_URL": KEYS_AT(tmp_path / "keys.db")} if KEYS_AT else {})}


@pytest.fixture
def rig(tmp_path):
    class Rig:
        path, kms, clock = tmp_path / "keys.db", CountingKMS(), Clock()
        store = KeyStore(path)

        def ring(self, mode=Mode.REQUIRED, store=None, **options):
            return Keyring(mode, store or self.store, options.pop("kms", self.kms), clock=self.clock, **options)
    return Rig()


async def fill(ring, users=("u1",), threads=("a", "b", "c")):
    """Values under several users and threads, and how to read them all back with any keyring."""
    kept = {}
    for user in users:
        for thread in threads:
            scope = await ring.open_thread(user, f"{user}-{thread}", create=True)
            kept[user, f"{user}-{thread}"] = scope.encrypt(*PLACE, f"{user} {thread}")
        kept[user, None] = (await ring.open_personal(user, create=True)).encrypt(*PLACE, f"{user} personal")
    return kept


async def check(ring, kept):
    for (user, thread), stored in kept.items():
        scope = await (ring.open_thread(user, thread) if thread else ring.open_personal(user))
        assert scope.decrypt(*PLACE, stored) == f"{user} {thread.split('-')[1] if thread else 'personal'}"


# -- in memory ---------------------------------------------------------------------------------------------------------
def test_kept_while_used_then_forgotten(rig):
    async def go():
        kept = await fill(rig.ring())
        ring = rig.ring()
        rig.kms.unwraps = 0
        await check(ring, kept)
        await check(ring, kept)
        assert rig.kms.unwraps == 1                      # one user, one request, however many threads
        scope = await ring.open_thread("u1", "u1-a")
        for _ in range(3):
            rig.clock.now += 14 * 60                     # each use starts the quarter of an hour again
            scope.decrypt(*PLACE, kept["u1", "u1-a"])
        assert rig.kms.unwraps == 1
        rig.clock.now += 15 * 60
        for use in (lambda: scope.decrypt(*PLACE, kept["u1", "u1-a"]), lambda: scope.encrypt(*PLACE, "x"), lambda: scope.blind_index("f", "v"),
                    lambda: scope.blind_indexes("f", "v"), lambda: scope.content_name(b"")):
            with pytest.raises(KeysNotLoaded):
                use()
        await check(ring, kept)
        assert rig.kms.unwraps == 2
    asyncio.run(go())


def test_hard_maximum_age(rig):
    async def go():
        kept = await fill(rig.ring())
        ring = rig.ring()
        rig.kms.unwraps, begun = 0, rig.clock.now
        scope = await ring.open_thread("u1", "u1-a")
        while rig.clock.now < begun + 59 * 60:
            rig.clock.now += 60
            scope.decrypt(*PLACE, kept["u1", "u1-a"])
        newer = await ring.open_thread("u1", "u1-a")         # near the end an open loads again
        assert rig.kms.unwraps == 2
        rig.clock.now += 60
        with pytest.raises(KeysNotLoaded):
            scope.decrypt(*PLACE, kept["u1", "u1-a"])
        newer.decrypt(*PLACE, kept["u1", "u1-a"])
    asyncio.run(go())


def test_renewal_while_the_kms_is_away_or_refuses(rig):
    async def go():
        kept = await fill(rig.ring())
        ring = rig.ring()
        await check(ring, kept)
        for _ in range(4):
            rig.clock.now += 14 * 60
            rig.kms.away = True
            await check(ring, kept)                      # 56 minutes: still good, though it cannot be renewed
        count = rig.kms.unwraps
        await check(ring, kept)
        assert rig.kms.unwraps == count                  # and the KMS is not asked at every open
        rig.clock.now += 61
        rig.kms.away, rig.kms.refuse_context = False, "user:u1"
        scope = Keyring._newest(ring, "u1", rig.store.user("u1")["key_id"])
        assert scope is not None
        with pytest.raises(KMSRefused):
            await check(ring, kept)
        assert scope.dead and not ring._users
        rig.kms.refuse_context, rig.kms.away = "", True
        with pytest.raises(KMSUnavailable):
            await check(ring, kept)
        rig.kms.away = False
        await check(ring, kept)
    asyncio.run(go())


def test_forgotten_without_anybody_asking(tmp_path):
    async def go():
        ring = Keyring(Mode.REQUIRED, KeyStore(tmp_path / "k.db"), CountingKMS(), idle_seconds=0.08, max_age_seconds=10)
        await ring.open_thread("u", "t", create=True)
        loaded = ring._users["u"][0]
        await asyncio.sleep(0.3)
        assert loaded.dead and loaded.aead is None and not loaded.scopes and not ring._users and ring._timer is None
    asyncio.run(go())


def test_eviction_reaches_open_scopes(rig):
    async def go():
        ring = rig.ring()
        kept = await fill(ring, ("u1", "u2"))
        mine, other = await ring.open_thread("u1", "u1-a"), await ring.open_thread("u2", "u2-a")
        ring.evict("u1")
        with pytest.raises(KeysNotLoaded):
            mine.decrypt(*PLACE, kept["u1", "u1-a"])
        assert mine._keys.current is None and not mine._keys.by_id
        other.decrypt(*PLACE, kept["u2", "u2-a"])
        ring.close()
        with pytest.raises(KeysNotLoaded):
            other.encrypt(*PLACE, "x")
        await check(ring, kept)
    asyncio.run(go())


def test_one_request_for_many_callers(rig):
    async def go():
        kept = await fill(rig.ring())
        ring = rig.ring()
        rig.kms.unwraps, rig.kms.gate = 0, asyncio.Event()
        waiting = [asyncio.create_task(ring.open_thread("u1", f"u1-{t}")) for t in "abc" * 20]
        await asyncio.sleep(0.01)
        waiting[0].cancel()                              # the one that began it gives up; the others must not notice
        await asyncio.sleep(0.01)
        rig.kms.gate.set()
        found = await asyncio.gather(*waiting, return_exceptions=True)
        assert isinstance(found[0], asyncio.CancelledError) and rig.kms.unwraps == 1
        assert found[1].decrypt(*PLACE, kept["u1", "u1-b"]) == "u1 b"
        # A failure reaches everyone and is not remembered.
        ring.evict("u1")
        rig.kms.away = True
        found = await asyncio.gather(*(ring.open_thread("u1", "u1-a") for _ in range(5)), return_exceptions=True)
        assert all(isinstance(e, KMSUnavailable) for e in found) and rig.kms.unwraps == 2
        rig.kms.away = False
        await ring.open_thread("u1", "u1-a")
    asyncio.run(go())


def test_many_first_opens_make_one_key(rig):
    async def go():
        ring = rig.ring()
        scopes = await asyncio.gather(*(ring.open_thread("u1", "t", create=True) for _ in range(20)))
        assert len({values.key_id_of(s.encrypt(*PLACE, "x")) for s in scopes}) == 1
        assert len(rig.store.data_keys("u1", "thread", "t")) == 1
    asyncio.run(go())


def test_evicted_while_loading(rig):
    async def go():
        await fill(rig.ring())
        ring = rig.ring()
        rig.kms.gate = asyncio.Event()
        for act, error in ((ring.evict, KeysNotLoaded), (ring.destroy_user, (KeysNotLoaded, KeysDestroyed))):
            rig.kms.gate.clear()
            waiting = asyncio.create_task(ring.open_thread("u1", "u1-a"))
            await asyncio.sleep(0.01)
            act("u1")
            rig.kms.gate.set()
            with pytest.raises(error):
                await waiting
            assert not ring._users
    asyncio.run(go())


# -- whose keys --------------------------------------------------------------------------------------------------------
def test_missing_keys_and_owners(rig):
    async def go():
        ring = rig.ring()
        with pytest.raises(NoKeys):
            await ring.open_thread("u1", "t")
        await ring.open_thread("u1", "t", create=True)
        for open_it in (ring.open_thread("u1", "other"), ring.open_personal("u1"), ring.open_thread("u2", "t")):
            with pytest.raises(NoKeys):
                await open_it
        with pytest.raises(ValueError, match="another user"):
            await ring.open_thread("u2", "t", create=True)
        for bad in ("", None):
            with pytest.raises(ValueError):
                await ring.open_thread(bad, "t")
    asyncio.run(go())


@pytest.mark.sqlite_only
def test_changed_key_store_is_noticed(rig):
    """Somebody who can write to the key store, but has no organization key, exchanges what is in it."""
    async def go():
        kept = await fill(rig.ring(), ("u1", "u2"))
        raw = sqlite3.connect(rig.path, isolation_level=None)

        async def fails(sql, error=(DecryptError, KMSRefused, KeyStoreError)):
            raw.execute("BEGIN")
            raw.execute(sql)
            raw.execute("COMMIT")
            with pytest.raises(error):
                await check(rig.ring(), kept)
            raw.executescript(before)
            await check(rig.ring(), kept)
        before = "DELETE FROM users; DELETE FROM data_keys;" + "".join(
            line for line in raw.iterdump() if line.startswith(('INSERT INTO "users"', 'INSERT INTO "data_keys"')))
        await fails("UPDATE users SET wrapped=(SELECT wrapped FROM users WHERE user_id='u2')")
        await fails("UPDATE users SET key_id='0000000000000000'")
        await fails("UPDATE data_keys SET wrapped=(SELECT wrapped FROM data_keys WHERE scope_id='u1-b')")
        await fails("UPDATE data_keys SET scope_id=CASE scope_id WHEN 'u1-a' THEN 'x' WHEN 'u1-b' THEN 'u1-a' ELSE scope_id END")
        await fails("UPDATE data_keys SET user_key_id='0000000000000000'")
        await fails("UPDATE data_keys SET user_id='u1', user_key_id=(SELECT key_id FROM users WHERE user_id='u1') WHERE scope_id='u2-a'", NoKeys)
        raw.execute("UPDATE data_keys SET user_id='u1', user_key_id=(SELECT key_id FROM users WHERE user_id='u1') WHERE scope_id='u2-a'")
        with pytest.raises(DecryptError, match="key store was changed"):         # nor does the thief get to use it
            await rig.ring().open_thread("u1", "u2-a")
        raw.close()
    asyncio.run(go())


def test_an_older_user_key_put_back_is_noticed(rig):
    async def go():
        await fill(rig.ring())
        old = rig.store.user("u1")["wrapped"]
        await rig.ring().rotate_user_key("u1")
        rig.store._conn.execute("UPDATE users SET wrapped=?", (old,))
        with pytest.raises(KMSRefused, match="not the key it is recorded as"):
            await rig.ring().open_thread("u1", "u1-new", create=True)
        rig.store._conn.execute("DELETE FROM facts")
        with pytest.raises(KMSRefused, match="was changed"):
            await rig.ring().open_thread("u2", "u2-a", create=True)
    asyncio.run(go())


def test_the_wrong_organization_key_is_not_used_for_new_users(rig, tmp_path):
    async def go():
        await fill(rig.ring())
        with pytest.raises(KMSRefused):
            await rig.ring(kms=CountingKMS()).open_thread("new", "t", create=True)
        assert rig.store.user("new") is None
        store = KeyStore(tmp_path / "local.db")
        path = tmp_path / "org.key"
        await Keyring(Mode.REQUIRED, store, LocalKeyFile(path)).open_thread("u", "t", create=True)
        path.unlink()
        with pytest.raises(KMSRefused, match="missing"):
            await Keyring(Mode.REQUIRED, store, LocalKeyFile(path)).open_thread("new", "t", create=True)
        assert not path.exists()
    asyncio.run(go())


# -- rotation ----------------------------------------------------------------------------------------------------------
def test_thread_key_rotation(rig):
    async def go():
        ring, elsewhere = rig.ring(), rig.ring(store=KeyStore(rig.path))
        kept = await fill(ring)
        scope, far = await ring.open_thread("u1", "u1-a"), await elsewhere.open_thread("u1", "u1-a")
        new_id = await ring.rotate_thread_key("u1", "u1-a")
        await ring.rotate_personal_key("u1")
        await check(ring, kept)
        newer = scope.encrypt(*PLACE, "new")
        assert values.key_id_of(newer) == new_id != values.key_id_of(kept["u1", "u1-a"])
        assert far.decrypt(*PLACE, newer) == "new"       # another process, with the scope already open
        moved = scope.convert(*PLACE, kept["u1", "u1-a"])
        assert values.key_id_of(moved) == new_id and scope.decrypt(*PLACE, moved) == "u1 a" and scope.convert(*PLACE, moved) is None
        with pytest.raises(NoKeys):
            await ring.rotate_thread_key("u1", "nothing")
    asyncio.run(go())


def test_user_key_rotation(rig):
    async def go():
        ring, elsewhere = rig.ring(), rig.ring(store=KeyStore(rig.path))
        kept = await fill(ring, ("u1", "u2"))
        await check(elsewhere, kept)
        scope, old = await ring.open_thread("u1", "u1-a"), dict(rig.store.user("u1"))
        new_id = await ring.rotate_user_key("u1")
        row = rig.store.user("u1")
        assert row["key_id"] == new_id != old["key_id"] and row["wrapped"] != old["wrapped"]
        scope.decrypt(*PLACE, kept["u1", "u1-a"])
        kept["u1", "u1-d"] = (await ring.open_thread("u1", "u1-d", create=True)).encrypt(*PLACE, "u1 d")
        for r in (ring, elsewhere, rig.ring()):
            await check(r, kept)
    asyncio.run(go())


def test_user_key_rotation_fails_halfway(rig):
    async def go():
        ring = rig.ring()
        kept = await fill(ring)

        def there():
            return [tuple(r) for table in ("users ORDER BY user_id", "data_keys ORDER BY seq") for r in rig.store._rows(f"SELECT * FROM {table}")]
        before = there()
        real, seen = ring._open_data_key, []

        def failing(key, row):
            seen.append(row)
            if len(seen) == 3:
                raise RuntimeError("halfway")
            return real(key, row)
        ring._open_data_key = failing
        with pytest.raises(RuntimeError):
            await ring.rotate_user_key("u1")
        ring._open_data_key = real
        assert before == there()
        rig.kms.away_after = 1                           # the KMS goes away between the old key and the new
        with pytest.raises(KMSUnavailable):
            await ring.rotate_user_key("u1")
        rig.kms.away, rig.kms.away_after = False, None
        for r in (ring, rig.ring()):
            await check(r, kept)
    asyncio.run(go())


CRASH = """
import asyncio, os, sys
from pathlib import Path
from wardroom.crypto import Keyring, LocalKeyFile, Mode
""" + STORE + """
home = Path(sys.argv[1])
store = KeyStore(home / "keys.db")
ring = Keyring(Mode.REQUIRED, store, LocalKeyFile(home / "org.key"))
left = [int(sys.argv[3])]
class Conn:                                   # dies without a word before the n-th statement that writes
    def __init__(self, real): self.real = real
    def execute(self, sql, *args):
        if sql.split()[0] in ("UPDATE", "INSERT", "DELETE", "COMMIT"):
            if left[0] == 0:
                if "KEYS_URL" not in os.environ: self.real.execute("PRAGMA cache_spill=1")
                os._exit(9)
            left[0] -= 1
        return self.real.execute(sql, *args)
    def __getattr__(self, name): return getattr(self.real, name)
store._conn = Conn(store._conn)
what = sys.argv[2]
if what == "user": asyncio.run(ring.rotate_user_key("u1"))
elif what == "thread": asyncio.run(ring.rotate_thread_key("u1", "u1-a"))
elif what == "all": asyncio.run(ring.rewrap_all())
elif what == "destroy": ring.destroy_user("u1")
"""


@pytest.mark.parametrize("what", ["user", "thread", "all", "destroy"])
def test_killed_at_every_step(tmp_path, what):
    """A process that dies before each write in turn, and before the commit. Whatever is there afterwards is whole."""
    def ring():
        return Keyring(Mode.REQUIRED, KeyStore(tmp_path / "keys.db"), LocalKeyFile(tmp_path / "org.key"))
    kept = asyncio.run(fill(ring(), ("u1", "u2")))
    env, codes = env_for(tmp_path), []
    if what == "all":
        LocalKeyFile(tmp_path / "org.key").rotate()
    for step in range(40):
        done = subprocess.run([sys.executable, "-c", CRASH, str(tmp_path), what, str(step)], env=env, capture_output=True, text=True, timeout=60)
        codes.append(done.returncode)
        assert done.returncode in (0, 9), done.stderr
        if done.returncode == 0 and what == "destroy":
            with pytest.raises(KeysDestroyed):
                asyncio.run(check(ring(), kept))
            break
        asyncio.run(check(ring(), kept))
        if done.returncode == 0:
            break
    assert codes[-1] == 0 and len(codes) > 2


def test_moving_to_another_kms(rig):
    async def go():
        kept = await fill(rig.ring(), ("u1", "u2", "u3"))
        other = CountingKMS("b")
        ring = rig.ring(kms=other, previous=[rig.kms])
        started = time.time()
        time.sleep(0.02)
        other.away_after = 3                             # cut off in the second user
        with pytest.raises(KMSUnavailable):
            await ring.rewrap_all(started)
        other.away, other.away_after = False, None
        marks = {u: rig.store.user(u)["wrapped"].split(":")[0] for u in ("u1", "u2", "u3")}
        assert sorted(marks.values()) == ["fake-a", "fake-a", "fake-b"]
        for r in (ring, rig.ring(kms=other, previous=[rig.kms])):
            await check(r, kept)
        count = other.wraps
        assert await ring.rewrap_all(started) == {}
        assert other.wraps == count + 3                  # the two that were left, and the store's own test value
        only = rig.ring(kms=other)
        await check(only, kept)
        await only.open_thread("u4", "u4-a", create=True)
        with pytest.raises(KMSError):
            await check(rig.ring(), kept)                # the old one is of no more use
    asyncio.run(go())


def test_local_key_rotation(tmp_path):
    async def go():
        kms, store = LocalKeyFile(tmp_path / "org.key"), KeyStore(tmp_path / "k.db")
        ring = Keyring(Mode.REQUIRED, store, kms)
        kept = await fill(ring)
        new_id = kms.rotate()
        await check(Keyring(Mode.REQUIRED, store, kms), kept)
        assert await ring.rewrap_all() == {} and store.user("u1")["wrapped"].split(":")[2] == new_id
        await check(Keyring(Mode.REQUIRED, store, kms), kept)
    asyncio.run(go())


def test_a_kms_that_returns_rubbish_loses_nothing(rig):
    class Rubbish(CountingKMS):
        async def unwrap(self, wrapped, context):
            return b"x" * 48 if self.bad else await super().unwrap(wrapped, context)
        bad = False

    async def go():
        kms = Rubbish("b")
        kept = await fill(rig.ring())
        kms.bad = True
        ring = rig.ring(kms=kms, previous=[rig.kms])
        with pytest.raises(KMSUnavailable):
            await ring.rewrap_user("u1")
        with pytest.raises(KMSUnavailable):
            await ring.rotate_user_key("u1")
        await check(rig.ring(), kept)
    asyncio.run(go())


def test_recovery_without_the_kms(rig):
    private, public = recovery.generate()

    async def go():
        kept = await fill(rig.ring())
        assert rig.store.user("u1")["recovery"] is None
        ring = rig.ring(recovery_key=public)
        await ring.rewrap_all()                          # users from before there was a recovery key
        first = rig.store.user("u1")["recovery"]
        await rig.ring().rewrap_user("u1")               # and a run without one does not remove it
        assert rig.store.user("u1")["recovery"] == first
        await ring.rotate_user_key("u1")
        row = rig.store.user("u1")
        inner = recovery.unwrap(private, row["recovery"], "user:u1")
        # The lost KMS replaced by a new one: wrap what was recovered, and everything is readable.
        kms = CountingKMS("new")
        assert rig.store.rewrap_user("u1", row["key_id"], row["wrapped"], await kms.wrap(inner, "user:u1"), None)
        await check(rig.ring(kms=kms), kept)
    asyncio.run(go())


# -- destruction -------------------------------------------------------------------------------------------------------
def test_destroyed_user(rig):
    async def go():
        ring, elsewhere = rig.ring(), rig.ring(store=KeyStore(rig.path))
        kept = await fill(ring, ("u1", "u2"))
        await check(elsewhere, kept)
        scope, wrapped = await ring.open_thread("u1", "u1-a"), rig.store.user("u1")["wrapped"]
        inner = [r["wrapped"] for r in rig.store.data_keys("u1", "thread", "u1-a")]
        rig.kms.away = True                              # not needed for this
        ring.destroy_user("u1")
        ring.destroy_user("u1")
        rig.kms.away = False
        with pytest.raises(KeysNotLoaded):
            scope.decrypt(*PLACE, kept["u1", "u1-a"])
        for r in (ring, elsewhere, rig.ring()):
            for create in (False, True):                 # not made again under the old name either
                with pytest.raises(KeysDestroyed):
                    await r.open_thread("u1", "u1-a", create=create)
            await check(r, {k: v for k, v in kept.items() if k[0] == "u2"})
        for act in (ring.rotate_user_key("u1"), ring.rewrap_user("u1"), ring.rotate_thread_key("u1", "u1-a")):
            with pytest.raises(KeysDestroyed):
                await act
        assert await ring.rewrap_all() == {}
        content = rig.path.read_bytes() if rig.path.exists() else str([tuple(r) for t in ("users", "data_keys", "facts") for r in rig.store._rows(f"SELECT * FROM {t}")]).encode()
        assert all(w.encode() not in content for w in (wrapped, *inner))
        ring.destroy_user("never-had-keys")
        with pytest.raises(KeysDestroyed):
            await ring.open_thread("never-had-keys", "x", create=True)
    asyncio.run(go())


def test_destroyed_while_rotating(rig):
    async def go():
        ring = rig.ring()
        await fill(ring)
        for act in (ring.rotate_user_key, ring.rewrap_user):
            rig.kms.gate = asyncio.Event()
            waiting = asyncio.create_task(act("u1"))
            await asyncio.sleep(0.01)
            ring.destroy_user("u1")
            rig.kms.gate.set()
            with pytest.raises(KeysDestroyed):
                await waiting
            assert rig.store.user("u1")["wrapped"] is None
    asyncio.run(go())


def test_destroyed_thread(rig):
    async def go():
        ring = rig.ring()
        kept = await fill(ring)
        scope = await ring.open_thread("u1", "u1-a")
        ring.destroy_thread("u1", "u1-a")
        with pytest.raises(UnknownKey):
            scope.decrypt(*PLACE, kept["u1", "u1-a"])
        with pytest.raises(NoKeys):
            scope.encrypt(*PLACE, "x")
        with pytest.raises(NoKeys):
            await ring.open_thread("u1", "u1-a")
        await check(ring, {k: v for k, v in kept.items() if k[1] != "u1-a"})
    asyncio.run(go())


# -- the file ----------------------------------------------------------------------------------------------------------
@pytest.mark.sqlite_only
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_key_store_permissions(tmp_path):
    path = tmp_path / "keys" / "k.db"
    store = KeyStore(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    with store._change():
        store._conn.execute("INSERT INTO facts VALUES ('a', 'b')")
        assert [stat.S_IMODE(p.stat().st_mode) for p in path.parent.iterdir()] == [0o600, 0o600]     # with its journal
    store.close()
    path.chmod(0o644)
    KeyStore(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.sqlite_only
def test_not_a_key_store(tmp_path):
    with pytest.raises(KeyStoreError, match="missing"):
        KeyStore(tmp_path / "none.db", create=False)
    assert not (tmp_path / "none.db").exists()
    other = sqlite3.connect(tmp_path / "main.db")
    other.execute("PRAGMA journal_mode=WAL")
    other.execute("CREATE TABLE threads (id)")
    other.close()
    before = (tmp_path / "main.db").read_bytes()
    with pytest.raises(KeyStoreError, match="not a Wardroom key store"):
        KeyStore(tmp_path / "main.db")
    assert (tmp_path / "main.db").read_bytes() == before
    KeyStore(tmp_path / "k.db").close()
    raw = sqlite3.connect(tmp_path / "k.db")
    raw.execute("PRAGMA user_version=2")
    raw.close()
    with pytest.raises(KeyStoreError, match="newer"):
        KeyStore(tmp_path / "k.db")
    (tmp_path / "junk.db").write_bytes(b"junk" * 1000)
    with pytest.raises(KeyStoreError):
        KeyStore(tmp_path / "junk.db")


SHARED = """
import asyncio, os, sys
from pathlib import Path
from wardroom.crypto import Keyring, LocalKeyFile, Mode
""" + STORE + """
home, me = Path(sys.argv[1]), sys.argv[2]
async def go():
    ring = Keyring(Mode.REQUIRED, KeyStore(home / "keys.db"), LocalKeyFile(home / "org.key"))
    for i in range(12):
        both = await ring.open_thread("u1", f"t{i}", create=True)
        print(i, both.encrypt("messages", "m1", "content", f"t{i}"))
        await ring.open_thread(f"user-{me}", f"own-{me}-{i}", create=True)
        if i % 4 == int(me) % 4:
            await ring.rotate_user_key("u1")
            await ring.rotate_thread_key("u1", f"t{i}")
sys.stdin.readline()
asyncio.run(go())
"""


def test_processes_share_a_store(tmp_path):
    """Started together on an empty folder, creating the same keys and replacing them under each other."""
    env = env_for(tmp_path)
    running = [subprocess.Popen([sys.executable, "-c", SHARED, str(tmp_path), str(n)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env=env) for n in range(4)]
    for p in running:
        p.stdin.write("\n")
        p.stdin.flush()
    results = [p.communicate(timeout=120) for p in running]
    assert all(p.returncode == 0 for p in running), [e for _, e in results]

    async def go():
        ring, count = Keyring(Mode.REQUIRED, KeyStore(tmp_path / "keys.db"), LocalKeyFile(tmp_path / "org.key")), 0
        for out, _ in results:
            for line in out.splitlines():
                i, stored = line.split()
                assert (await ring.open_thread("u1", f"t{i}")).decrypt(*PLACE, stored) == f"t{i}"
                count += 1
        assert count == 48
    asyncio.run(go())


def test_threads_share_a_store(tmp_path):
    store, errors = KeyStore(tmp_path / "keys.db"), []
    kms = LocalKeyFile(tmp_path / "org.key")

    def work(n):
        try:
            async def go():
                ring = Keyring(Mode.REQUIRED, store, kms)
                for i in range(15):
                    scope = await ring.open_thread("u1", f"t{i}", create=True)
                    assert scope.decrypt(*PLACE, scope.encrypt(*PLACE, "x")) == "x"
                    if i % 5 == n:
                        await ring.rotate_user_key("u1")
            asyncio.run(go())
        except BaseException as e:
            errors.append(e)
    threads = [threading.Thread(target=work, args=(n,)) for n in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and len(store._rows("SELECT * FROM data_keys")) == 15


def test_no_key_bytes_anywhere(rig, tmp_path, monkeypatch, caplog, capfd):
    """Every random 32 bytes the package draws is a key. None of them may be in a file, a log, a repr or an error."""
    caplog.set_level(logging.DEBUG)
    keys, real = [], os.urandom

    def urandom(n):
        raw = real(n)
        if n == 32:
            keys.append(raw)
        return raw
    monkeypatch.setattr(os, "urandom", urandom)
    private, public = recovery.generate()

    async def go():
        ring, told = rig.ring(recovery_key=public), []
        kept = await fill(ring)
        await ring.rotate_user_key("u1")
        await ring.rotate_thread_key("u1", "u1-a")
        await ring.rewrap_all()
        scope = await ring.open_thread("u1", "u1-a")
        told += [repr(x) for x in (ring, scope, rig.store, scope._loaded, scope._keys, scope._keys.current)]
        told += [scope.blind_index("f", "v"), scope.content_name(b"x"), *kept.values(), scope.encrypt(*PLACE, "x")]
        for bad in ("wr-enc:1:0:A", "x", kept["u1", "u1-b"]):
            with pytest.raises(DecryptError) as e:
                scope.decrypt(*PLACE, bad)
            told.append(repr(e.value))
        ring.destroy_thread("u1", "u1-b")
        out = capfd.readouterr()
        told += [caplog.text, out.out, out.err]
        return "\n".join(told).encode() + b"".join(p.read_bytes() for p in tmp_path.iterdir())
    everything = asyncio.run(go())
    assert len(keys) >= 7
    for key in (*keys, private):
        for form in (key, key.hex().encode(), base64.b64encode(key)[:42], base64.urlsafe_b64encode(key)[:42], repr(key).encode()):
            assert form not in everything


# -- for code that cannot wait -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("in_a_loop", [True, False])
def test_opened_without_waiting(rig, tmp_path, in_a_loop):
    """On the thread of a running loop, which is where most of it is called, and on one without."""
    def go(kms):
        ring = rig.ring(kms=kms, store=KeyStore(tmp_path / f"{type(kms).__name__}{in_a_loop}.db"))
        with pytest.raises(NoKeys):
            ring.open_now("u1", "thread", "a")
        stored = ring.open_now("u1", "thread", "a", create=True).encrypt(*PLACE, "x")
        key_id = values.key_id_of(stored)
        for _ in range(3):
            assert values.decrypt(key_id, ring.key(key_id).aead, *PLACE, stored) == "x"
            rig.clock.now += 20 * 60             # long enough for the key to have left memory
        with pytest.raises(UnknownKey):
            ring.key("0" * 16)
        return ring, key_id

    async def inside(kms):
        return go(kms)
    rig.kms.unwraps = 0
    for kms in (rig.kms, LocalKeyFile(tmp_path / f"key{in_a_loop}.json")):
        ring, key_id = asyncio.run(inside(kms)) if in_a_loop else go(kms)
    ring.destroy_thread("u1", "a")
    with pytest.raises(UnknownKey):
        ring.key(key_id)


def test_a_key_that_ran_out_is_asked_for_again(rig):
    ring = rig.ring()
    key_id = values.key_id_of(ring.open_now("u1", "thread", "a", create=True).encrypt(*PLACE, "x"))
    ring.key(key_id)
    asked = rig.kms.unwraps
    for _ in range(4):
        rig.clock.now += 14 * 60
        ring.key(key_id)
    assert rig.kms.unwraps == asked
    rig.clock.now += 14 * 60                     # used all the time, and an hour old
    ring.key(key_id)
    assert rig.kms.unwraps == asked + 1
    rig.clock.now += 15 * 60
    rig.kms.refuse_context = "user:u1"
    with pytest.raises(KMSRefused):
        ring.key(key_id)


def test_a_kms_that_refuses_everything_makes_nobody_forget_anything(rig):
    """An expired token, or a policy that was changed: not about this user, and put right without anybody's doing here."""
    ring = rig.ring()
    key_id = values.key_id_of(ring.open_now("u1", "thread", "a", create=True).encrypt(*PLACE, "x"))
    rig.clock.now += 14 * 60
    ring.key(key_id)
    rig.clock.now += 14 * 60
    ring.key(key_id)
    rig.clock.now += 14 * 60
    ring.key(key_id)
    rig.clock.now += 14 * 60                     # time to renew, while what is in memory is still good
    rig.kms.refuse = True
    assert ring.open_now("u1", "thread", "a") and ring.key(key_id)
    rig.clock.now += 14 * 60
    with pytest.raises(KMSUnavailable, match="refuses everything"):
        ring.key(key_id)
    ring.close()


def test_a_kms_that_is_away_is_not_asked_by_every_caller(rig, monkeypatch):
    from wardroom.crypto import keyring
    monkeypatch.setattr(keyring, "AWAY_SECONDS", 0.3)
    ring = rig.ring()
    key_id = values.key_id_of(ring.open_now("u1", "thread", "a", create=True).encrypt(*PLACE, "x"))
    rig.clock.now += 3600
    rig.kms.away, asked = True, rig.kms.unwraps
    for _ in range(50):
        with pytest.raises(KMSUnavailable):
            ring.key(key_id)
    assert rig.kms.unwraps == asked + 1
    rig.kms.away = False
    until = time.monotonic() + 5
    while ring._away and time.monotonic() < until:
        time.sleep(0.02)
    assert ring.key(key_id).id == key_id
    ring.close()


def test_a_kms_that_does_not_answer_holds_nobody_up_for_long(rig, monkeypatch):
    from wardroom.crypto import keyring
    ring = rig.ring()
    ring.open_now("u1", "thread", "a", create=True)
    monkeypatch.setattr(keyring, "NOW_SECONDS", 0.2)           # not before: a slow machine takes longer to make a key
    rig.clock.now += 3600
    unwrap = rig.kms.unwrap

    async def silent(wrapped, context):
        await asyncio.sleep(3600)
        return await unwrap(wrapped, context)
    rig.kms.unwrap = silent
    began = time.monotonic()
    with pytest.raises(KMSUnavailable):
        ring.open_now("u1", "thread", "a")
    assert time.monotonic() - began < 5


def test_used_from_many_threads_at_once(rig):
    ring = rig.ring()
    kept = {n: ring.open_now(f"u{n % 3}", "thread", f"t{n}", create=True).encrypt(*PLACE, str(n)) for n in range(12)}
    wrong = []

    def work(seed):
        for i in range(150):
            n = (seed + i) % 12
            key_id = values.key_id_of(kept[n])
            try:
                if values.decrypt(key_id, ring.key(key_id).aead, *PLACE, kept[n]) != str(n):
                    wrong.append(n)
                if i % 10 == seed % 10:
                    ring.evict(f"u{n % 3}")
            except Exception as e:
                wrong.append(repr(e))
    threads = [threading.Thread(target=work, args=(s,)) for s in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wrong == []


def test_a_name_that_takes_forever_to_look_up_holds_nobody_up(rig, monkeypatch):
    """Which cannot be cancelled: it goes on in a thread of its own."""
    from wardroom.crypto import keyring
    ring = rig.ring()
    ring.open_now("u1", "thread", "a", create=True)
    monkeypatch.setattr(keyring, "NOW_SECONDS", 0.2)
    rig.clock.now += 3600

    async def looking_up(wrapped, context):
        await asyncio.get_running_loop().run_in_executor(None, time.sleep, 3)
    rig.kms.unwrap = looking_up
    began = time.monotonic()
    for _ in range(20):
        with pytest.raises(KMSUnavailable):
            ring.open_now("u1", "thread", "a")
    assert time.monotonic() - began < 2.9                    # the first look-up is still going on


def test_two_that_begin_with_one_empty_store_at_once(rig, tmp_path):
    for n in range(12):
        store, wrong = KeyStore(tmp_path / f"new{n}.db"), []
        rings, ready = [rig.ring(store=store) for _ in range(4)], threading.Barrier(4)

        def begin(k):
            ready.wait()
            try:
                rings[k].open_now(f"u{k}", "thread", f"t{k}", create=True)
            except Exception as e:
                wrong.append(e)
        threads = [threading.Thread(target=begin, args=(k,)) for k in range(4)]
        [t.start() for t in threads], [t.join() for t in threads]
        assert wrong == []


def test_a_store_that_another_process_has_just_begun_is_not_a_changed_one(rig):
    """It looks for the test value, finds none, and by the time it looks for users there are some."""
    first, second, fact = rig.ring(), rig.ring(), rig.store.fact
    asked = []

    def late(name):
        asked.append(name)
        if len(asked) == 1:
            found = fact(name)
            rig.store.fact = fact
            first.open_now("u1", "thread", "a", create=True)
            rig.store.fact = late
            return found
        return fact(name)
    rig.store.fact = late
    assert second.open_now("u2", "thread", "b", create=True)


def test_looking_for_the_kms_survives_any_error(rig, monkeypatch):
    from wardroom.crypto import keyring
    monkeypatch.setattr(keyring, "AWAY_SECONDS", 0.05)
    ring = rig.ring()
    ring.open_now("u1", "thread", "a", create=True)
    rig.clock.now += 3600
    rig.kms.away = True
    fact = rig.store.fact
    rig.store.fact = lambda name: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked"))
    with pytest.raises(KMSUnavailable):
        ring.open_now("u1", "thread", "a")
    time.sleep(0.3)
    rig.kms.away, rig.store.fact = False, fact
    until = time.monotonic() + 5
    while ring._away and time.monotonic() < until:
        time.sleep(0.02)
    assert ring.open_now("u1", "thread", "a")
    ring.close()


def test_the_test_value_being_refused_does_not_mean_everything_is(rig):
    """An organization key whose oldest versions are not allowed any more refuses it, and the oldest users."""
    ring = rig.ring()
    for user in ("u1", "u2"):
        ring.open_now(user, "thread", user, create=True)
    unwrap = rig.kms.unwrap

    async def old_ones_refused(wrapped, context):
        if context != "user:u2":
            raise KMSRefused("no")
        return await unwrap(wrapped, context)
    rig.kms.unwrap = old_ones_refused
    rig.clock.now += 3600
    with pytest.raises(KMSRefused):
        ring.open_now("u1", "thread", "u1")
    assert ring.open_now("u2", "thread", "u2")
    ring.close()


def test_more_patience_while_nothing_else_is_waiting(rig, monkeypatch):
    from wardroom.crypto import keyring
    monkeypatch.setattr(keyring, "NOW_SECONDS", 0.1)
    wrap = rig.kms.wrap

    async def slow(key, context):
        await asyncio.sleep(0.2)
        return await wrap(key, context)
    rig.kms.wrap = slow
    ring = rig.ring()
    ring.patience = 10
    assert ring.open_now("u1", "thread", "a", create=True)
    ring.close()
