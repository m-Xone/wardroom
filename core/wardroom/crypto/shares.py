"""The private half of the recovery key (recovery.py), as five shares on paper of which any three make it again.

What is split is a secret of 16 bytes, from which the key is made. That is as strong as the key itself (X25519), and half as
much to type as the key would be. Shamir's scheme in PyCryptodome does the splitting. Nothing of it is ever stored.

A share is written so that it can be typed in again: `WR1-<kit>-<number>-<groups of four>`, in letters and digits that are
hard to confuse. It carries which kit it belongs to and a checksum, so that a slip of the pen is noticed at that share.
"""
from __future__ import annotations

import base64
import hashlib
import os

from Crypto.Protocol.SecretSharing import Shamir
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from . import recovery
from .errors import CryptoError

NEEDED, SHARES = 3, 5
CHECK = 4                       # bytes of checksum: a wrong letter goes unnoticed once in four billion times


class BadShare(CryptoError):
    """A share that was mistyped, or that does not go with the others. The message says which, never what is in it."""


def key_of(secret: bytes) -> bytes:
    return HKDF(hashes.SHA256(), 32, None, b"wardroom/recovery-key/1").derive(secret)


def make() -> tuple[bytes, list[str]]:
    """(the public key, the shares). Put together again before they are given out."""
    secret = os.urandom(16)
    public = X25519PrivateKey.from_private_bytes(key_of(secret)).public_key().public_bytes_raw()
    kit = recovery.fingerprint(public)[:8].upper()
    shares = [_write(kit, number, part) for number, part in Shamir.split(NEEDED, SHARES, secret)]
    for chosen in (shares[:NEEDED], shares[-NEEDED:]):
        if join(chosen, public) != key_of(secret):
            raise CryptoError("the recovery key could not be put together again from its shares")
    return public, shares


def join(shares: list[str], public: bytes) -> bytes:
    """The private key, from any three shares of the kit that `public` belongs to."""
    parts: dict[int, bytes] = {}
    kit = recovery.fingerprint(public)[:8].upper()
    for n, text in enumerate(shares, 1):
        of, number, part = _read(text, n)
        if of != kit:
            raise BadShare(f"share {n} belongs to another kit ({of}); the one in use is {kit}")
        parts[number] = part
    if len(parts) < NEEDED:
        raise BadShare(f"{NEEDED} different shares are needed, and these are {len(parts)}")
    private = key_of(Shamir.combine(sorted(parts.items())[:NEEDED]))
    if X25519PrivateKey.from_private_bytes(private).public_key().public_bytes_raw() != public:
        raise BadShare("these shares do not make the recovery key: one of them is false, though correctly written. If more holders are there, try another three")
    return private


def check(text: str, public: bytes, given: list[str]) -> None:
    """BadShare if this one could not go with those that were given before."""
    n = len(given) + 1
    of, number, _ = _read(text, n)
    kit = recovery.fingerprint(public)[:8].upper()
    if of != kit:
        raise BadShare(f"share {n} belongs to another kit ({of}); the one in use is {kit}")
    if number in [_read(g, 1)[1] for g in given]:
        raise BadShare(f"share {n} was given already")


def same(typed: str, share: str) -> bool:
    try:
        return _read(typed, 1) == _read(share, 1)
    except BadShare:
        return False


def _sum(kit: str, number: int, part: bytes) -> bytes:
    return hashlib.sha256(f"wardroom/share/1\0{kit}\0{number}\0".encode() + part).digest()[:CHECK]


def _write(kit: str, number: int, part: bytes) -> str:
    letters = base64.b32encode(part + _sum(kit, number, part)).decode("ascii")            # 20 bytes: 32 letters, no padding
    return "-".join(["WR1", kit, str(number), *(letters[i:i + 4] for i in range(0, len(letters), 4))])


def _read(text: str, n: int) -> tuple[str, int, bytes]:
    fields = "".join(text.split()).upper().replace("–", "-").split("-")
    try:
        if fields[0] != "WR1" or len(fields[1]) != 8:
            raise ValueError
        # A to Z and 2 to 7 are used, so 0, 1 and 8 can only be meant as the letters they look like.
        raw = base64.b32decode("".join(fields[3:]).replace("0", "O").replace("1", "I").replace("8", "B"))
        number, part = int(fields[2]), raw[:-CHECK]
        if len(part) != 16 or not 1 <= number <= SHARES or _sum(fields[1], number, part) != raw[-CHECK:]:
            raise ValueError
    except (ValueError, IndexError):
        raise BadShare(f"share {n} is not right: something was mistyped or left out") from None
    return fields[1], number, part
