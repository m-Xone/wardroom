"""The way back when the organization key is lost: with the KMS gone, or its key deleted.

    python -m wardroom.recovery_kit create       five shares for five people, and the setting that puts the kit in use
    python -m wardroom.recovery_kit practise     try it with three of them, on a copy. Nothing in use is changed
    python -m wardroom.recovery_kit restore      with three of them, put every key under the organization key that is configured now

Every namespace key is wrapped a second time for the public half of a recovery key (crypto/recovery.py), which is in the
configuration: WARDROOM_RECOVERY_KEY. The private half exists only as shares on paper (crypto/shares.py), and in memory for
as long as `practise` and `restore` take. The key store is still needed; so are backups of it.

A shared install lets nobody in until a kit has been practised with: one that was never tried is not a way back.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import secrets
import shutil
import signal
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Callable

from .crypto import CryptoError, DecryptError, KeyStore, Keyring, Mode, recovery, shares, values
from .crypto.keyring import CHECK, PERSONAL, data_key_aad
from .crypto.kms import InMemory
from .upgrade import DatabaseError

log = logging.getLogger("wardroom")
INSTALL = "@install"           # as in sealing.py, which needs this module
FOLDER = "wardroom-practice-"
PRACTISED = "practised:"        # a fact of the key store, with the fingerprint of the kit: when it was last tried
CLEAR = "\033[2J\033[3J\033[H"  # the screen, and what can be scrolled back to


def setting(public: bytes) -> str:
    """With a checksum: a wrong letter would otherwise make a kit that nobody holds shares of."""
    return base64.b64encode(public + _sum(public)).decode("ascii")


def _sum(public: bytes) -> bytes:
    return hashlib.sha256(b"wardroom/recovery-setting\0" + public).digest()[:4]


def from_setting(text: str) -> bytes:
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raw = b""
    if len(raw) != 36 or _sum(raw[:32]) != raw[32:]:
        raise ValueError("WARDROOM_RECOVERY_KEY is not what `python -m wardroom.recovery_kit create` printed: something was mistyped or left out")
    return raw[:32]


def practised(store: KeyStore, public: bytes) -> str | None:
    """When this kit was last tried, or None."""
    return store.fact(PRACTISED + recovery.fingerprint(public))


def older_kit(store: KeyStore, public: bytes) -> str | None:
    """When another kit was last tried, if this one never was."""
    return None if practised(store, public) else max(store.facts(PRACTISED).values(), default=None)


class NotAll(CryptoError):
    """Some namespaces cannot be brought back. `lost` says which, and why."""

    def __init__(self, lost: list[tuple[str, str]]):
        super().__init__(f"{len(lost)} namespaces cannot be brought back with this kit:\n  " + "\n  ".join(f"{who}: {why}" for who, why in lost[:20]))
        self.lost = lost


def look(store: KeyStore, private: bytes) -> tuple[list[tuple[sqlite3.Row, bytes]], list[tuple[str, str]]]:
    """What the kit opens, and what it does not. Each key is tried on the data keys below it, since anybody can wrap something
    for a public key."""
    found, lost = [], []
    for user_id in store.users():
        row = store.user(user_id)
        if row is None or row["state"] != "active":
            continue
        try:
            if not recovery.forms(row["recovery"]):
                raise DecryptError("it was made before the kit was in use")
            inner = recovery.unwrap(private, row["recovery"], f"user:{user_id}")
            prefix = row["key_id"].encode()
            if len(inner) != len(prefix) + 32 or not inner.startswith(prefix):
                raise DecryptError("what the kit has is not its key")
            key = values.AESGCM(inner[len(prefix):])
            if any(values.unseal(key, k["wrapped"], data_key_aad(k, k["user_key_id"])) is None for k in store.all_data_keys(user_id)):
                raise DecryptError("what the kit has does not open what is under it")
            found.append((row, inner))
        except DecryptError as e:
            lost.append((user_id, str(e)))
    return found, lost


def recover(store: KeyStore, private: bytes, kms, without: int = 0) -> int:
    """Every namespace key that the kit opens, under `kms`: all at once or none. `without` is how many may be left behind, and
    has to be exactly how many are. They stay under the key that was lost, so they rest and everything else can be used.
    Returns how many namespaces came back."""
    found, lost = look(store, private)
    if len(lost) != without or not found:
        raise NotAll(lost)
    ring = Keyring(Mode.REQUIRED, store, kms)
    ring.patience = 30.0
    try:
        def wrap(inner: bytes, context: str) -> str:
            async def both() -> str:
                wrapped = await kms.wrap(inner, context)
                if await kms.unwrap(wrapped, context) != inner:
                    raise DecryptError("the organization key does not open what it has just closed")
                return wrapped
            return ring.wait_for(both())
        new = [(row["user_id"], row["key_id"], row["wrapped"], wrap(inner, f"user:{row['user_id']}")) for row, inner in found]
        store.replace_wrapping(new, wrap(os.urandom(32), CHECK))
        if any(who == INSTALL for who, _ in lost):       # events for everybody were under it, and nothing starts without one
            store.forget_user(INSTALL)
            ring.open_now(INSTALL, PERSONAL, INSTALL, create=True)
    finally:
        ring.close()
    return sum(not row["user_id"].startswith("@") for row, _ in found)         # one is the install's own


def try_out(home: Path, store_path: Path, private: bytes) -> int:
    """A recovery from beginning to end: the keys are brought back in a copy of the key store, and every value of the database
    and the history is opened with them. The organization key of the copy is in memory only, so if this is killed, what is
    left behind opens nothing. Returns how many namespaces there are."""
    from . import sealing
    with tempfile.TemporaryDirectory(prefix=FOLDER) as folder, closing(sqlite3.connect(home / "wardroom.db", isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        for again in (False, True):
            conn.execute("BEGIN")                        # the database as it is now, and then the keys: there may be newer ones, but none is missing
            try:
                state = sealing.state_of(conn)
                if state.get("state") != "on":
                    raise DatabaseError("The database is not encrypted yet. Start Wardroom once before practising.")
                copy = Path(folder) / f"keys-{int(again)}.db"
                _copy(store_path, copy)
                with closing(KeyStore(copy, create=False)) as store:
                    kms = InMemory()
                    count = recover(store, private, kms)
                    ring = Keyring(Mode.REQUIRED, store, kms)
                    try:
                        _, _, said = sealing.damaged(conn, sealing.Seal(conn, ring), home, state["columns"], {})
                    finally:
                        ring.close()
            finally:
                conn.execute("ROLLBACK")
            if not said:
                return count             # (else a thread may just have been deleted, and its key with it)
        raise DatabaseError("The keys came back, but not everything opens with them:\n  " + sealing.some(said) + "\nIf that is damage, `python -m wardroom.sealing repair` "
                            "sets it aside. Then practise again. It would not stop a restore.")


def _copy(source: Path, target: Path) -> None:
    """A whole and consistent copy of a database that may be in use, closed to others from the beginning."""
    os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    with closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as a, closing(sqlite3.connect(target)) as b:
        a.backup(b)


# ---------------------------------------------------------------------- with people
def create(ask: Callable[[str], str], say: Callable[[str], None]) -> bytes:
    public, five = shares.make()
    say(f"{CLEAR}You are making a recovery kit: {shares.SHARES} shares, for {shares.SHARES} people. Any {shares.NEEDED} of them together can open everything in Wardroom, "
        "so they should not be its administrators, and should keep their share on paper and away from computers.\n"
        "Each share is shown once, to its holder alone, who writes it down and types it in again.")
    for n, share in enumerate(five, 1):
        ask(f"\nShare {n} of {shares.SHARES}. Hand over to its holder. Nobody else should see the screen. Press Enter to show it. ")
        while True:
            ask(f"{CLEAR}Share {n} of {shares.SHARES}:\n\n    {share}\n\nWrite it down exactly. Press Enter when you have; it will not be shown again after you confirm it. ")
            typed = ask(f"{CLEAR}Type share {n} from your paper: ")
            if shares.same(typed, share):
                break
            ask("That is not the same. Press Enter to see the share again. ")
        say(f"{CLEAR}Share {n} is confirmed.")
    say(f"\nAll {shares.SHARES} shares are confirmed. The key itself was not kept. Put the kit in use with this setting, which is not a secret, and start Wardroom:\n\n"
        f"    WARDROOM_RECOVERY_KEY={setting(public)}\n\nThen run `python -m wardroom.recovery_kit practise` with three of the holders. On a shared install nobody can sign in "
        "before that.")
    return public


def gather(public: bytes, ask: Callable[[str], str], say: Callable[[str], None]) -> bytes:
    """The private key, from three holders who type their shares one after another."""
    given: list[str] = []
    while len(given) < shares.NEEDED:
        typed = ask(f"Share {len(given) + 1} of {shares.NEEDED}, any of the {shares.SHARES}: ")
        try:
            shares.check(typed, public, given)
        except shares.BadShare as e:
            say(f"{CLEAR}{e}. Type it again.")
            continue
        given.append(typed)
        say(CLEAR + f"{len(given)} of {shares.NEEDED} shares are in.")
    return shares.join(given, public)


def main(argv: list[str], ask: Callable[[str], str] = input, say: Callable[[str], None] = print) -> int:
    from . import config
    changed = False
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if argv not in (["create"], ["practise"], ["restore"]):
        say("usage: python -m wardroom.recovery_kit create | practise | restore")
        return 2
    try:
        if argv == ["create"]:
            create(ask, say)
            return 0
        cfg = config.load()
        wanted = cfg.encryption
        if wanted is None or wanted.recovery_key is None:
            raise DatabaseError("WARDROOM_ENCRYPTION and WARDROOM_RECOVERY_KEY have to be set as they are for Wardroom.")
        path = wanted.store_path(cfg.home)
        if not path.exists():
            raise DatabaseError(f"There is no key store at {path}. If it was lost, put its newest backup there: the kit opens it, and does not replace it. "
                                "If this is a new install, start Wardroom once first.")
        for left in Path(tempfile.gettempdir()).glob(f"{FOLDER}*"):
            shutil.rmtree(left, ignore_errors=True)          # of a practice that was killed
        private = gather(wanted.recovery_key, ask, say)
        if argv == ["practise"]:
            _practise(cfg, path, private, say)
        else:
            was = _wrapping(path)
            try:
                _restore(cfg, path, private, ask, say)
            finally:
                changed = _wrapping(path) != was
    except (CryptoError, DatabaseError, ValueError, sqlite3.Error, OSError) as e:
        log.error("%s", e)
        return 1
    except (KeyboardInterrupt, EOFError):
        say(CLEAR + "Stopped. " + ("The keys had been restored already, so they are under the organization key that is configured now." if changed else "Nothing was changed."))
        return 1
    return 0


def _practise(cfg, path: Path, private: bytes, say: Callable[[str], None]) -> None:
    wanted = cfg.encryption
    count = try_out(cfg.home, path, private)
    with closing(KeyStore(path, create=False)) as store:
        store.set_fact(PRACTISED + recovery.fingerprint(wanted.recovery_key), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), instead_of=practised(store, wanted.recovery_key))
        ring = Keyring(Mode.REQUIRED, store, wanted.kms(cfg.home), recovery_key=wanted.recovery_key)
        ring.patience = 30.0
        try:
            ring.drop_older_kits()
        except CryptoError as e:
            log.warning("The kit before this one still works as well, because the organization key could not be used just now: %s", e)
        finally:
            ring.close()
    say(f"It works: with these three shares and the key store alone, the keys of {count} namespaces came back and everything in the database opened. "
        "Nothing in use was changed. Practise again in a year, or when a holder changes.")


def _restore(cfg, path: Path, private: bytes, ask: Callable[[str], str], say: Callable[[str], None]) -> None:
    """What is in the database is not looked at: whatever state it is in, the keys are what is needed first."""
    with closing(KeyStore(path, create=False)) as store, closing(sqlite3.connect(cfg.db_path, isolation_level=None, timeout=1)) as conn:
        try:
            conn.execute("PRAGMA locking_mode=EXCLUSIVE")
            conn.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise DatabaseError("Wardroom is running. Stop it first.") from None
        found, lost = look(store, private)
        if lost and found:
            say(str(NotAll(lost)))
            typed = ask(f"\nThe other {len(found)} can be. If there is no better copy of the key store, type {len(lost)} to go on without the ones above: ")
            if typed.strip() != str(len(lost)):
                raise DatabaseError("Nothing was changed.")
        before = path.with_name(f"{path.name}.before-restore-{time.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(3)}")
        _copy(path, before)
        count = recover(store, private, cfg.encryption.kms(cfg.home), len(lost))
        conn.execute("ROLLBACK")
    say(f"The keys of {count} namespaces are under the organization key that is configured now, and Wardroom can be started. If it finds that something cannot be read, it "
        f"says so and what to do. The key store as it was is {before}: delete it once everything works.\nThree people have now seen that they can open everything. If that is "
        "not wanted for the future, make a new kit.")


def _wrapping(path: Path) -> list:
    with closing(KeyStore(path, create=False)) as store:
        return [store.user(u)["wrapped"] for u in store.users()]


def _stop(*_) -> None:
    raise KeyboardInterrupt


if __name__ == "__main__":
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("The shares are read and typed by people, in a terminal. Nothing may be redirected.")
    for name in ("SIGTERM", "SIGHUP"):           # the terminal was closed, for one: tidy up like after Ctrl-C
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _stop)
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))         # no picture of the memory, should this crash
    except (ImportError, ValueError, OSError):
        pass
    sys.exit(main(sys.argv[1:]))
