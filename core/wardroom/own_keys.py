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
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterator

from .crypto import CryptoError, DecryptError
from .db import NotFound, now

if TYPE_CHECKING:
    from .app import App

ORGANIZATION = ""              # whose credential it is, when it is not one person's
REQUIRED = "own_key_required"  # the install's setting: nobody without a key of their own uses the organization's
AGAIN_SECONDS = 3600           # before a key that was used up is tried again: credit is added, and limits end with the month
WHERE = "Settings, Your API key"


@dataclass(frozen=True, repr=False)
class Credential:
    id: str                    # the user it belongs to
    version: str               # another one for each key saved
    secret: str
    goes_to: str               # where it may be sent (`Endpoint.destination`)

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
        self._trying: set[str] = set()          # versions of keys that were used up, and that one agent is trying again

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
        if row["problem"] == "refused" or (row["problem"] == "used_up" and row["problem_at"] > now(-AGAIN_SECONDS)):
            return row["problem"]
        try:                       # anything but damage to this one row is about the whole namespace, and not decided here (sealing.py)
            found = self._opened(user_id)
        except DecryptError:
            return "unreadable"
        if None in found.values():
            return "unreadable"    # damaged, and set aside by `sealing repair`
        return None if self.app.endpoint.may_send(found["goes_to"]) else "moved"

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
        if row["problem"]:         # an hour has passed: this one call finds out, and the others go on waiting
            self._trying.add(row["version"])
            self._note("problem_at=?", row["user_id"], row["version"], now())
        return Credential(row["user_id"], row["version"], **self._opened(user_id))

    # ------------------------------------------------------------------ changing it
    @contextmanager
    def _erasing(self) -> Iterator[None]:
        """What is let go of meanwhile is written over, in the file and in the log beside it, encrypted as it is: its owner's
        other things are under the same key. Every change to the table needs it, since a changed row leaves its old form behind."""
        before = self.db.conn.execute("PRAGMA secure_delete").fetchone()[0]
        self.db.conn.execute("PRAGMA secure_delete=ON").fetchall()
        try:
            yield
        finally:
            self.db.conn.execute(f"PRAGMA secure_delete={before}").fetchall()
            self.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    def _agreed(self, sent_to: object) -> None:
        """Whoever enters a key has been told where it goes, and that is still so."""
        if (sent_to or None) != self.app.endpoint.shown_destination():
            raise ValueError("Where model calls are sent has changed since this page was loaded. Look at where your key would go, then try again.")

    def _here(self) -> None:
        if not self.app.store.shared:
            raise NotFound("this install has one credential, for its one user")

    def save(self, user_id: str, key: str, sent_to: object = None) -> None:
        self._here()
        key = check(key, self.app.endpoint.shown_destination() is not None)
        self._agreed(sent_to)
        if self.db.seal is None:
            raise ValueError("Keys are only stored encrypted, and encryption is off here.")
        with self._erasing(), self.db.tx():
            self.db.run("DELETE FROM own_keys WHERE user_id=?", user_id)
            self.db.insert("own_keys", {"user_id": user_id, "version": secrets.token_hex(8), "secret": key, "goes_to": self.app.endpoint.destination(), "saved_at": now()})
        self._changed(user_id)

    def remove(self, user_id: str) -> None:
        self._here()
        with self._erasing():
            self.db.run("DELETE FROM own_keys WHERE user_id=?", user_id)
        self._changed(user_id)

    def again(self, user_id: str, sent_to: object = None) -> None:
        """Its owner says that the saved key is good, and may go where model calls go now."""
        self._here()
        row = self._row(user_id)
        if row is None or self.trouble(user_id) == "unreadable":
            raise ValueError("There is no key to try again. Save one first.")
        self._agreed(sent_to)
        goes_to = self.db.seal.close("own_keys", {"user_id": user_id}, {"goes_to": self.app.endpoint.destination()})["goes_to"]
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
        if used.version in self._trying:
            self._trying.discard(used.version)
            self._note("problem=NULL, problem_at=NULL", used.id, used.version)
            self.app.events.emit("settings.changed", {}, to=used.id)
            self.app.runtime.poke()

    def _changed(self, user_id: str) -> None:
        self.app.provider.forget(user_id)
        self.app.runtime.credential_changed(user_id)
        self.app.events.emit("settings.changed", {}, to=user_id)

    def require(self, on: object) -> None:
        self._here()
        if not isinstance(on, bool):
            raise ValueError(f"{REQUIRED}: this must be true or false")
        self.db.set_setting(REQUIRED, on)

    # ------------------------------------------------------------------ in words
    def words(self, user_id: str) -> str | None:
        """What its owner has to know and do."""
        problem = self.trouble(user_id)
        otherwise = "" if self.required() else " Or remove it there, and the organization's credential is used instead."
        whose = "The model endpoint" if self.app.endpoint.shown_destination() else "Anthropic"
        return {
            "missing": f"Everybody here uses an Anthropic API key of their own, and you have not saved one. Your agents wait until you do, in {WHERE}.",
            "refused": f"{whose} refused your API key. Your agents wait until you save one that works, in {WHERE}.{otherwise}",
            "used_up": f"The account of your API key has no credit left, or has reached its limit. Your agents wait. Add credit in the Claude Console, then choose Try again in {WHERE}; "
                       f"it is also tried again every hour.{otherwise}",
            "moved": f"An administrator changed where model calls go. Your API key would now be sent to {self.app.endpoint.shown_destination()}, so your agents wait until you agree to that in {WHERE}.{otherwise}",
            "unreadable": f"Your saved API key cannot be read any more. Your agents wait until you save it again, in {WHERE}.{otherwise}"}.get(problem or "")

    def status(self, user_id: str) -> dict:
        """`Settings.own_key`, for its owner. The key itself is never in it, nor any part of it."""
        row = self._row(user_id)
        return {"saved": row is not None, "saved_at": row["saved_at"] if row else None, "problem": self.trouble(user_id), "detail": self.words(user_id),
                "required": self.required(), "uses": "own" if row else None if self.required() else "organization", "sent_to": self.app.endpoint.shown_destination()}

