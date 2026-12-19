"""Encrypted values (crypto/values.py) and what a scope accepts in each mode."""
from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.crypto import (DecryptError, KeyStore, Keyring, LocalKeyFile, Mode, NoKeys, PlaintextError, UnknownKey,  # noqa: E402
                             protect_plain, values)

PLACE = ("messages", "m1", "content")
TEXTS = ["", "hello", "Grüße 🚢 \u0000 漢字\n", '{"a": 1}', "wr-enc:1:abc:AAAA", "wr-plain:1:x", "wr-enc:", "x" * 100_000]


def ring_of(tmp_path, mode=Mode.REQUIRED):
    return Keyring(mode, KeyStore(tmp_path / "keys.db"), LocalKeyFile(tmp_path / "org.key"))


def scope_of(tmp_path, thread="t1", mode=Mode.REQUIRED, user="u1"):
    return asyncio.run(ring_of(tmp_path, mode).open_thread(user, thread, create=True))


@pytest.mark.parametrize("text", TEXTS)
@pytest.mark.parametrize("mode", Mode)
def test_round_trip(tmp_path, text, mode):
    scope = scope_of(tmp_path, mode=mode)
    stored = scope.encrypt(*PLACE, text)
    assert scope.decrypt(*PLACE, stored) == text
    if mode is not Mode.OFF:
        assert stored.startswith("wr-enc:1:") and (len(text) < 8 or text not in stored)
    elif not text.startswith("wr-"):
        assert stored == text


def test_off_needs_nothing():
    scope = asyncio.run(Keyring(Mode.OFF).open_thread("u", "t"))
    for text in TEXTS:
        assert scope.decrypt(*PLACE, scope.encrypt(*PLACE, text)) == text
    assert scope.blind_index("f", "v") == "v" and scope.blind_indexes("f", "v") == ["v"]
    with pytest.raises(ValueError):
        Keyring(Mode.REQUIRED)


def test_every_changed_byte_fails(tmp_path):
    scope = scope_of(tmp_path)
    stored = scope.encrypt(*PLACE, "some content")
    head, _, sealed = stored.rpartition(":")
    raw = bytearray(base64.b64decode(sealed))
    for i in range(len(raw)):                    # nonce, ciphertext and tag
        raw[i] ^= 1
        with pytest.raises(DecryptError):
            scope.decrypt(*PLACE, f"{head}:{base64.b64encode(raw).decode()}")
        raw[i] ^= 1
    for i in range(len(stored)):                 # and every character: mark, version, key id, base64
        for other in ("A", "é", "\n", ""):
            changed = stored[:i] + other + stored[i + 1:]
            if changed != stored:
                with pytest.raises(DecryptError):
                    scope.decrypt(*PLACE, changed)
    for end in range(len(stored)):
        with pytest.raises(DecryptError):
            scope.decrypt(*PLACE, stored[:end])
    for more in ("A", "=", "\n", " ", "AAAA"):
        with pytest.raises(DecryptError):
            scope.decrypt(*PLACE, stored + more)


@pytest.mark.parametrize("place", [("memory", "m1", "content"), ("messages", "m2", "content"), ("messages", "m1", "meta"),
                                   ("messages", ("m1", "content"), "content"), ("messagesm", "1", "content"), ("messages", "m1c", "ontent")])
def test_moved_value_fails(tmp_path, place):
    scope = scope_of(tmp_path)
    with pytest.raises(DecryptError):
        scope.decrypt(*place, scope.encrypt(*PLACE, "x"))


def test_moved_to_another_thread_or_key_id(tmp_path):
    ring = ring_of(tmp_path)

    async def go():
        a, b = [await ring.open_thread("u1", t, create=True) for t in ("a", "b")]
        stored = a.encrypt(*PLACE, "x")
        with pytest.raises(UnknownKey):
            b.decrypt(*PLACE, stored)
        ids = [values.key_id_of(s.encrypt(*PLACE, "x")) for s in (a, b)]
        with pytest.raises(DecryptError):
            b.decrypt(*PLACE, stored.replace(*ids))
    asyncio.run(go())


def test_associated_data_is_unambiguous():
    seen = {values.associated("k", *p) for p in [("a", "b", "c"), ("ab", "c", "d"), ("a", ("b", "c"), "d"), ("a", "bc", "d"), ("a", "b", "cd"),
                                                 ("a", ("b", "c", "d"), "e"), ("a", ("bc", "d"), "e"), ("a", "b\0c", "d"), ("a", "b:c", "d")]}
    assert len(seen) == 9
    assert values.associated("k", "t", "r", "c") != values.associated("j", "t", "r", "c")
    assert values.associated("k", "t", 7, "c") == values.associated("k", "t", "7", "c")
    assert values.pack("a", "") != values.pack("a") != values.pack("", "a")
    for bad in ("", True, None, 1.5, (), ("a", "")):
        with pytest.raises(ValueError):
            values.associated("k", "t", bad, "c")


