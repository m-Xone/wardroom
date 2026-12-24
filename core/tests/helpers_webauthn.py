"""A security key in software, answering as a browser passes a real one's answers on (WebAuthn level 2)."""
from __future__ import annotations

import hashlib
import json
import os
import struct

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from wardroom.unlock.webauthn import AT, UP, UV, b64u, unb64u


def cbor(value) -> bytes:
    def head(major: int, n: int) -> bytes:
        if n < 24:
            return bytes([major << 5 | n])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size):
                return bytes([major << 5 | info]) + n.to_bytes(size, "big")
        raise ValueError(n)
    if value is True or value is False or value is None:
        return bytes([0xF5 if value is True else 0xF4 if value is False else 0xF6])
    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        raw = value.encode()
        return head(3, len(raw)) + raw
    if isinstance(value, list):
        return head(4, len(value)) + b"".join(cbor(v) for v in value)
    if isinstance(value, dict):
        return head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())
    raise TypeError(type(value))


class SoftKey:
    def __init__(self, alg: str = "es256", rp_id: str = "wardroom.example", origin: str = "https://wardroom.example"):
        self.alg, self.rp_id, self.origin = alg, rp_id, origin
        self.id = os.urandom(32)
        self.count = 0
        self.flags = UP | UV
        self.key = {"es256": lambda: ec.generate_private_key(ec.SECP256R1()), "ed25519": ed25519.Ed25519PrivateKey.generate,
                    "rs256": lambda: rsa.generate_private_key(public_exponent=65537, key_size=2048)}[alg]()

    def cose(self) -> dict:
        pub = self.key.public_key()
        if self.alg == "es256":
            n = pub.public_numbers()
            return {1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")}
        if self.alg == "ed25519":
            return {1: 1, 3: -8, -1: 6, -2: pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)}
        n = pub.public_numbers()
        return {1: 3, 3: -257, -1: n.n.to_bytes(256, "big"), -2: n.e.to_bytes(3, "big")}

    def _client(self, kind: str, challenge: bytes, origin: str | None = None) -> bytes:
        return json.dumps({"type": kind, "challenge": b64u(challenge), "origin": origin or self.origin, "crossOrigin": False}).encode()

    def create(self, options: dict, *, fmt: str = "none", rp_id: str | None = None, origin: str | None = None) -> dict:
        challenge = unb64u(options["challenge"])
        data = hashlib.sha256((rp_id or self.rp_id).encode()).digest() + bytes([self.flags | AT]) + struct.pack(">I", self.count)
        data += bytes(16) + struct.pack(">H", len(self.id)) + self.id + cbor(self.cose())
        statement = {} if fmt == "none" else {"alg": -7, "sig": b"x"}
        return {"id": b64u(self.id), "clientDataJSON": b64u(self._client("webauthn.create", challenge, origin)),
                "attestationObject": b64u(cbor({"fmt": fmt, "attStmt": statement, "authData": data}))}

    def get(self, options: dict, *, rp_id: str | None = None, origin: str | None = None, challenge: bytes | None = None) -> dict:
        challenge = challenge if challenge is not None else unb64u(options["challenge"])
        self.count += 1
        data = hashlib.sha256((rp_id or self.rp_id).encode()).digest() + bytes([self.flags]) + struct.pack(">I", self.count)
        client = self._client("webauthn.get", challenge, origin)
        signed = data + hashlib.sha256(client).digest()
        sig = self.key.sign(signed, ec.ECDSA(hashes.SHA256())) if self.alg == "es256" else self.key.sign(signed)
        return {"id": b64u(self.id), "clientDataJSON": b64u(client), "authenticatorData": b64u(data), "signature": b64u(sig)}
