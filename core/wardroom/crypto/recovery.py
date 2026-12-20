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


def unwrap(private: bytes, wrapped: str, context: str) -> bytes:
    secret = X25519PrivateKey.from_private_bytes(private)
    name = fingerprint(secret.public_key().public_bytes_raw())
    if not wrapped.startswith(f"{MARK}{name}:"):
        raise DecryptError("this was not wrapped for the recovery key given")
    try:
        sealed = base64.b64decode(wrapped[len(MARK) + len(name) + 1:], validate=True)
        return _SUITE.decrypt(sealed, secret, info=pack("wardroom/recovery", "1", name, context))
    except (InvalidTag, binascii.Error, ValueError):
        pass
    raise DecryptError("a user key does not unwrap with the recovery key: it was changed, or belongs to somebody else")
