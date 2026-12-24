"""Security keys (WebAuthn), checked here with nothing but the `cryptography` package.

Only what can be checked properly is accepted:

  registration   attestation "none", which is what browsers send when the page asks for none. A key's make cannot be
                 proven that way; that it is the same key each time can, and that is what the signatures rest on
  algorithms     ES256 (ECDSA on P-256 with SHA-256) and EdDSA (Ed25519): what security keys use. Others are refused
  synced passkeys refused: authenticator data that says the key may be backed up elsewhere (BE) is not accepted, so
                 "security key" in the documents is true as far as the key says so of itself
  each signature the page's origin, the host as relying party, the user present and verified (a PIN or a touch of a
                 fingerprint), the challenge, and a signature counter that never goes back

A challenge here is not random: it is the SHA-256 of the exact act being signed (`digest`). So a signature says what it is
for, and nothing but this service has to be believed about it.
"""
from __future__ import annotations

import base64
import hashlib
import json
import struct
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

ES256, EDDSA = -7, -8
ALGORITHMS = (ES256, EDDSA)
UP, UV, BE, AT, ED = 0x01, 0x04, 0x08, 0x40, 0x80          # flags of authenticator data; BE: the key may be copied to other devices


class Refused(ValueError):
    """What is wrong, in a sentence for the person holding the key."""


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64u(text: Any) -> bytes:
    if not isinstance(text, str) or len(text) > 100_000:
        raise Refused("A part of the answer from the security key is missing.")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError):
        raise Refused("A part of the answer from the security key is not readable.") from None


def canonical(act: dict) -> str:
    """The one spelling of an act: what is hashed, signed and sent to the log."""
    return json.dumps(act, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(act: dict) -> bytes:
    return hashlib.sha256(canonical(act).encode("utf-8")).digest()


# ---------------------------------------------------------------------- CBOR, as much as WebAuthn uses
def cbor(data: bytes) -> Any:
    value, end = _item(data, 0, 0)
    if end != len(data):
        raise Refused("The security key's answer has something after its end.")
    return value


def cbor_prefix(data: bytes, at: int) -> tuple[Any, int]:
    """One item from `at`, and where it ends: a key in authenticator data is followed by extensions."""
    return _item(data, at, 0)


def _item(data: bytes, at: int, depth: int) -> tuple[Any, int]:
    if depth > 8 or at >= len(data):
        raise Refused("The security key's answer is cut short or nested too deeply.")
    first = data[at]
    major, info, at = first >> 5, first & 0x1F, at + 1
    if info < 24:
        n = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if at + size > len(data):
            raise Refused("The security key's answer is cut short.")
        n, at = int.from_bytes(data[at:at + size], "big"), at + size
    else:
        raise Refused("The security key's answer uses a form of CBOR that is not accepted here.")
    if major == 0:
        return n, at
    if major == 1:
        return -1 - n, at
    if major in (2, 3):
        if at + n > len(data):
            raise Refused("The security key's answer is cut short.")
        raw = data[at:at + n]
        try:
            return (raw if major == 2 else raw.decode("utf-8")), at + n
        except UnicodeDecodeError:
            raise Refused("The security key's answer has text that is not UTF-8.") from None
    if major == 4:
        out = []
        for _ in range(min(n, 64)):
            item, at = _item(data, at, depth + 1)
            out.append(item)
        if n > 64:
            raise Refused("The security key's answer is too long.")
        return out, at
    if major == 5:
        found: dict = {}
        if n > 64:
            raise Refused("The security key's answer is too long.")
        for _ in range(n):
            key, at = _item(data, at, depth + 1)
            if isinstance(key, (list, dict)) or key in found:
                raise Refused("The security key's answer has a map that is not accepted here.")
            found[key], at = _item(data, at, depth + 1)
        return found, at
    if major == 7 and info in (20, 21, 22):
        return {20: False, 21: True, 22: None}[info], at
    raise Refused("The security key's answer uses a form of CBOR that is not accepted here.")


# ---------------------------------------------------------------------- keys
@dataclass(frozen=True)
class PublicKey:
    alg: int
    der: bytes                    # SubjectPublicKeyInfo

    def verify(self, signature: bytes, signed: bytes) -> bool:
        key = serialization.load_der_public_key(self.der)
        try:
            if self.alg == ES256 and isinstance(key, ec.EllipticCurvePublicKey):
                key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
            elif self.alg == EDDSA and isinstance(key, ed25519.Ed25519PublicKey):
                key.verify(signature, signed)
            else:
                return False
        except (InvalidSignature, ValueError):
            return False
        return True


def cose_key(found: Any) -> PublicKey:
    if not isinstance(found, dict):
        raise Refused("The security key did not send a public key that can be read.")
    alg = found.get(3)
    if found.get(1) == 2 and alg == ES256 and found.get(-1) == 1:
        x, y = found.get(-2), found.get(-3)
        if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == len(y) == 32):
            raise Refused("The security key sent a P-256 key of the wrong size.")
        try:
            key = ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()).public_key()
        except ValueError:
            raise Refused("The security key sent a P-256 key that is not on the curve.") from None
    elif found.get(1) == 1 and alg == EDDSA and found.get(-1) == 6:
        x = found.get(-2)
        if not (isinstance(x, bytes) and len(x) == 32):
            raise Refused("The security key sent an Ed25519 key of the wrong size.")
        key = ed25519.Ed25519PublicKey.from_public_bytes(x)
    else:
        raise Refused(f"The security key uses algorithm {alg}. Only ES256 and EdDSA are checked here; use a key that offers one of them.")
    return PublicKey(alg, key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))


