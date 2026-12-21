"""A second way to a user key, for the day the KMS is lost: every user key is also wrapped for a public key whose private
half is kept offline. HPKE (RFC 9180) with X25519, HKDF-SHA256 and AES-256-GCM.

Wrapping for a public key proves nothing about who did it. Whoever recovers finds out whether a user key is the real one
by whether it unwraps the user's thread keys. The public key belongs in the configuration, not in the key store: whoever
could replace it would be sent every user key made from then on.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

from .errors import DecryptError
from .values import pack

MARK = "hpke:1:"
_SUITE = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_256_GCM)


def generate() -> tuple[bytes, bytes]:
    """(private, public), 32 bytes each. The private half must not be stored where Wardroom runs."""
    private = X25519PrivateKey.generate()
    return private.private_bytes_raw(), private.public_key().public_bytes_raw()


def fingerprint(public: bytes) -> str:
    """Names a public key, so that the right private key can be found among several."""
    return hashlib.sha256(b"wardroom/recovery-key\0" + public).hexdigest()[:16]


def wrap(public: bytes, key: bytes, context: str) -> str:
    name = fingerprint(public)
    sealed = _SUITE.encrypt(key, X25519PublicKey.from_public_bytes(public), info=pack("wardroom/recovery", "1", name, context))
    return f"{MARK}{name}:{base64.b64encode(sealed).decode('ascii')}"


# What the key store has for a user is one such form for each kit, with spaces between, and at the end a code that only the user
# key could have made. So a new kit does not take the old one's place before it was tried, and a form that was damaged or
# exchanged is noticed when the key is next in use, and made again, instead of on the day it is needed.
def forms(kept: str | None) -> list[str]:
    return [f for f in (kept or "").split(" ") if f.startswith(MARK)]


def _code(user_key: bytes, made: list[str]) -> str:
    return "code:" + hmac.new(hashlib.sha256(b"wardroom/recovery-code\0" + user_key).digest(), " ".join(made).encode(), hashlib.sha256).hexdigest()


def for_kit(kept: str | None, public: bytes) -> str | None:
    return next((f for f in forms(kept) if f.startswith(f"{MARK}{fingerprint(public)}:")), None)


def other_kits(kept: str | None, public: bytes | None) -> bool:
    """Whether there is a form for a kit that is not this one (or for any, with none given)."""
    return any(public is None or not f.startswith(f"{MARK}{fingerprint(public)}:") for f in forms(kept))


def intact(kept: str | None, user_key: bytes) -> bool:
    return bool(kept) and hmac.compare_digest((kept or "").split(" ")[-1], _code(user_key, forms(kept)))


def cover(kept: str | None, public: bytes, inner: bytes, user_key: bytes, context: str) -> str:
    """What to keep, with a form for `public` as well. The forms of other kits stay if they are known to be good."""
    others = [f for f in forms(kept) if not f.startswith(f"{MARK}{fingerprint(public)}:")] if intact(kept, user_key) else []
    made = [*others, wrap(public, inner, context)]
    return " ".join([*made, _code(user_key, made)])


def only(kept: str | None, public: bytes, user_key: bytes) -> str | None:
    """Without the forms of other kits."""
    one = for_kit(kept, public)
    return f"{one} {_code(user_key, [one])}" if one else kept


def unwrap(private: bytes, kept: str, context: str) -> bytes:
    secret = X25519PrivateKey.from_private_bytes(private)
    public = secret.public_key().public_bytes_raw()
    name, wrapped = fingerprint(public), for_kit(kept, public)
    if wrapped is None:
        raise DecryptError("this was not wrapped for the recovery key given")
    try:
        sealed = base64.b64decode(wrapped[len(MARK) + len(name) + 1:], validate=True)
        return _SUITE.decrypt(sealed, secret, info=pack("wardroom/recovery", "1", name, context))
    except (InvalidTag, binascii.Error, ValueError):
        pass
    raise DecryptError("a user key does not unwrap with the recovery key: it was changed, or belongs to somebody else")
