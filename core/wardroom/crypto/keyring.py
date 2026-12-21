"""Keys in memory: loading, forgetting, replacing and destroying them, and the `Scope` that uses them.

Opening a scope may ask the KMS, so it waits; encrypting and decrypting with an open scope does not. What a scope can do
depends on the keyring's record of the user, not on the scope: when the user's keys are evicted, every scope already
handed out stops working in the same moment and says so (`KeysNotLoaded`).

A user's keys leave memory 15 minutes after they were last used, and an hour after they were loaded however busy they
are, so that a KMS that has withdrawn its permission is noticed. An open within the last minutes of that hour loads them
again, so a scope is good for several minutes at least from when it was opened.

A Keyring belongs to one event loop and one process. Code that cannot wait, on any thread, uses `open_now` and `key`, which
block while the KMS answers if the user's keys are not in memory; opening them beforehand avoids that. Other processes on the same key store are allowed: each `open` reads
the user's row again, so keys replaced or destroyed elsewhere are noticed there, and by a scope that is already open when
its hour is up at the latest.
"""
from __future__ import annotations

import asyncio
import enum
import hashlib
import hmac
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Coroutine, Sequence
from concurrent.futures import TimeoutError as TookTooLong

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from . import recovery, values
from .errors import (DecryptError, KeysDestroyed, KeysNotLoaded, KMSError, KMSRefused, KMSUnavailable, KeyStoreError, NoKeys,
                     PlaintextError, UnknownKey)
from .keystore import KeyStore
from .kms import KMS
from .values import RowId, pack

IDLE_SECONDS, MAX_AGE_SECONDS = 15 * 60, 60 * 60
ATTEMPTS = 8                    # at reading a consistent state while other processes change keys
NOW_SECONDS = 2.0               # how long `open_now` may keep everything else waiting
AWAY_SECONDS = 5.0              # after the KMS failed to answer it, between looks at whether it is back
RETRY_SECONDS = 60              # between attempts to renew keys that are still good, while the KMS is away
CHECK = "check:key-store"       # the context of the store's own test value; users' contexts start with "user:"
THREAD, PERSONAL = "thread", "personal"
log = logging.getLogger("wardroom")


class Mode(enum.Enum):
    OFF = "off"                    # writes plain text; still reads ciphertext, if there are keys, so that it can be turned off
    CONVERTING = "converting"      # writes ciphertext, reads both
    REQUIRED = "required"          # writes and accepts only ciphertext


class _DataKey:
    """A key that touches content, with the keys derived from it. The key itself is only kept inside the cipher."""
    __slots__ = ("id", "aead", "index", "name")

    def __init__(self, key_id: str, raw: bytes):
        self.id, self.aead = key_id, AESGCM(raw)
        self.index, self.name = (HKDF(hashes.SHA256(), 32, None, b"wardroom/" + use).derive(raw) for use in (b"blind-index/1", b"content-name/1"))


class _DataKeys:
    __slots__ = ("current", "by_id")

    def __init__(self) -> None:
        self.current: _DataKey | None = None
        self.by_id: dict[str, _DataKey] = {}


class _Loaded:
    """One user's unwrapped keys. Python cannot wipe memory; dropping every reference is as far as this goes."""
    __slots__ = ("user_id", "key_id", "aead", "loaded", "used", "renew_at", "scopes", "dead")

    def __init__(self, user_id: str, key_id: str, raw: bytes, now: float, renew_at: float):
        self.user_id, self.key_id, self.aead = user_id, key_id, AESGCM(raw)
        self.loaded = self.used = now
        self.renew_at = renew_at
        self.scopes: dict[tuple[str, str], _DataKeys] = {}
        self.dead = False

    def forget(self) -> None:
        self.dead, self.aead = True, None
        for keys in self.scopes.values():        # scopes hold on to these
            keys.current = None
            keys.by_id.clear()
        self.scopes.clear()


def data_key_aad(row_or: dict | sqlite3.Row, user_key_id: str) -> bytes:
    return pack("wardroom/data-key", "1", user_key_id, *(row_or[k] for k in ("key_id", "user_id", "kind", "scope_id")))


