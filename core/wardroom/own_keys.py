"""A person's own Anthropic API key, on an install that several people share (docs/API.md §1.6).

Which credential an agent uses follows the owner of its thread, as limits do: the key they saved, or else the
organization's, unless an administrator wants everybody to bring their own. Nothing changes payer by itself. A key that
is refused or used up waits for its owner to do something, even where the organization's would be allowed.

A key is encrypted under its owner's private namespace, in a table that no view of viewer.py shows. It is opened for each
model call and handed to the provider as a `Credential`; nothing else asks for it. It is also tied to where it was saved
to be sent: an administrator, who may change the model endpoint, could otherwise have everybody's keys delivered anywhere.

What goes wrong with a credential is kept apart by whose it is: `whose` is what outages (runtime.py), clients and what the
API accepts (llm.py) are counted by.
"""
from __future__ import annotations

import re
import secrets
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Iterator

from .crypto import CryptoError, DecryptError
from .db import NotFound, now

if TYPE_CHECKING:
    from .app import App

ORGANIZATION = ""              # whose credential it is, when it is not one person's
REQUIRED = "own_key_required"  # the install's setting: nobody without a key of their own uses the organization's
# How long before one agent tries a key again that did not work, after the first time, the second and so on. An endpoint may refuse
# everybody for a moment, and nobody should have to come and click for that. Credit is added, and limits end with the month.
AGAIN_SECONDS = {"refused": (60, 300, 900, 3600), "used_up": (3600,)}
BUSY_MS = 50                   # how long to wait for readers, on the loop that everything runs on, before clearing the log is put off
WHERE = "Settings, Your API key"


@dataclass(frozen=True, repr=False)
class Credential:
    id: str                    # the user it belongs to
    version: str               # another one for each key saved
    secret: str
    goes_to: str               # where it may be sent (`Endpoint.destination`)
    valid: Callable[[], bool] = field(default=lambda: True, compare=False)         # whether it is still the one its owner has

    def __repr__(self) -> str:
        return f"<the API key of {self.id}>"


def check(key: str, elsewhere: bool) -> str:
    """The key as it is stored. ValueError says what is wrong and never repeats any of it. `elsewhere`: the model endpoint is
    not Anthropic's own, so its keys may look like anything."""
    key = key.strip().removeprefix("ANTHROPIC_API_KEY=").strip("\"' ")
    if key.startswith(("sk-ant-oat", "sk-ant-ort")):
        raise ValueError("That is a sign-in token, and only API keys can be saved here. Make one in the Claude Console.")
    if key.startswith("sk-ant-admin"):
        raise ValueError("That is an admin key, which cannot run models. Make an ordinary API key in the Claude Console.")
    if not re.fullmatch(r"[\x21-\x7e]{20,512}", key) or not (elsewhere or key.startswith("sk-ant-")):
        raise ValueError("That does not look like an API key" + (" (one word, at least 20 characters)." if elsewhere else ": Anthropic's begin with sk-ant-."))
    return key


