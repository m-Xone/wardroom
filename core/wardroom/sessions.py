"""Users who came through the organization's sign-in, and their sessions.

A user is the pair of issuer and subject. The email and name are what the provider said at the last sign-in, for display:
emails are given to other people later, so two users may show the same one and nothing may be decided by it.

A session is a random id in the browser's cookie. The database has only its SHA-256, so a copy of the database signs
nobody in. Whether a session is good is decided by reading both rows every time: revoking it, disabling the user or
changing the user's role therefore works on the next request, without anything to wait for.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterator

IDLE_SECONDS = 8 * 3600
ABSOLUTE_SECONDS = 24 * 3600
SKEW_SECONDS = 120              # a session from further in the future was made while the clock was wrong, and would last too long
TOUCH_SECONDS = 60              # last use is written at most this often, so a session can end up to this much early

# Times of sessions are seconds since 1970, not text as in the other tables: they are only ever subtracted. The tables are
# in db.py.
USER_COLUMNS = ("id", "issuer", "subject", "email", "email_verified", "name", "role", "status", "created_at", "last_seen_at")
_SELECT_USER = "SELECT " + ", ".join(f"u.{c}" for c in USER_COLUMNS)


@dataclass(frozen=True)
class User:
    id: str
    issuer: str
    subject: str
    email: str                  # for display only
    email_verified: bool        # show an unverified email as such
    name: str
    role: str                   # member | admin
    status: str                 # active | disabled
    created_at: str
    last_seen_at: str


class Disabled(Exception):
    """The user exists and may not sign in."""


def hash_of(session_id: str) -> str:
    """"" for anything that is not a session id, which matches no row. The cookie can hold whatever a client sends."""
    return hashlib.sha256(session_id.encode()).hexdigest() if re.fullmatch(r"[A-Za-z0-9_-]{43}", session_id) else ""


class SessionStore:
    """On a connection in autocommit mode (isolation_level=None), like the one in db.py, from the event-loop thread only."""

    def __init__(self, conn: sqlite3.Connection, clock: Callable[[], float] = time.time, joined: Callable[[str], None] = lambda user_id: None):
        """`joined` is called with the id of whoever signs in, in the same transaction: a new user is given what each has."""
        if conn.isolation_level is not None:        # otherwise a revocation could sit in a transaction nobody commits
            raise ValueError("SessionStore needs a connection with isolation_level=None")
        self.conn, self.clock, self.joined = conn, clock, joined

    @contextmanager
    def _together(self) -> Iterator[None]:
        """All or nothing, also when the caller has a transaction open already."""
        begin, commit, undo = (("SAVEPOINT signin", "RELEASE signin", "ROLLBACK TO signin; RELEASE signin")
                               if self.conn.in_transaction else ("BEGIN IMMEDIATE", "COMMIT", "ROLLBACK"))
        self.conn.execute(begin)
        try:
            yield
            self.conn.execute(commit)
        except BaseException:
            for statement in undo.split("; "):
                self.conn.execute(statement)
            raise

    def _now(self) -> tuple[float, str]:
        now = self.clock()
        return now, datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    # -- signing in --------------------------------------------------------------------------------
    def sign_in(self, issuer: str, subject: str, *, email: str = "", email_verified: bool = False, name: str = "",
                role: str = "member", replaces: str = "") -> tuple[User, str]:
        """Record who signed in, and begin a session: the user and the new session id. `replaces` is the session this
        browser had, which ends. Disabled is raised for a disabled user, whose row stays as it was."""
        now, stamp = self._now()
        session_id = secrets.token_urlsafe(32)
        with self._together():
            self.conn.execute(
                "INSERT INTO users (id, issuer, subject, email, email_verified, name, role, created_at, last_seen_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (issuer, subject) DO UPDATE SET email=excluded.email, "
                "email_verified=excluded.email_verified, name=excluded.name, role=excluded.role, "
                "last_seen_at=excluded.last_seen_at",
                ("usr_" + secrets.token_hex(8), issuer, subject, email, int(email_verified), name, role, stamp, stamp))
            user = self._user("u.issuer=? AND u.subject=?", issuer, subject)
            if user.status != "active":
                raise Disabled()            # which also takes back what was just written
            self.joined(user.id)
            self.conn.execute("DELETE FROM sessions WHERE id_hash=? OR created_at<=? OR last_used_at<=?",
                              (hash_of(replaces), now - ABSOLUTE_SECONDS, now - IDLE_SECONDS))
            self.conn.execute("INSERT INTO sessions (id_hash, user_id, created_at, last_used_at) VALUES (?, ?, ?, ?)",
                              (hash_of(session_id), user.id, now, now))
        return user, session_id

    # -- each request ------------------------------------------------------------------------------
    def check(self, session_id: str, touch: bool = True) -> User | None:
        """Whose session this is, if it is good at this moment. `touch=False` for requests that a page makes by itself:
        they do not count as use, so a forgotten tab does not keep a session alive."""
        now, stamp = self._now()
        row = self._good(hash_of(session_id), now)
        if row is None:
            return None
        if touch and now - row[len(USER_COLUMNS) + 1] >= TOUCH_SECONDS:
            self._used(hash_of(session_id), row[0], now, stamp)
        return _as_user(row)

    def _used(self, id_hash: str, user_id: str, now: float, stamp: str) -> None:
        with self._together():
            self.conn.execute("UPDATE sessions SET last_used_at=? WHERE id_hash=?", (now, id_hash))
            self.conn.execute("UPDATE users SET last_seen_at=? WHERE id=?", (stamp, user_id))

    def _over(self, id_hash: str) -> None:
        self.conn.execute("DELETE FROM sessions WHERE id_hash=?", (id_hash,))

    def good(self, handle: str) -> User | None:
        """The same for a session known by its stored hash, as what follows from a session is (hosting.py). It is no use of it."""
        row = self._good(handle, self.clock())
        return _as_user(row) if row else None

    def _good(self, id_hash: str, now: float) -> sqlite3.Row | None:
        """The user's columns, then when the session was made and last used."""
        row = self.conn.execute(f"{_SELECT_USER}, s.created_at, s.last_used_at FROM sessions s JOIN users u ON u.id=s.user_id "
                                "WHERE s.id_hash=? AND u.status='active'", (id_hash,)).fetchone()
        if row is None:
            return None
        created_at, last_used_at = row[len(USER_COLUMNS)], row[len(USER_COLUMNS) + 1]
        if now - created_at >= ABSOLUTE_SECONDS or now - last_used_at >= IDLE_SECONDS or max(created_at, last_used_at) - now > SKEW_SECONDS:
            self._over(id_hash)
            return None
        return row

    # -- ending sessions ---------------------------------------------------------------------------
    def revoke(self, session_id: str) -> bool:
        return self.conn.execute("DELETE FROM sessions WHERE id_hash=?", (hash_of(session_id),)).rowcount > 0

    def revoke_listed(self, user_id: str, handle: str) -> bool:
        """End one of a user's sessions by its handle from `sessions_of`. The user is part of the question, so nobody
        can end another's session by sending its handle."""
        return self.conn.execute("DELETE FROM sessions WHERE id_hash=? AND user_id=?", (handle, user_id)).rowcount > 0

    def revoke_all(self, user_id: str) -> int:
        return self.conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,)).rowcount

    def sessions_of(self, user_id: str) -> list[dict]:
        """A user's sessions, newest first. The handle is the stored hash: it names a session and cannot be used as one."""
        now = self.clock()
        rows = self.conn.execute("SELECT id_hash, created_at, last_used_at FROM sessions WHERE user_id=? AND created_at>? "
                                 "AND last_used_at>? ORDER BY created_at DESC",
                                 (user_id, now - ABSOLUTE_SECONDS, now - IDLE_SECONDS)).fetchall()
        return [{"handle": r[0], "created_at": r[1], "last_used_at": r[2]} for r in rows]

    # -- users -------------------------------------------------------------------------------------
    def _user(self, where: str, *params: str) -> User | None:
        row = self.conn.execute(f"{_SELECT_USER} FROM users u WHERE {where}", params).fetchone()
        return _as_user(row) if row else None

    def user(self, user_id: str) -> User | None:
        return self._user("u.id=?", user_id)

    def set_status(self, user_id: str, status: str) -> None:
        """Disabling also ends the user's sessions, so enabling the account later does not bring old ones back."""
        if status not in ("active", "disabled"):
            raise ValueError(f"no such status: {status}")
        with self._together():
            self.conn.execute("UPDATE users SET status=? WHERE id=?", (status, user_id))
            if status != "active":
                self.revoke_all(user_id)


def _as_user(row: sqlite3.Row | tuple) -> User:
    fields = dict(zip(USER_COLUMNS, row))           # the session's columns, if any, come after the user's
    return User(**{**fields, "email_verified": bool(fields["email_verified"]), "email": fields["email"] or "", "name": fields["name"] or ""})
