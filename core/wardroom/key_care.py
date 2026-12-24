"""Looking after the keys: what the service does by itself, and what whoever runs it can do.

    python -m wardroom.key_care list                        the namespaces, and who is in them
    python -m wardroom.key_care rewrap                      wrap every namespace key with the newest organization key, now
    python -m wardroom.key_care new-organization-key        with WARDROOM_ENCRYPTION=file: make one, and move every key under it
    python -m wardroom.key_care replace <namespace>         another key for a namespace
    python -m wardroom.key_care replace-thread <thread>     another key for a thread, and everything in it encrypted again

`new-organization-key` and `replace-thread` need the service stopped. The others do not mind it.

By itself, once an hour, the service looks whether the organization key was rotated and wraps what is under an earlier version
again, and destroys the private data of people who left (departures.py).
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import sys
from contextlib import closing, contextmanager
from typing import TYPE_CHECKING, Iterator

from .crypto import CryptoError, KMSError, LocalKeyFile
from .departures import DAY, Departures, when
from .recovery_kit import practised
from .upgrade import DatabaseError

if TYPE_CHECKING:
    from .app import App

FIRST_SECONDS, EVERY_SECONDS = 60, 3600
STEP_SECONDS = 0.1             # between two keys, so that neither the key service nor anybody else is kept busy
PRACTISE_SECONDS = 365 * DAY
log = logging.getLogger("wardroom")


class Care:
    def __init__(self, app: "App"):
        self.app = app
        self.people = Departures(app)
        self._refused: dict[str, str] = {}

    async def run(self) -> None:
        await asyncio.sleep(FIRST_SECONDS)
        while True:
            await self.round()
            await asyncio.sleep(EVERY_SECONDS)

    async def round(self) -> None:
        for what, look in (("wrapping keys again", self.wrap_again), ("looking after the data of people who left", self.people.look)):
            try:
                await look()
            except KMSError as e:
                log.warning("%s has to wait: %s", what, e)
            except Exception:
                log.exception("%s failed, and is tried again in an hour", what)

    async def wrap_again(self) -> None:
        with self.app.db.seal.ring.store.moving_keys() as mine:
            if not mine:                     # a command is at it
                return
            done, refused = await self.app.db.seal.ring.wrap_again(STEP_SECONDS)
        if done:
            log.info("%d namespace keys are now wrapped with the newest organization key", done)
        if refused and refused != self._refused:
            log.error("%s", still_needed(refused))
        self._refused = refused

    def reminders(self, viewer_id: str) -> list[dict]:
        """What this administrator should see to, for `attention.py`: `[{kind, title, detail, since, key?}]`."""
        seal, wanted, out = self.app.db.seal, self.app.cfg.encryption, []
        if not seal:
            return out
        try:
            last = practised(seal.ring.store, wanted.recovery_key) if wanted.recovery_key else None
            soon, away, released = self.people.soon(), self.people.away(), self.people.released(viewer_id)
        except (sqlite3.Error, CryptoError) as e:            # what else needs them is more important than this
            log.error("whether administrators have to be reminded of something could not be found out: %s", e)
            return out
        if last is not None and self.people.clock() - (when(last) or 0.0) > PRACTISE_SECONDS:
            out.append({"kind": "practice", "title": "Practise with the recovery kit", "since": last,
                        "detail": f"The last practice was on {last[:10]}, more than a year ago. Run it again with three of the people who hold a share."})
        if soon:
            names = ", ".join(p["name"] for p in soon[:3]) + (f" and {len(soon) - 3} more" if len(soon) > 3 else "")
            out.append({"kind": "leaving", "title": "Private data is about to be destroyed", "since": None,
                        "detail": f"Of {names}, who left: from {soon[0]['data_until'][:10]} on. To keep it, put a hold on it under People."})
        if away and self.people.anybody_left():
            out.append({"kind": "leaving", "key": "away", "title": "See who was enabled again or held", "since": away["to"],
                        "detail": f"The service was away or a backup was put back. What was done since {away['from'][:16].replace('T', ' ')} UTC may be undone, and private data of people who left is destroyed when its date comes."})
        out += [{"kind": "hold_released", "key": r["user_id"], "title": f"The hold on {r['name']} was released", "since": r["at"],
                 "detail": f"{r['by']} released it. The private data of {r['name']} can be destroyed again. If that is not right, put a hold on it under People."} for r in released]
        return out


def still_needed(refused: dict[str, str]) -> str:
    said = "\n  ".join(f"{who}: {why}" for who, why in sorted(refused.items())[:20])
    return f"{len(refused)} keys could not be wrapped again, so the earlier version of the organization key is still needed. Do not delete it:\n  {said}"


# ---------------------------------------------------------------------- commands
def listing(cfg) -> list[str]:
    """Names of shared namespaces are encrypted, and this does not need the keys: who manages them says which is which."""
    with closing(sqlite3.connect(f"{cfg.db_path.as_uri()}?mode=ro", uri=True)) as conn:
        out = []
        for space, kind, created in conn.execute("SELECT id, kind, created_at FROM namespaces ORDER BY kind, created_at").fetchall():
            role = "" if kind == "private" else " AND m.role='manager'"
            who = [f"{name or i}{f' <{email}>' if email else ''}{'' if status == 'active' else f' ({status})'}" for i, name, email, status in conn.execute(
                f"SELECT u.id, u.name, u.email, u.status FROM members m JOIN users u ON u.id=m.user_id WHERE m.namespace_id=?{role} ORDER BY u.name", (space,)).fetchall()]
            out.append(f"{space}  {kind}  {'of' if kind == 'private' else f'made {created[:10]}, managed by'} {', '.join(who) or 'nobody'}")
        return out


def _rewrap(ring) -> int:
    ring.patience = float(DAY)              # for all of them together; each request to Vault has a limit of its own
    done, refused = ring.wait_for(ring.wrap_again())
    log.info("%d keys were wrapped again.", done) if done or refused else log.info("Every key is wrapped with the newest organization key already.")
    if refused:
        log.error("%s", still_needed(refused))
    return 1 if refused else 0


def _new_organization_key(cfg, ring) -> int:
    kms = cfg.encryption.kms(cfg.home)
    refused = [who for who in ring.store.users() if ring.refuses(who)]
    if refused:                             # moving them is impossible, so the present key could never be given up, and nor could the next
        log.error("No new organization key was made, because the one there is does not open the keys of these %d namespaces:\n  %s\nIf you have a recovery kit, run "
                  "`python -m wardroom.recovery_kit restore` with three holders: it brings them back. If that does not help, `python -m wardroom.sealing give-up <namespace>` gives one a "
                  "new key, and what it had written is lost. Then run this again.", len(refused), "\n  ".join(refused[:20]))
        return 1
    if kms.versions() > 1:
        log.info("A new organization key was made before, and this was cut off: going on with that one.")
    else:
        kms.rotate()
    if _rewrap(ring):
        log.error("The earlier organization key was kept.")
        return 1
    with ring.store.unchanging():            # so that nothing gets under the earlier one between looking and deleting it
        if not ring.wait_for(ring.all_newest()):
            log.error("Something was wrapped with the earlier organization key meanwhile, so it was kept. Run this again.")
            return 1
        there = kms.forget_older()
    log.info("Every key is under the new organization key. Earlier ones are only in these files now:\n  %s\nBackups of the key store from before today need them. Delete them with the last of "
             "those. Back up %s: without it nothing can be read.", "\n  ".join(map(str, there)), kms.path)
    return 0


@contextmanager
def alone_with_keys(ring) -> Iterator[None]:
    with ring.store.moving_keys() as mine:
        if not mine:
            raise DatabaseError("The service or another command is moving or replacing keys just now. Nothing was changed. Try again in a minute.")
        yield


def _replace_thread(cfg, thread_id: str) -> int:
    from . import rekey, saving, sealing
    from .db import DB
    if not cfg.db_path.exists():
        raise DatabaseError(f"There is no database at {cfg.db_path}.")
    db, ring, only = DB(cfg.db_path), None, None
    try:
        only = saving.stopped(cfg)
        sealing.alone(db.conn)
        state = sealing.state_of(db.conn)
        if state.get("state") != "on":
            raise DatabaseError("The database is not encrypted, or that was not finished. Start Wardroom to finish it.")
        ring = sealing._keyring(cfg.home, cfg.encryption, create=False)
        seal = sealing.Seal(db.conn, ring)
        sealing._has_its_keys(db.conn, seal, cfg.home, cfg.encryption, state["columns"])
        with alone_with_keys(ring):
            left = rekey.replace(db.conn, seal, cfg.home, state["columns"], thread_id)
    finally:
        db.conn.close()
        if only:
            only.close()
        if ring:
            ring.release()
    if left:
        log.error("%d things in it cannot be read, and are still as they were:\n  %s\n`python -m wardroom.sealing repair` sets them aside.", len(left), sealing.some(left))
    log.info("Everything else in thread %s is under a new key." if left else "Everything in thread %s is under a new key.", thread_id)
    log.info("Copies of the database and its files from before are still under the earlier one, and so open to whoever has it. Delete those you do not need. "
             "The key store keeps the earlier key, so that the others can be read.")
    return 1 if left else 0


def main(argv: list[str]) -> int:
    from . import config, sealing
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    takes = {"list": 0, "rewrap": 0, "new-organization-key": 0, "replace": 1, "replace-thread": 1}
    if not argv or takes.get(argv[0]) != len(argv) - 1:
        print("usage: python -m wardroom.key_care list | rewrap | new-organization-key | replace <namespace> | replace-thread <thread>")
        return 2
    command, ring, lock = argv[0], None, None
    try:
        cfg = config.load()
        if cfg.encryption is None:
            raise DatabaseError("WARDROOM_ENCRYPTION is not set. Set it and the settings that go with it as they are for Wardroom.")
        if command == "list":
            if not cfg.db_path.exists():
                raise DatabaseError(f"There is no database at {cfg.db_path}.")
            print("\n".join(listing(cfg)))
            return 0
        if command == "replace-thread":
            return _replace_thread(cfg, argv[1])
        if command == "new-organization-key":
            if not isinstance(cfg.encryption.kms(cfg.home), LocalKeyFile):
                raise DatabaseError(f"The organization key is in Vault: rotate it there, with `vault write -f {cfg.encryption.vault_mount}/keys/{cfg.encryption.vault_key}/rotate`. "
                                    "Wardroom notices within the hour. `rewrap` does it at once.")
            if not cfg.db_path.exists():
                raise DatabaseError(f"There is no database at {cfg.db_path}.")
            lock = sqlite3.connect(cfg.db_path, isolation_level=None, timeout=1)        # a service that has the earlier key in its hands could still use it
            sealing.alone(lock)
        ring = sealing._keyring(cfg.home, cfg.encryption, create=False)
        with alone_with_keys(ring):
            if command == "rewrap":
                return _rewrap(ring)
            if command == "new-organization-key":
                return _new_organization_key(cfg, ring)
            ring.wait_for(ring.rotate_user_key(argv[1]))
        log.info("%s has a new key, and the keys of its threads are wrapped with it. They are the same as before: if one of them may be known to somebody, "
                 "use `replace-thread`. Copies of the key store from before still have the earlier key.", argv[1])
        return 0
    except (DatabaseError, CryptoError, ValueError, OSError, sqlite3.Error) as e:
        log.error("%s", e)
        return 1
    finally:
        if ring:
            ring.release()
        if lock:
            lock.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