class Scope:
    """One thread, or one user's personal part. Made by `Keyring.open_thread` and `open_personal`; not to be kept longer
    than a request or a turn needs it."""
    __slots__ = ("_ring", "_loaded", "_keys", "_kind", "_id", "_mode")

    def __init__(self, ring: Keyring, loaded: _Loaded | None, keys: _DataKeys, kind: str, scope_id: str):
        self._ring, self._loaded, self._keys, self._kind, self._id, self._mode = ring, loaded, keys, kind, scope_id, ring.mode

    def __repr__(self) -> str:
        return f"Scope({self._kind} {self._id}, {self._mode.value})"

    def encrypt(self, table: str, row_id: RowId, column: str, text: str) -> str:
        """What to store. With encryption off that is the text itself (values.py has the one exception)."""
        if self._mode is Mode.OFF:
            if not isinstance(text, str):
                raise TypeError(f"{table}.{column}: only text is stored through a scope, not {type(text).__name__}")
            return values.protect_plain(text)
        key = self._current()
        return values.encrypt(key.id, key.aead, table, row_id, column, text)

    def decrypt(self, table: str, row_id: RowId, column: str, stored: str) -> str:
        """The text of a stored value, or an error. A NULL is not a value: whoever has a nullable column deals with it."""
        if not isinstance(stored, str):          # SQLite stores what it is given, whatever the column says
            raise DecryptError(f"{table}.{column} holds a {type(stored).__name__} where a stored text belongs")
        key_id = values.key_id_of(stored)
        if key_id is None:
            if self._mode is Mode.REQUIRED:
                raise PlaintextError(f"a value of {table}.{column} is not encrypted, and here everything has to be")
            return values.read_plain(stored)
        return values.decrypt(key_id, self._key(key_id, table, column).aead, table, row_id, column, stored)

    def convert(self, table: str, row_id: RowId, column: str, stored: str) -> str | None:
        """The stored value in the form it should have now, or None if it has it: for turning encryption on or off, and
        for moving to a new thread key. May be repeated and interrupted at will. Every value is decrypted on the way, also
        one that needs no change, so a finished pass has shown that all of it can be read."""
        text = self.decrypt(table, row_id, column, stored)       # in REQUIRED mode refuses plain text, rather than bless it
        key_id = values.key_id_of(stored)
        if self._mode is Mode.OFF:
            return None if key_id is None else values.protect_plain(text)
        return None if key_id == self._current().id else self.encrypt(table, row_id, column, text)

    def blind_index(self, field: str, value: str) -> str:
        """Stands in for a short string in a column that is looked up by equality. The same value gives the same index
        within this thread and field, and says nothing outside of it. Within it, equal values are visibly equal, so it is
        not for a field that has few possible values."""
        return value if self._mode is Mode.OFF else self._index(self._current(), field, value)

    def blind_indexes(self, field: str, value: str) -> list[str]:
        """Every form in which `value` may be in such a column, for `IN (...)`: under older thread keys, and as plain text
        while that is accepted."""
        self._touch()
        found = [self._index(k, field, value) for k in self._keys.by_id.values()]
        return found if self._mode is Mode.REQUIRED else [*found, value]

    def content_name(self, data: bytes) -> str:
        """A file name for a blob, by its content. A plain hash would tell anyone who can list the folder whether a file
        they know is in it. With encryption off it is that plain hash."""
        if self._mode is Mode.OFF:
            return hashlib.sha256(data).hexdigest()
        return hmac.new(self._current().name, data, hashlib.sha256).hexdigest()

    @staticmethod
    def _index(key: _DataKey, field: str, value: str) -> str:
        return hmac.new(key.index, pack(field, value), hashlib.sha256).hexdigest()

    def _touch(self) -> None:
        if self._loaded is not None:
            self._ring._touch(self._loaded)

    def _current(self) -> _DataKey:
        with self._ring.lock:
            self._touch()
            if self._keys.current is None:
                raise NoKeys(f"{self._kind} {self._id} has no key to encrypt with; open it with create=True")
            return self._keys.current

    def _key(self, key_id: str, table: str, column: str) -> _DataKey:
        with self._ring.lock:
            self._touch()
            if key_id not in self._keys.by_id and self._loaded is not None:
                self._ring._read_data_keys(self._loaded, self._kind, self._id)       # another process may have added it
                self._touch()
            key = self._keys.by_id.get(key_id)
        if key is None:
            raise UnknownKey(f"a value of {table}.{column} is encrypted with key {key_id}, which {self._kind} {self._id} does not have")
        return key


