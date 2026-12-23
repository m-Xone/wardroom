"""What Wardroom and its app host say to each other is signed, and the secrets for it are never sent: Stoa's token for what Wardroom has it
do, and `gate-key` for what Stoa asks about visitors (stoa/stoa/gate.py has the same functions). A program that takes the port of one
of them while that is down learns nothing it could use, and is not believed."""
from __future__ import annotations

import hmac
import time

FRESH_SECONDS = 30              # how long something signed is good for


def sign(key: bytes, what: str, nonce: str, about: str, body: bytes) -> str:
    """What the two services put beside what they say to each other (stoa/stoa/gate.py has the same)."""
    return hmac.new(key, f"{what}\n{nonce}\n{about}\n".encode() + body, "sha256").hexdigest()


def signed(key: bytes, what: str, nonce: str, about: str, body: bytes, signature: str) -> bool:
    return bool(key) and hmac.compare_digest(sign(key, what, nonce, about, body).encode(), signature.encode("utf-8", "surrogateescape"))


def in_time(at: str) -> bool:
    """Whether something signed is from just now, by the clock that both services read. If that jumps while it is on its way, it is refused
    once. Stoa then goes by its last answer for a few seconds, and what it asks next has the new time."""
    return at.isascii() and at.isdigit() and len(at) < 12 and abs(time.time() - int(at)) <= FRESH_SECONDS