# ---------------------------------------------------------------------- what the browser hands over
@dataclass(frozen=True)
class AuthData:
    flags: int
    count: int
    credential_id: bytes | None
    key: PublicKey | None


def auth_data(raw: bytes, rp_id: str, *, registering: bool) -> AuthData:
    if len(raw) < 37:
        raise Refused("The security key's answer is cut short.")
    if raw[:32] != hashlib.sha256(rp_id.encode()).digest():
        raise Refused(f"The security key signed for another site than {rp_id}.")
    flags, count = raw[32], struct.unpack(">I", raw[33:37])[0]
    if not flags & UP:
        raise Refused("The security key did not see anybody touch it.")
    if not flags & UV:
        raise Refused("The security key did not check who holds it. Set a PIN on it (or a fingerprint), then try again.")
    if flags & BE:
        raise Refused("This is a passkey that can be copied to other devices (synced), not a security key that keeps its key to itself. Use a hardware security key.")
    credential_id, key, at = None, None, 37
    if registering:
        if not flags & AT or len(raw) < 55:
            raise Refused("The security key did not send its public key.")
        length = struct.unpack(">H", raw[53:55])[0]
        credential_id, at = raw[55:55 + length], 55 + length
        if len(credential_id) != length or not 16 <= length <= 1023:
            raise Refused("The security key sent an id of a wrong size.")
        found, at = cbor_prefix(raw, at)
        key = cose_key(found)
    if flags & ED:
        _, at = cbor_prefix(raw, at)
    if at != len(raw):
        raise Refused("The security key's answer has something after its end.")
    return AuthData(flags, count, credential_id, key)


def client_data(raw: bytes, kind: str, challenge: bytes, origin: str) -> None:
    try:
        said = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("The browser's part of the answer is not readable.") from None
    if not isinstance(said, dict) or said.get("type") != kind:
        raise Refused("The answer is for something else than was asked.")
    if said.get("challenge") != b64u(challenge):
        raise Refused("The security key signed something else than what is asked for here. Nothing was changed.")
    if said.get("origin") != origin or said.get("crossOrigin") is True:
        raise Refused(f"The security key was used on another page than {origin}.")


@dataclass(frozen=True)
class Registered:
    credential_id: bytes
    key: PublicKey
    count: int


def register(answer: dict, challenge: bytes, rp_id: str, origin: str) -> Registered:
    """`answer` is what the page sends of `navigator.credentials.create()`: {id, clientDataJSON, attestationObject}, base64url."""
    client_data(unb64u(answer.get("clientDataJSON")), "webauthn.create", challenge, origin)
    attestation = cbor(unb64u(answer.get("attestationObject")))
    if not isinstance(attestation, dict) or not isinstance(attestation.get("authData"), bytes):
        raise Refused("The security key's answer is not readable.")
    if attestation.get("fmt") != "none" or attestation.get("attStmt") not in ({}, None):
        raise Refused(f"The security key sent an attestation of the form '{attestation.get('fmt')}', which is not checked here. "
                      "This page asks for none; a browser that is told to send one anyway cannot be used to register.")
    found = auth_data(attestation["authData"], rp_id, registering=True)
    if found.credential_id != unb64u(answer.get("id")):
        raise Refused("The security key's id does not match what the browser said.")
    return Registered(found.credential_id, found.key, found.count)        # type: ignore[arg-type]


def check(answer: dict, challenge: bytes, rp_id: str, origin: str, key: PublicKey, count: int) -> int:
    """A signature from `navigator.credentials.get()`: {id, clientDataJSON, authenticatorData, signature}. Returns the new
    count, to be stored. Refused says why it does not hold."""
    data, raw_client = unb64u(answer.get("authenticatorData")), unb64u(answer.get("clientDataJSON"))
    client_data(raw_client, "webauthn.get", challenge, origin)
    found = auth_data(data, rp_id, registering=False)
    if not key.verify(unb64u(answer.get("signature")), data + hashlib.sha256(raw_client).digest()):
        raise Refused("The signature does not hold. Nothing was changed.")
    if (found.count or count) and found.count <= count:
        raise Refused("The security key's counter went back, which a copied key would do. It is not accepted; ask another administrator to look into it.")
    return found.count
