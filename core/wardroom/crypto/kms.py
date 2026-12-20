"""Where the organization key is, and the file that holds it on a local install.

A KMS wraps and unwraps user keys. Both take a context, which says whose key it is: what was wrapped for one user does
not unwrap for another. The interface is asynchronous because the real ones are on the network; the file is not.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import sys
from pathlib import Path
from typing import Protocol

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..secretfile import write_private
from .errors import KMSRefused
from .values import pack, seal, unseal

log = logging.getLogger("wardroom")


class KMS(Protocol):
    def recognizes(self, wrapped: str) -> bool:
        """Whether `wrapped` has the form this KMS writes. It may still refuse it."""

    async def wrap(self, key: bytes, context: str) -> str: ...

    async def unwrap(self, wrapped: str, context: str) -> bytes:
        """Raises KMSUnavailable when asking again may help, KMSRefused when it will not."""


class LocalKeyFile:
    """The organization key in a file of this machine, made the first time something is wrapped.

    It protects a copied database, not a copied home directory. The file is JSON with every version of the key, newest
    named as current, and is read again on each use: that is rare, and another process may have rotated it.
    """
    MARK = "local:1:"
    immediate = True            # its methods never wait, so code that cannot wait may call them (keyring.py)

    def __init__(self, path: Path):
        self.path = path

    def __repr__(self) -> str:
        return f"LocalKeyFile({str(self.path)!r})"

    def recognizes(self, wrapped: str) -> bool:
        return wrapped.startswith(self.MARK)

    async def wrap(self, key: bytes, context: str) -> str:
        found = self._read() or self._create()
        key_id = found["current"]
        return f"{self.MARK}{key_id}:{seal(self._key(found, key_id), key, self._bound(key_id, context))}"

    async def unwrap(self, wrapped: str, context: str) -> bytes:
        found = self._read()
        if found is None:
            raise KMSRefused(f"the organization key file {self.path} is missing. Put it back from a backup: nothing encrypted "
                             "can be read without it")
        key_id, _, sealed = wrapped[len(self.MARK):].partition(":")
        if not self.recognizes(wrapped) or key_id not in found["keys"]:
            raise KMSRefused(f"{self.path} does not have the organization key that a user key was wrapped with")
        key = unseal(self._key(found, key_id), sealed, self._bound(key_id, context))
        if key is None:
            raise KMSRefused("a wrapped user key does not unwrap: it was changed, or belongs to somebody else")
        return key

    def rotate(self) -> str:
        """Add a new version of the key and make it current; returns its id. Old versions stay, for what is still wrapped
        with them (`Keyring.rewrap_all` moves it over) and for backups of the key store."""
        lock = self.path.with_name(f".{self.path.name}.lock")
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            raise KMSRefused(f"another rotation of {self.path} is running, or one was cut off. If none is, delete {lock}") from None
        try:
            found = self._read()
            if found is None:
                raise KMSRefused(f"there is no organization key at {self.path} to rotate")
            key_id, encoded = self._new()
            found["keys"][key_id], found["current"] = encoded, key_id
            write_private(self.path, json.dumps(found))
            return key_id
        finally:
            lock.unlink(missing_ok=True)

    @staticmethod
    def _bound(key_id: str, context: str) -> bytes:
        if not context:
            raise ValueError("wrapping needs a context")
        return pack("wardroom/organization-key", "1", key_id, context)

    @staticmethod
    def _new() -> tuple[str, str]:
        return secrets.token_hex(8), base64.b64encode(os.urandom(32)).decode("ascii")

    def _key(self, found: dict, key_id: str) -> AESGCM:
        return AESGCM(base64.b64decode(found["keys"][key_id]))

    def _create(self) -> dict:
        """Two processes may both be starting for the first time. Swapping the file into place would let the second
        overwrite a key that the first has already used, so the finished file is linked in, which fails if one is there."""
        key_id, encoded = self._new()
        made = self.path.with_name(f".{self.path.name}.{secrets.token_hex(6)}.new")
        write_private(made, json.dumps({"version": 1, "current": key_id, "keys": {key_id: encoded}}))
        try:
            os.link(made, self.path)
            log.info("made an organization key: %s. Back it up; nothing encrypted can be read without it", self.path)
        except FileExistsError:
            pass
        except OSError as e:
            raise KMSRefused(f"could not create {self.path} safely: {e.strerror}. Keep it on a disk that supports hard links") from None
        finally:
            made.unlink(missing_ok=True)
        found = self._read()
        if found is None:
            raise KMSRefused(f"{self.path} was removed while it was being created")
        return found

    def _read(self) -> dict | None:
        try:
            if sys.platform != "win32" and self.path.stat().st_mode & 0o077:
                log.warning("%s could be read by other users of this machine; closing it to them", self.path)
                self.path.chmod(0o600)
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as e:
            raise KMSRefused(f"the organization key file {self.path} cannot be read or made private: {type(e).__name__}") from None
        try:
            found = json.loads(text)
            ok = (found["version"] == 1 and found["current"] in found["keys"]
                  and all(len(base64.b64decode(k, validate=True)) == 32 for k in found["keys"].values()))
        except (ValueError, KeyError, TypeError, AttributeError):
            ok = False
        if not ok:               # raised out here: a JSON error carries the text it was given
            raise KMSRefused(f"the organization key file {self.path} is damaged. Put it back from a backup")
        return found


class InMemory:
    """An organization key that is gone when the object is: for trying something out without leaving a way in behind."""
    MARK = "memory:1:"
    immediate = True

    def __init__(self) -> None:
        self._aead = AESGCM(os.urandom(32))

    def recognizes(self, wrapped: str) -> bool:
        return wrapped.startswith(self.MARK)

    async def wrap(self, key: bytes, context: str) -> str:
        return self.MARK + seal(self._aead, key, pack("wardroom/in-memory", context))

    async def unwrap(self, wrapped: str, context: str) -> bytes:
        key = unseal(self._aead, wrapped[len(self.MARK):], pack("wardroom/in-memory", context)) if self.recognizes(wrapped) else None
        if key is None:
            raise KMSRefused("this was not wrapped here")
        return key
