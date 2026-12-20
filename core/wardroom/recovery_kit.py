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
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Callable

from .crypto import CryptoError, DecryptError, KeyStore, Keyring, LocalKeyFile, Mode, recovery, shares, values
from .crypto.keyring import CHECK, data_key_aad
from .upgrade import DatabaseError

log = logging.getLogger("wardroom")
PRACTISED = "practised:"        # a fact of the key store, with the fingerprint of the kit: when it was last tried
CLEAR = "\033[2J\033[3J\033[H"  # the screen, and what can be scrolled back to


def setting(public: bytes) -> str:
    return base64.b64encode(public).decode("ascii")


def from_setting(text: str) -> bytes:
    try:
        public = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        public = b""
    if len(public) != 32:
        raise ValueError("WARDROOM_RECOVERY_KEY is not what `python -m wardroom.recovery_kit create` printed")
    return public


def practised(store: KeyStore, public: bytes) -> str | None:
    """When this kit was last tried, or None."""
    return store.fact(PRACTISED + recovery.fingerprint(public))


def recover(store: KeyStore, private: bytes, kms) -> int:
    """Every user key from its recovery form, and under `kms`. Each is tried on the data keys below it before anything is
    changed, since anybody can wrap something for a public key. Returns how many namespaces there are."""
    found = []
    for user_id in store.users():
        row = store.user(user_id)
        if row is None or row["state"] != "active":
            continue
        if not row["recovery"]:
            raise DecryptError(f"the key of namespace {user_id} is not in the kit: it was made before the kit was in use")
        inner = recovery.unwrap(private, row["recovery"], f"user:{user_id}")
        prefix = row["key_id"].encode()
        if len(inner) != len(prefix) + 32 or not inner.startswith(prefix):
            raise DecryptError(f"what the kit has for namespace {user_id} is not its key")
        key = values.AESGCM(inner[len(prefix):])
        for data_key in store.all_data_keys(user_id):
            if values.unseal(key, data_key["wrapped"], data_key_aad(data_key, data_key["user_key_id"])) is None:
                raise DecryptError(f"the key of namespace {user_id} in the kit does not open what is under it")
        found.append((row, inner))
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
    finally:
        ring.close()
    return sum(not row["user_id"].startswith("@") for row, _ in found)         # one is the install's own


def try_out(home: Path, store_path: Path, private: bytes) -> int:
    """A restore from beginning to end, on copies in a folder of their own: the key store alone, a new organization key, and
    then every value of the database is opened. Returns how many namespaces there are."""
    from . import sealing
    with tempfile.TemporaryDirectory(prefix="wardroom-practice-") as folder:
        scratch = Path(folder)
        os.chmod(scratch, 0o700)
        _copy(store_path, scratch / "keys.db")
        _copy(home / "wardroom.db", scratch / "wardroom.db")
        with closing(KeyStore(scratch / "keys.db", create=False)) as store:
            kms = LocalKeyFile(scratch / "organization.json", passing=True)
            count = recover(store, private, kms)
            conn = sqlite3.connect(scratch / "wardroom.db", isolation_level=None)
            conn.row_factory = sqlite3.Row
            ring = Keyring(Mode.REQUIRED, store, kms)
            try:
                state = sealing.state_of(conn)
                if state.get("state") != "on":
                    raise DatabaseError("The database is not encrypted yet. Start Wardroom once before practising.")
                _, _, said = sealing.damaged(conn, sealing.Seal(conn, ring), home, state["columns"], {})
            finally:
                ring.close()
                conn.close()
        if said:
            raise DatabaseError("The keys came back, but not everything opens with them:\n  " + sealing.some(said))
        return count


def _copy(source: Path, target: Path) -> None:
    """A whole and consistent copy of a database that may be in use."""
    with closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as a, closing(sqlite3.connect(target)) as b:
        a.backup(b)
    os.chmod(target, 0o600)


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
        if not path.exists() or not cfg.db_path.exists():
            raise DatabaseError("There is nothing to recover here yet: start Wardroom once, with these settings.")
        private = gather(wanted.recovery_key, ask, say)
        count = try_out(cfg.home, path, private)
        with closing(KeyStore(path, create=False)) as store:
            if argv == ["restore"]:
                with closing(sqlite3.connect(cfg.db_path, isolation_level=None, timeout=1)) as conn:
                    try:
                        conn.execute("PRAGMA locking_mode=EXCLUSIVE")
                        conn.execute("BEGIN EXCLUSIVE")
                    except sqlite3.OperationalError:
                        raise DatabaseError("Wardroom is running. Stop it first.") from None
                    before = path.with_name(f"{path.name}.before-restore-{time.strftime('%Y%m%dT%H%M%S')}")
                    _copy(path, before)
                    recover(store, private, wanted.kms(cfg.home))
                    conn.execute("COMMIT")
                say(f"The keys of {count} namespaces are under the organization key that is configured now, and Wardroom can be started. The key store as it was is "
                    f"{before}: delete it once everything works.\nThree people have now seen that they can open everything. If that is not wanted for the future, make a new kit.")
            else:
                store.set_fact(PRACTISED + recovery.fingerprint(wanted.recovery_key), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                               instead_of=practised(store, wanted.recovery_key))
                say(f"It works: with these three shares and the key store alone, the keys of {count} namespaces came back and everything in the database opened. "
                    "Nothing in use was changed. Practise again in a year, or when a holder changes.")
    except (CryptoError, DatabaseError, ValueError, sqlite3.Error, OSError) as e:
        log.error("%s", e)
        return 1
    except (KeyboardInterrupt, EOFError):
        say(CLEAR + "Nothing was changed.")
        return 1
    return 0


if __name__ == "__main__":
    if not sys.stdin.isatty():
        sys.exit("The shares have to be typed by people, in a terminal.")
    sys.exit(main(sys.argv[1:]))