def test_nonces_do_not_repeat(tmp_path):
    scope = scope_of(tmp_path)
    nonces = {base64.b64decode(scope.encrypt(*PLACE, "same").rpartition(":")[2])[:12] for _ in range(20_000)}
    assert len(nonces) == 20_000


def test_planted_plain_text(tmp_path):
    required = scope_of(tmp_path)
    for planted in ("", "hello", "wr-plain:1:hello", "WR-ENC:1:", " wr-enc:1:a:b"):
        with pytest.raises(DecryptError):
            required.decrypt(*PLACE, planted)
        with pytest.raises(DecryptError):        # converting must not turn it into something trusted either
            required.convert(*PLACE, planted)
    with pytest.raises(PlaintextError):
        required.decrypt(*PLACE, "hello")
    for wrong in (None, 5, b"bytes"):
        with pytest.raises(DecryptError):
            required.decrypt(*PLACE, wrong)
        with pytest.raises(TypeError):
            required.encrypt(*PLACE, wrong)


def test_a_marked_value_is_never_plain_text(tmp_path):
    for mode in (Mode.OFF, Mode.CONVERTING):
        scope = scope_of(tmp_path, mode=mode)
        for stored in ("wr-enc:", "wr-enc:1:", "wr-enc:1:abc", "wr-enc:2:a:b", "wr-enc:1:00:AAAA", "wr-plain:2:x", "wr-plain:"):
            with pytest.raises(DecryptError):
                scope.decrypt(*PLACE, stored)
        assert scope.decrypt(*PLACE, protect_plain("wr-enc:1:abc")) == "wr-enc:1:abc"


def test_conversion_there_and_back(tmp_path):
    rows = {f"m{i}": protect_plain(t) for i, t in enumerate(TEXTS)}

    async def run(mode, stop=None):
        scope = await ring_of(tmp_path, mode).open_thread("u1", "t1", create=True)
        changed = 0
        for row, stored in list(rows.items())[:stop]:
            new = scope.convert("messages", row, "content", stored)
            if new is not None:
                rows[row], changed = new, changed + 1
        return scope, changed

    def readable(scope):
        return [scope.decrypt("messages", r, "content", s) for r, s in rows.items()] == TEXTS

    scope, changed = asyncio.run(run(Mode.CONVERTING, stop=3))       # cut off
    assert changed == 3 and readable(scope)
    scope, changed = asyncio.run(run(Mode.CONVERTING))
    assert changed == len(TEXTS) - 3 and readable(scope)
    scope, changed = asyncio.run(run(Mode.REQUIRED))
    assert changed == 0 and readable(scope)
    scope, changed = asyncio.run(run(Mode.OFF))
    assert changed == len(TEXTS) and readable(scope) and rows["m1"] == "hello"


def test_before_a_thread_has_keys(tmp_path):
    async def go():
        scope = await ring_of(tmp_path, Mode.CONVERTING).open_thread("u1", "t1")
        assert scope.decrypt(*PLACE, "old") == "old"
        with pytest.raises(NoKeys):
            scope.encrypt(*PLACE, "new")
        with pytest.raises(NoKeys):
            await ring_of(tmp_path).open_thread("u1", "t1")
    asyncio.run(go())


def test_errors_do_not_carry_content(tmp_path):
    scope = scope_of(tmp_path)
    with pytest.raises(ValueError) as e:
        scope.encrypt(*PLACE, "secret-words \ud800")
    assert "secret-words" not in repr(e.value) and e.value.__context__ is None
    with pytest.raises(PlaintextError) as e:
        scope.decrypt(*PLACE, "secret-words")
    assert "secret-words" not in repr(e.value)


def test_blind_index_and_content_name(tmp_path):
    ring = ring_of(tmp_path)

    async def go():
        a, b = [await ring.open_thread("u1", t, create=True) for t in ("a", "b")]
        assert a.blind_index("kind", "x") == a.blind_index("kind", "x")
        different = {a.blind_index("kind", "x"), a.blind_index("kind", "y"), a.blind_index("name", "x"), b.blind_index("kind", "x"),
                     a.blind_index("kindx", ""), a.content_name(b"x"), b.content_name(b"x"), a.content_name(values.pack("kind", "x"))}
        assert len(different) == 8
        old, name = a.blind_index("kind", "x"), a.content_name(b"x")
        await ring.rotate_thread_key("u1", "a")
        assert a.blind_index("kind", "x") != old and old in a.blind_indexes("kind", "x") and a.blind_index("kind", "x") in a.blind_indexes("kind", "x")
        assert a.content_name(b"x") != name and "x" not in a.blind_indexes("kind", "x")
    asyncio.run(go())