class OwnKeys:
    def __init__(self, app: "App"):
        self.app, self.db = app, app.db
        self._tries: dict[str, int] = {}        # version of a key that did not work -> how often one agent has tried it again
        self._unclear = True                    # the database's log may still have what was let go of; so it may after a crash

    # ------------------------------------------------------------------ whose credential
    def required(self) -> bool:
        return self.app.store.shared and self.db.get_setting(REQUIRED) is True

    def _row(self, user_id: str | None) -> dict | None:
        return self.db.one("SELECT user_id, version, saved_at, problem, problem_at FROM own_keys WHERE user_id=?", user_id) if self.app.store.shared and user_id else None

    def whose(self, user_id: str | None) -> str:
        return ORGANIZATION if self._row(user_id) is None else user_id or ORGANIZATION

    def trouble(self, user_id: str | None) -> str | None:
        """Why agents that work for this person may not call the model: missing | refused | used_up | moved | unreadable, or None."""
        row = self._row(user_id)
        if row is None:
            return "missing" if self.required() else None
        if row["problem"]:
            waits = AGAIN_SECONDS[row["problem"]]
            if row["problem_at"] > now(-waits[min(self._tries.get(row["version"], 0), len(waits) - 1)]):
                return row["problem"]
        try:                       # anything but damage to this one row is about the whole namespace, and not decided here (sealing.py)
            found = self._opened(user_id)
        except DecryptError:
            return "unreadable"
        if None in found.values():
            return "unreadable"    # damaged, and set aside by `sealing repair`
        return None if self.app.endpoint.may_send(found["goes_to"].partition(" ")[0]) else "moved"

    def version(self, user_id: str | None) -> str:
        """Another one for each key that this person saves; '' while they use the organization's credential."""
        return (self._row(user_id) or {}).get("version") or ""

    def due(self, user_id: str | None) -> bool:
        """Whether this person's key did not work and is about to be tried again (`trouble` has nothing to say)."""
        row = self._row(user_id)
        return bool(row and row["problem"])

    def _opened(self, user_id: str | None) -> dict:
        try:
            return self.db.one("SELECT secret, goes_to FROM own_keys WHERE user_id=?", user_id) or {}
        except CryptoError:                      # their keys were destroyed, for one: then it is not to live on in a client
            self.app.provider.forget(user_id or "")
            raise

    def credential(self, user_id: str | None) -> Credential | None:
        """For one model call. None: the organization's. Asked for once `trouble` has nothing to say."""
        row = self._row(user_id)
        if row is None:
            return None
        if row["problem"]:         # time to try it again: this one call finds out, and the others go on waiting
            self._tries[row["version"]] = self._tries.get(row["version"], 0) + 1
            self._note("problem_at=?", row["user_id"], row["version"], now())
        found, version = self._opened(user_id), row["version"]
        return Credential(row["user_id"], version, found["secret"], found["goes_to"].partition(" ")[0], lambda: self._current(row["user_id"], version))

    def _current(self, user_id: str, version: str) -> bool:
        return bool(self.db.val("SELECT 1 FROM own_keys k JOIN users u ON u.id=k.user_id AND u.status='active' WHERE k.user_id=? AND k.version=?", user_id, version))

    # ------------------------------------------------------------------ changing it
    @contextmanager
    def _erasing(self) -> Iterator[None]:
        """What is let go of meanwhile is written over, in the file and in the log beside it, encrypted as it is: its owner's
        other things are under the same key. Every change to the table needs it, since a changed row leaves its old form behind."""
        if self.db.server is not None:          # which writes over nothing, and gives no say in it
            yield
            return
        before = self.db.conn.execute("PRAGMA secure_delete").fetchone()[0]
        self.db.conn.execute("PRAGMA secure_delete=ON").fetchall()
        try:
            yield
        finally:
            self.db.conn.execute(f"PRAGMA secure_delete={before}").fetchall()
            self._unclear = True
            self.tidy()

    def tidy(self) -> None:
        """Clear the log beside the database, if there may be something in it that was let go of. While somebody reads that is not
        possible; it is tried again with every round of the watchdog."""
        if not self._unclear or not self.app.store.shared or self.db.server is not None:
            return
        before = self.db.conn.execute("PRAGMA busy_timeout").fetchone()[0]
        self.db.conn.execute(f"PRAGMA busy_timeout={BUSY_MS}").fetchall()
        try:
            self._unclear = bool(self.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
        finally:
            self.db.conn.execute(f"PRAGMA busy_timeout={before}").fetchall()

    def _agreed(self, destination: object) -> None:
        """Whoever enters a key has been told where it goes, and all of that is still so."""
        if self.app.endpoint.shown_destination() is not None and destination != self.app.endpoint.token():
            raise ValueError("Where model calls are sent has changed since this page was loaded. Look at where your key would go, then try again.")

    def _here(self) -> None:
        if not self.app.store.shared:
            raise NotFound("this install has one credential, for its one user")

    def _goes_to(self) -> str:
        """Where model calls go now, to be kept with a key: to compare, and in words."""
        return f"{self.app.endpoint.destination()} {self.app.endpoint.shown_destination() or 'Anthropic'}"

    def save(self, user_id: str, key: str, destination: object = None) -> None:
        self._here()
        key = check(key, self.app.endpoint.elsewhere)
        self._agreed(destination)
        if self.db.seal is None:
            raise ValueError("Keys are only stored encrypted, and encryption is off here.")
        with self._erasing(), self.db.tx():
            self.db.run("DELETE FROM own_keys WHERE user_id=?", user_id)
            self.db.insert("own_keys", {"user_id": user_id, "version": secrets.token_hex(8), "secret": key, "goes_to": self._goes_to(), "saved_at": now()})
        self._changed(user_id)

    def remove(self, user_id: str) -> None:
        self._here()
        with self._erasing():
            self.db.run("DELETE FROM own_keys WHERE user_id=?", user_id)
        self._changed(user_id)

    def again(self, user_id: str, destination: object = None) -> None:
        """Its owner says that the saved key is good, and may go where model calls go now."""
        self._here()
        row = self._row(user_id)
        if row is None or self.trouble(user_id) == "unreadable":
            raise ValueError("There is no key to try again. Save one first.")
        self._agreed(destination)
        goes_to = self.db.seal.close("own_keys", {"user_id": user_id}, {"goes_to": self._goes_to()})["goes_to"]
        self._tries.pop(row["version"], None)
        self._note("problem=NULL, problem_at=NULL, goes_to=?", user_id, row["version"], goes_to)
        self._changed(user_id)

    def _note(self, change: str, user_id: str, version: str, *new: str) -> bool:
        """Change what is known of a key, if it is still the one that its owner has."""
        with self._erasing():
            return self.db.run(f"UPDATE own_keys SET {change} WHERE user_id=? AND version=?", *new, user_id, version).rowcount > 0

    def failed(self, used: Credential, problem: str) -> None:
        """The API would not take this key. If another was saved meanwhile, that says nothing about the new one."""
        if self._note("problem=?, problem_at=?", used.id, used.version, problem, now()):
            self.app.log.warning("the API key of user %s cannot be used (%s); their agents wait", used.id, problem)
            self.app.provider.forget(used.id)
            self.app.events.emit("settings.changed", {}, to=used.id)

    def worked(self, used: Credential) -> None:
        if self._tries.pop(used.version, None):
            self._note("problem=NULL, problem_at=NULL", used.id, used.version)
            self.app.events.emit("settings.changed", {}, to=used.id)
            self.app.engine.poke()

    def _changed(self, user_id: str) -> None:
        self.app.provider.forget(user_id)
        self.app.engine.credential_changed(user_id)
        self.app.events.emit("settings.changed", {}, to=user_id)

    def check_required(self, on: object) -> None:
        self._here()
        if not isinstance(on, bool):
            raise ValueError(f"{REQUIRED}: this must be true or false")

    def require(self, on: object) -> None:
        self.check_required(on)
        self.db.set_setting(REQUIRED, on)

    # ------------------------------------------------------------------ in words
    def _agreed_to(self, user_id: str) -> str | None:
        return self._opened(user_id)["goes_to"].partition(" ")[2] if self.trouble(user_id) == "moved" else None

    def words(self, user_id: str) -> str | None:
        """What its owner has to know and do."""
        problem = self.trouble(user_id)
        otherwise = "" if self.required() else " Or remove it there, and the organization's credential is used instead."
        whose = "The model endpoint" if self.app.endpoint.elsewhere else "Anthropic"
        return {
            "missing": f"Everybody here uses an Anthropic API key of their own, and you have not saved one. Your agents wait until you do, in {WHERE}.",
            "refused": f"{whose} refused your API key. It is tried again now and then, in case that was a mistake. If it is not good any more, save one that works in {WHERE}.{otherwise}",
            "used_up": f"The account of your API key has no credit left, or has reached its limit. Your agents wait. Add credit in the Claude Console, then choose Try again in {WHERE}; "
                       f"it is also tried again every hour.{otherwise}",
            "moved": f"Where model calls go has changed. Your API key was saved to go to {self._agreed_to(user_id)}, and would now go to {self.app.endpoint.shown_destination()}. "
                     f"Your agents wait until you agree to that in {WHERE}.{otherwise}",
            "unreadable": f"Your saved API key cannot be read any more. Your agents wait until you save it again, in {WHERE}.{otherwise}"}.get(problem or "")

    def status(self, user_id: str) -> dict:
        """`Settings.own_key`, for its owner. The key itself is never in it, nor any part of it."""
        row = self._row(user_id)
        return {"saved": row is not None, "saved_at": row["saved_at"] if row else None, "problem": self.trouble(user_id), "detail": self.words(user_id),
                "required": self.required(), "uses": "own" if row else None if self.required() else "organization", "sent_to": self.app.endpoint.shown_destination(),
                "destination": self.app.endpoint.token(), "agreed_to": self._agreed_to(user_id)}