class Keyring:
    def __init__(self, mode: Mode, store: KeyStore | None = None, kms: KMS | None = None, *, previous: Sequence[KMS] = (),
                 recovery_key: bytes | None = None, idle_seconds: float = IDLE_SECONDS, max_age_seconds: float = MAX_AGE_SECONDS,
                 clock: Callable[[], float] = time.monotonic):
        """`previous` are KMSs that still unwrap but no longer wrap, while `rewrap_all` moves from one to another.
        `recovery_key` is the public half (recovery.py). Only with encryption off can store and KMS be left out."""
        if (store is None) != (kms is None) or (store is None and mode is not Mode.OFF):
            raise ValueError("encryption needs a key store and a KMS")
        if not 0 < idle_seconds <= max_age_seconds:
            raise ValueError("keys cannot stay longer unused than at all")
        self.mode, self._store, self._kms, self._previous, self._recovery = mode, store, kms, tuple(previous), recovery_key
        self._idle, self._max_age, self._clock = idle_seconds, max_age_seconds, clock
        self.on_forget: Callable[[str], None] | None = None      # told whose keys are gone or were replaced, to drop what was opened with them
        # Newest last. There are two while an older one, still held by open scopes, runs out.
        self._users: dict[str, list[_Loaded]] = {}
        self._loading: dict[str, asyncio.Task] = {}
        self._found: dict[str, tuple[_Loaded, _DataKeys]] = {}         # by key id, for `key`
        self.lock = threading.RLock()              # held while keys are looked at or changed, never while the KMS is asked
        self._away: KMSUnavailable | None = None        # since a caller that cannot wait found the KMS away
        self.patience = 0.0                        # longer than NOW_SECONDS while nothing else is waiting, as at the start
        self._asker: asyncio.AbstractEventLoop | None = None         # the loop on which such callers have it asked
        self._checked = False
        self._timer: asyncio.TimerHandle | None = None

    @property
    def store(self) -> KeyStore | None:
        return self._store

    def __repr__(self) -> str:
        return f"Keyring({self.mode.value}, {self._store!r}, {self._kms!r}, {len(self._users)} users loaded)"

    def scopes(self) -> set[tuple[str, str]]:
        return self._store.scopes() if self._store else set()

    def destroyed_threads(self) -> set[str]:
        return self._store.destroyed_threads() if self._store else set()

    # -- opening -----------------------------------------------------------------------------------------------------
    async def open_thread(self, user_id: str, thread_id: str, *, create: bool = False) -> Scope:
        """`user_id` is the thread's owner, whoever is looking at it. Keys are made only on request: a missing key where
        there should be one must show, and not be papered over with a new one."""
        return await self._open(user_id, THREAD, thread_id, create)

    async def open_personal(self, user_id: str, *, create: bool = False) -> Scope:
        return await self._open(user_id, PERSONAL, user_id, create)

    def open_now(self, user_id: str, kind: str, scope_id: str, *, create: bool = False) -> Scope:
        """`open_thread` or `open_personal` for code that cannot wait. Blocks if the KMS has to be asked, though not for
        long: a KMS that did not answer is not asked again for a few seconds."""
        for _ in range(ATTEMPTS):
            scope, loaded = self._ready(user_id, kind, scope_id, create)
            if scope is not None:
                return scope
            try:
                if self._away:
                    raise KMSUnavailable(str(self._away))
                try:
                    found = self._blocking(self._obtain(user_id, create))
                except KMSUnavailable as e:
                    self._look_for_it(e)
                    raise
                if found:
                    self._install(user_id, *found)
            except KMSUnavailable:
                self._keep(loaded)
        raise self._unsettled(user_id)

    def _blocking(self, asking: Coroutine):
        if all(getattr(k, "immediate", False) for k in (self._kms, *self._previous)):
            try:
                asking.send(None)                # it never waits, so it finishes in one step
            except StopIteration as done:
                return done.value
            asking.close()
            raise RuntimeError("a KMS that says it is immediate waited for something")

        # On a loop of its own, since the one of this thread, if any, is waiting right here. It is not waited for beyond the
        # time either: looking up a name can hang for much longer, and cannot be cancelled.
        answer = asyncio.run_coroutine_threadsafe(asking, self._asking_loop())
        try:
            return answer.result(self.patience or NOW_SECONDS)
        except TookTooLong:
            answer.cancel()
            raise KMSUnavailable(f"the KMS did not answer within {self.patience or NOW_SECONDS:.0f} seconds") from None

    def wait_for(self, asking: Coroutine):
        """The answer to something asked of the KMS, for tools that have no loop."""
        return self._blocking(asking)

    def cover(self) -> int:
        """Have every user key in the kit, if there is a new one. Returns how many were not. One that is refused does not
        stop the rest: it cannot be used anyhow, and is covered when it can."""
        if self._recovery is None or self._store is None:
            return 0
        left = [u for u in self._store.users() if recovery.for_kit(self._store.user(u)["recovery"], self._recovery) is None]
        done = 0
        for user_id in left:
            try:
                self._blocking(self._cover(user_id))
                done += 1
            except (KMSRefused, KeysDestroyed, NoKeys) as e:
                log.error("the key of namespace %s is not in the recovery kit, because it cannot be opened: %s", user_id, e)
        return done

    async def _cover(self, user_id: str) -> None:
        row = self._user_row(user_id)
        if row is not None:
            self._keep_covered(row, await self._unwrap_user_key(row))

    def _keep_covered(self, row: sqlite3.Row, raw: bytes) -> None:
        """Whenever a user key is opened: see that the kit has it, unharmed. Needs only the key itself, not the KMS."""
        if self._recovery is None or (recovery.for_kit(row["recovery"], self._recovery) and recovery.intact(row["recovery"], raw)):
            return
        self._store.set_recovery(row["user_id"], row["key_id"], recovery.cover(row["recovery"], self._recovery, row["key_id"].encode() + raw, raw, f"user:{row['user_id']}"),
                                 instead_of=(row["recovery"],))           # else somebody else was at it, and the next time will do

    def drop_older_kits(self) -> bool:
        """The one that is configured has been practised with: what was made for others is not needed any more. False if some of
        it had to stay, because the key it goes with is refused."""
        whole = True
        for user_id in self._store.users():
            row = self._user_row(user_id)
            try:
                raw = self._blocking(self._unwrap_user_key(row))
            except KMSRefused:
                whole = False
                continue
            whole &= self._store.set_recovery(user_id, row["key_id"], recovery.only(row["recovery"], self._recovery, raw), instead_of=(row["recovery"],))
        return whole

    def refuses(self, user_id: str) -> bool:
        """Whether the organization key does not open this user's key, and that is about this user alone. If it does open it,
        the kit has it afterwards."""
        try:
            self._blocking(self._cover(user_id))
            return False
        except KMSRefused as e:
            self._blocking(self._refused_altogether(e))
            return True

    def _asking_loop(self) -> asyncio.AbstractEventLoop:
        with self.lock:
            if self._asker is None:
                self._asker = asyncio.new_event_loop()
                threading.Thread(target=self._asker.run_forever, name="wardroom-keys", daemon=True).start()
            return self._asker

    def _look_for_it(self, e: KMSUnavailable) -> None:
        """Until it is back, nobody else is kept waiting to find out that it is not: one task looks, in the background."""
        async def look() -> None:
            try:
                while self._away:
                    await asyncio.sleep(AWAY_SECONDS)
                    try:
                        await self._unwrap(self._store.fact("check") or "", CHECK)
                    except KMSUnavailable:
                        continue
                    except KMSError:
                        pass                 # it answers, at least; what it says is for the callers to hear
                    return
            except Exception:
                log.exception("looking whether the KMS is back failed")
            finally:
                self._away = None            # whatever ended this: the next caller finds out for itself
        with self.lock:
            if self._away is None and not all(getattr(k, "immediate", False) for k in (self._kms, *self._previous)):
                self._away = e
                asyncio.run_coroutine_threadsafe(look(), self._asking_loop())

    def key(self, key_id: str) -> _DataKey:
        """The data key with this id, whoever's it is. The id is in every encrypted value, so a reader need not know which
        scope a row belongs to: the value is bound to its table, row and column all the same. Blocks like `open_now`."""
        for _ in range(ATTEMPTS):
            with self.lock:
                loaded, keys = self._found.get(key_id) or (None, None)
                if loaded is not None and self._alive(loaded) and key_id in keys.by_id:
                    loaded.used = self._clock()
                    return keys.by_id[key_id]
            row = self._store.data_key(key_id) if self._store else None
            if row is None:
                raise UnknownKey(f"there is no key {key_id}: it was destroyed, or the key store is not the one this was written with")
            self.open_now(row["user_id"], row["kind"], row["scope_id"])
            with self.lock:
                for loaded in self._users.get(row["user_id"], ()):
                    keys = loaded.scopes.get((row["kind"], row["scope_id"]))
                    if keys is not None and key_id in keys.by_id:
                        self._found[key_id] = (loaded, keys)
        raise self._unsettled(row["user_id"])

    async def _open(self, user_id: str, kind: str, scope_id: str, create: bool) -> Scope:
        for _ in range(ATTEMPTS):
            scope, loaded = self._ready(user_id, kind, scope_id, create)
            if scope is not None:
                return scope
            try:
                await self._load(user_id, create)
            except KMSUnavailable:
                self._keep(loaded)
        raise self._unsettled(user_id)

    def _keep(self, loaded: _Loaded | None) -> None:
        """The KMS is away, which the caller is handling: go on with the keys there are, if they are still good."""
        with self.lock:
            if loaded is None or not self._alive(loaded):
                raise
            loaded.renew_at = self._clock() + RETRY_SECONDS

    def _ready(self, user_id: str, kind: str, scope_id: str, create: bool) -> tuple[Scope | None, _Loaded | None]:
        """The scope, or None if the user's key has to be fetched first, with what is in memory of it."""
        for name in (user_id, scope_id):
            if not isinstance(name, str) or not name:
                raise ValueError("a scope needs the id of its owner and its own")
        if self._store is None:
            return Scope(self, None, _DataKeys(), kind, scope_id), None
        create = create and self.mode is not Mode.OFF
        with self.lock:                  # from reading the user's row to the return nothing else happens, so the row is still true
            for _ in range(ATTEMPTS):
                row = self._user_row(user_id)
                if row is None and not create:
                    return self._without_keys(user_id, kind, scope_id), None
                loaded = self._newest(user_id, row["key_id"]) if row else None
                if loaded is None or self._clock() >= loaded.renew_at:
                    return None, loaded
                keys = self._read_data_keys(loaded, kind, scope_id)
                if keys is None:
                    continue
                if keys.current is None:
                    if not create:
                        return self._without_keys(user_id, kind, scope_id), None
                    self._add_data_key(loaded, kind, scope_id, replacing=False)
                    continue
                self._touch(loaded)
                return Scope(self, loaded, keys, kind, scope_id), loaded
        raise self._unsettled(user_id)

    def _unsettled(self, user_id: str) -> KeyStoreError:
        return KeyStoreError(f"the keys of user {user_id} keep changing, or the key store contradicts itself")

    def _without_keys(self, user_id: str, kind: str, scope_id: str) -> Scope:
        """While plain text is accepted, a thread that was never encrypted can still be read."""
        if self.mode is Mode.REQUIRED:
            raise NoKeys(f"{kind} {scope_id} has no keys under user {user_id}")
        return Scope(self, None, _DataKeys(), kind, scope_id)

    def _user_row(self, user_id: str) -> sqlite3.Row | None:
        row = self._store.user(user_id)
        if row is not None and row["state"] != "active":
            self.evict(user_id)              # it may have been another process that destroyed them
            raise KeysDestroyed(f"the keys of user {user_id} were destroyed")
        return row

    # -- the user keys in memory -------------------------------------------------------------------------------------
    def _alive(self, loaded: _Loaded) -> bool:
        now = self._clock()
        if not loaded.dead and (now - loaded.used >= self._idle or now - loaded.loaded >= self._max_age):
            loaded.forget()
        return not loaded.dead

    def _touch(self, loaded: _Loaded) -> None:
        if not self._alive(loaded):
            raise KeysNotLoaded(f"the keys of user {loaded.user_id} are no longer in memory; open the scope again")
        loaded.used = self._clock()

    def _newest(self, user_id: str, key_id: str) -> _Loaded | None:
        return next((e for e in reversed(self._users.get(user_id, ())) if self._alive(e) and e.key_id == key_id), None)

    async def _load(self, user_id: str, create: bool) -> None:
        """One request to the KMS however many wait for it. It runs as a task of its own, so that a caller who gives up
        does not take it from the others."""
        task = self._loading.get(user_id)
        if task is None:
            task = asyncio.create_task(self._fetch(user_id, create))
            self._loading[user_id] = task
            task.add_done_callback(lambda t: self._loaded_or_failed(user_id, t))
        await asyncio.shield(task)

    def _loaded_or_failed(self, user_id: str, task: asyncio.Task) -> None:
        if self._loading.get(user_id) is task:
            del self._loading[user_id]
        if not task.cancelled():
            task.exception()                 # looked at, or asyncio complains when every caller has gone

    async def _fetch(self, user_id: str, create: bool) -> None:
        found = await self._obtain(user_id, create)
        if found is None:
            return                           # the user was just added; the caller reads the row again
        if self._loading.get(user_id) is not asyncio.current_task():
            raise KeysNotLoaded(f"the keys of user {user_id} were evicted while they were being loaded")
        self._install(user_id, *found)

    async def _obtain(self, user_id: str, create: bool) -> tuple[sqlite3.Row, bytes] | None:
        row = self._user_row(user_id)
        if row is None:
            if create:
                await self._add_user(user_id)
            return None
        try:
            raw = await self._unwrap_user_key(row)
            self._keep_covered(row, raw)
            return row, raw
        except KMSRefused as e:
            await self._refused_altogether(e)
            self.evict(user_id)              # also what is still in memory: the KMS no longer allows it
            raise

    async def answers(self) -> None:
        """KMSUnavailable unless the KMS is there and does what it is asked."""
        try:
            await self._unwrap(self._store.fact("check") or "", CHECK)
        except KMSRefused as e:
            await self._refused_altogether(e)

    async def _refused_altogether(self, e: KMSRefused) -> None:
        """If the KMS refuses the store's own test value as well, and the users added last, this is not about one user: an
        expired token, say, or a policy that was changed. That is put right without anybody's keys having to be forgotten
        meanwhile. (The test value alone says too little: like the oldest users' keys, it may need a version of the
        organization key that is not allowed any more.)"""
        others = [(self._store.fact("check"), CHECK), *((r["wrapped"], f"user:{r['user_id']}") for r in self._store.newest_users(3))]
        for wrapped, context in others:
            if wrapped is not None:
                try:
                    await self._unwrap(wrapped, context)
                    return
                except KMSUnavailable:
                    raise
                except KMSRefused:
                    pass
        raise KMSUnavailable(f"the KMS refuses everything it is asked: {e}") from None

    def _install(self, user_id: str, row: sqlite3.Row, raw: bytes) -> None:
        with self.lock:
            now = self._clock()
            renew_at = now + self._max_age - min(300.0, self._max_age / 4)
            self._users.setdefault(user_id, []).append(_Loaded(user_id, row["key_id"], raw, now, renew_at))
        self._plan_sweep()

    def _gone(self, user_id: str) -> None:
        if self.on_forget:
            self.on_forget(user_id)

    def evict(self, user_id: str) -> None:
        """Forget a user's keys now, in every open scope too, and drop what is being loaded. They can be loaded again: to
        keep a disabled user out, do not open scopes for them."""
        with self.lock:
            self._loading.pop(user_id, None)
            for loaded in self._users.pop(user_id, ()):
                loaded.forget()
        self._gone(user_id)

    def close(self) -> None:
        for user_id in {*self._users, *self._loading}:
            self.evict(user_id)
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._away = None
        if self._asker is not None:
            asker = self._asker

            def end() -> None:
                for task in asyncio.all_tasks(asker):
                    task.cancel()
                asker.call_soon(asker.stop)              # after they have ended
            asker.call_soon_threadsafe(end)
            self._asker = None

    def release(self) -> None:
        """`close`, and let go of the key store's file, which on Windows nobody else can move or replace until then."""
        self.close()
        if self._store is not None:
            self._store.close()

    def sweep(self) -> None:
        """Forget what has run out. Runs by itself while anything is loaded; without it an unused key would only be
        noticed to be too old when somebody next asks for it."""
        gone = []
        with self.lock:
            for user_id, entries in list(self._users.items()):
                entries[:] = [e for e in entries if self._alive(e)]
                if not entries:
                    del self._users[user_id]
                    gone.append(user_id)
            for key_id in [k for k, (loaded, _) in self._found.items() if loaded.dead]:
                del self._found[key_id]
        for user_id in gone:
            self._gone(user_id)

    def _plan_sweep(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return                           # `open_now` on another thread, or before there is a loop: the next load plans it
        if self._timer is not None:
            self._timer.cancel()             # it may be of a loop that is gone

        def turn() -> None:
            self._timer = None
            self.sweep()
            if self._users:
                self._plan_sweep()
        self._timer = loop.call_later(min(30.0, self._idle / 4), turn)

    # -- wrapping ----------------------------------------------------------------------------------------------------
    async def _unwrap(self, wrapped: str, context: str) -> bytes:
        """From whichever KMS wrapped it. If one that might have is away, the answer is that it is away."""
        away: KMSUnavailable | None = None
        refused: KMSRefused | None = None
        for kms in (self._kms, *self._previous):
            if kms.recognizes(wrapped):
                try:
                    return await kms.unwrap(wrapped, context)
                except KMSUnavailable as e:
                    away = away or e
                except KMSRefused as e:
                    refused = refused or e
        raise away or refused or KMSRefused("a user key was wrapped by a KMS that is not configured here")

    async def _unwrap_user_key(self, row: sqlite3.Row) -> bytes:
        raw = await self._unwrap(row["wrapped"], f"user:{row['user_id']}")
        prefix = row["key_id"].encode()          # the id is inside too: an older key of the same user is not this one
        if len(raw) != len(prefix) + 32 or not raw.startswith(prefix):
            raise KMSRefused(f"the stored key of user {row['user_id']} is not the key it is recorded as")
        return raw[len(prefix):]

    async def _wrap_user_key(self, user_id: str, key_id: str, raw: bytes) -> tuple[str, str | None]:
        """Wrapped by the KMS and for the recovery key. Read back before anything depends on it."""
        inner, context = key_id.encode() + raw, f"user:{user_id}"
        wrapped = await self._kms.wrap(inner, context)
        if await self._kms.unwrap(wrapped, context) != inner:
            raise KMSUnavailable("the KMS did not give back the key it had just wrapped")
        return wrapped, recovery.cover(None, self._recovery, inner, raw, context) if self._recovery else None

    async def _check_kms(self) -> None:
        """Before anything new is wrapped: is this the organization key that the store was started with? A wrong key file
        or key name would otherwise go unnoticed until the right one is put back, and then these users are unreadable."""
        if self._checked:
            return
        kept = self._store.fact("check")
        if kept is None:
            if self._store.users() and self._store.fact("check") is None:       # asked again: another process may just have made both
                raise KMSRefused("the key store has users but not the value that its organization key is checked with; it was changed")
            self._store.set_fact("check", await self._kms.wrap(os.urandom(32), CHECK), instead_of=None)
            kept = self._store.fact("check")         # another process may have been first
        await self._unwrap(kept, CHECK)
        self._checked = True

    def _still(self, wrapped: str) -> bool:
        """Whether the organization key is the one this was wrapped with a moment ago. With a file, whoever makes a new one also takes
        the earlier one away. Vault keeps every version, and is asked by nobody here to delete one."""
        return getattr(self._kms, "still", lambda _: True)(wrapped)

    async def _add_user(self, user_id: str) -> None:
        await self._check_kms()
        key_id, raw = secrets.token_hex(8), os.urandom(32)
        wrapped, recoverable = await self._wrap_user_key(user_id, key_id, raw)
        self._store.add_user(user_id, key_id, wrapped, recoverable, self._still)

    # -- thread and personal keys ------------------------------------------------------------------------------------
    def _read_data_keys(self, loaded: _Loaded, kind: str, scope_id: str) -> _DataKeys | None:
        """Bring what is in memory for this scope in line with the store. None, and the user's keys forgotten, if the store
        has meanwhile moved to another user key."""
        rows = self._store.data_keys(loaded.user_id, kind, scope_id)
        if any(r["user_key_id"] != loaded.key_id for r in rows):
            loaded.forget()
            return None
        keys = loaded.scopes.get((kind, scope_id)) or _DataKeys()
        fresh = {r["key_id"]: keys.by_id.get(r["key_id"]) or _DataKey(r["key_id"], self._open_data_key(loaded.aead, r)) for r in rows}
        keys.by_id.clear()
        keys.by_id.update(fresh)
        keys.current = next((fresh[r["key_id"]] for r in rows if r["current"]), None)
        if rows:
            loaded.scopes[kind, scope_id] = keys
        return keys

    @staticmethod
    def _open_data_key(user_key: AESGCM, row: sqlite3.Row) -> bytes:
        raw = values.unseal(user_key, row["wrapped"], data_key_aad(row, row["user_key_id"]))
        if raw is None or len(raw) != 32:
            raise DecryptError(f"key {row['key_id']} of {row['kind']} {row['scope_id']} does not unwrap: the key store was changed")
        return raw

    def _add_data_key(self, loaded: _Loaded, kind: str, scope_id: str, *, replacing: bool, key_id: str = "") -> str | None:
        key_id = key_id or secrets.token_hex(8)
        row = {"key_id": key_id, "user_id": loaded.user_id, "kind": kind, "scope_id": scope_id}
        wrapped = values.seal(loaded.aead, os.urandom(32), data_key_aad(row, loaded.key_id))
        added = self._store.add_data_key(loaded.user_id, kind, scope_id, loaded.key_id, key_id, wrapped, replacing=replacing)
        if added and replacing:
            self._gone(loaded.user_id)
        return key_id if added else None

    # -- replacing and destroying ------------------------------------------------------------------------------------
    def _needs_store(self) -> None:
        if self._store is None:
            raise ValueError("there are no keys: encryption is off and no key store was given")

    async def rotate_thread_key(self, user_id: str, thread_id: str) -> str:
        """New writes use a new key; what is there stays readable under the old one until `Scope.convert` has been over it."""
        return await self._rotate_data_key(user_id, THREAD, thread_id)

    def replace_thread_key_now(self, user_id: str, thread_id: str, key_id: str) -> None:
        """`rotate_thread_key` for tools that have no loop, with an id that the caller has written down before."""
        self._needs_store()
        for _ in range(ATTEMPTS):
            scope = self.open_now(user_id, THREAD, thread_id)
            if scope._loaded is None:
                raise NoKeys(f"thread {thread_id} has no key to replace")
            if self._add_data_key(scope._loaded, THREAD, thread_id, replacing=True, key_id=key_id):
                return
        raise self._unsettled(user_id)

    async def rotate_personal_key(self, user_id: str) -> str:
        return await self._rotate_data_key(user_id, PERSONAL, user_id)

    async def _rotate_data_key(self, user_id: str, kind: str, scope_id: str) -> str:
        self._needs_store()
        for _ in range(ATTEMPTS):
            scope = await self._open(user_id, kind, scope_id, False)
            if scope._loaded is None:
                raise NoKeys(f"{kind} {scope_id} has no key to replace")
            key_id = self._add_data_key(scope._loaded, kind, scope_id, replacing=True)
            if key_id is not None:
                for loaded in self._users.get(user_id, ()):
                    if self._alive(loaded) and (kind, scope_id) in loaded.scopes:
                        self._read_data_keys(loaded, kind, scope_id)
                return key_id
        raise self._unsettled(user_id)

    async def rotate_user_key(self, user_id: str) -> str:
        """A new user key, and every key under it wrapped again, in one transaction: a crash leaves the old state or the
        new. The thread keys are the same as before; if they may be known to somebody, they have to be replaced as well.
        Refused while an earlier recovery kit still opens this one: the new key cannot be wrapped for a kit whose public half
        is not at hand, so the only kit that is known to work would be of no more use for it."""
        self._needs_store()
        await self._check_kms()
        for _ in range(ATTEMPTS):
            row = self._user_row(user_id)
            if row is None:
                raise NoKeys(f"user {user_id} has no key to replace")
            before = await self._unwrap_user_key(row)
            self._keep_covered(row, before)          # also drops forms that are not known to be good
            was, row = row["key_id"], self._user_row(user_id)
            if row is None or row["key_id"] != was:
                continue                             # somebody else has just replaced it
            if recovery.other_kits(row["recovery"], self._recovery):
                raise KeyStoreError("The recovery kit in WARDROOM_RECOVERY_KEY has not been practised with since it replaced another, whose shares would not open the new key. "
                                    "Run `python -m wardroom.recovery_kit practise` first. Nothing was changed." if self._recovery else
                                    "There is a recovery kit for these keys, and WARDROOM_RECOVERY_KEY is not set. Set it as it is for Wardroom. Nothing was changed.")
            old, raw, key_id = AESGCM(before), os.urandom(32), secrets.token_hex(8)
            new = AESGCM(raw)
            wrapped, recoverable = await self._wrap_user_key(user_id, key_id, raw)

            def again(r: sqlite3.Row) -> str:
                return values.seal(new, self._open_data_key(old, r), data_key_aad(r, key_id))
            if self._store.replace_user_key(row, key_id, wrapped, recoverable, again, self._still):
                for loaded in self._users.get(user_id, ()):      # their thread keys are still right, so scopes stay open
                    if not loaded.dead and loaded.key_id == row["key_id"]:
                        loaded.key_id, loaded.aead = key_id, new
                self._gone(user_id)
                return key_id
        raise self._unsettled(user_id)

    async def rewrap_user(self, user_id: str) -> None:
        """The same user key under the newest organization key (and for the recovery key, if there is one now)."""
        self._needs_store()
        for _ in range(ATTEMPTS):
            row = self._user_row(user_id)
            if row is None:
                raise NoKeys(f"user {user_id} has no key to wrap again")
            raw = await self._unwrap_user_key(row)
            wrapped, _ = await self._wrap_user_key(user_id, row["key_id"], raw)
            if self._store.rewrap_user(user_id, row["key_id"], row["wrapped"], wrapped, None, self._still):
                self._keep_covered(row, raw)
                return
        raise self._unsettled(user_id)

    async def _under_older(self) -> tuple[list[str], bool]:
        """Users whose key is under an earlier version of the organization key, and whether the store's own test value is. Which
        version is the newest is learned by having something wrapped: Wardroom may not ask Vault about the key itself."""
        newest, older = await self._kms.wrap(os.urandom(32), CHECK), getattr(self._kms, "older", lambda *_: False)

        def behind(wrapped: str | None) -> bool:
            return wrapped is not None and (not self._kms.recognizes(wrapped) or older(wrapped, newest))
        rows = [r for r in map(self._store.user, self._store.users()) if r is not None]
        return [r["user_id"] for r in rows if behind(r["wrapped"])], behind(self._store.fact("check"))

    async def wrap_again(self, pause: float = 0.0) -> tuple[int, dict[str, str]]:
        """After the organization key was rotated: move what is under an earlier version of it to the newest. Each key is moved
        on its own, so this can be cut off at any point and goes on where it was. Returns how many were moved, and which are
        refused, and why; for those the earlier version is still needed. Raises when the KMS is away."""
        self._needs_store()
        todo, check = await self._under_older()
        if not todo and not check:
            return 0, {}
        log.info("the organization key was rotated: wrapping the keys of %d namespaces again", len(todo))
        done, refused = 0, {}
        for user_id in todo:
            try:
                await self.rewrap_user(user_id)
                done += 1
            except KMSRefused as e:
                await self._refused_altogether(e)            # an expired token says nothing about this key
                refused[user_id] = str(e)
            except (KeysDestroyed, NoKeys):
                pass                         # destroyed since the list was made
            if pause:
                await asyncio.sleep(pause)
        if check:
            try:
                await self._rewrap_check()
            except KMSRefused as e:
                refused["the store's own test value"] = str(e)
        return done, refused

    async def all_newest(self) -> bool:
        return await self._under_older() == ([], False)

    async def _rewrap_check(self) -> None:
        kept = self._store.fact("check")
        if kept is not None:
            value = await self._unwrap(kept, CHECK)
            wrapped = await self._kms.wrap(value, CHECK)
            if await self._kms.unwrap(wrapped, CHECK) != value:        # nobody new gets a key without it
                raise KMSUnavailable("the KMS did not give back the test value it had just wrapped")
            self._store.set_fact("check", wrapped, instead_of=kept)

    async def rewrap_all(self, before: float | None = None) -> dict[str, str]:
        """After the organization key was rotated, or moved to another KMS: every user key under the newest one. Give the
        time of the rotation as `before` (seconds since 1970), and a run that was cut off continues where it stopped.
        Raises when the KMS is away. Users that are refused are skipped and returned with the reason; as long as there are
        any, the old organization key is still needed."""
        self._needs_store()
        refused: dict[str, str] = {}
        for user_id in self._store.users(before):
            try:
                await self.rewrap_user(user_id)
            except KMSUnavailable:
                raise
            except KMSError as e:
                refused[user_id] = str(e)
            except (KeysDestroyed, NoKeys):
                pass                         # destroyed since the list was made
        await self._rewrap_check()
        return refused

    def destroy_user(self, user_id: str) -> None:
        """Nothing this user wrote can be read again, by anyone, from the moment this returns. Works without the KMS. Other
        processes notice at their next `open`; copies of the key store still have the keys."""
        self._needs_store()
        self._store.destroy_user(user_id)
        self.evict(user_id)

    def destroy_thread(self, user_id: str, thread_id: str) -> None:
        """The same for one thread."""
        self._needs_store()
        with self.lock:
            self._store.destroy_scope(user_id, THREAD, thread_id)
            for loaded in self._users.get(user_id, ()):
                keys = loaded.scopes.pop((THREAD, thread_id), None)
                if keys is not None:
                    keys.current = None
                    keys.by_id.clear()
        self._gone(user_id)
