"""The five shares of the recovery key (crypto/shares.py)."""
from __future__ import annotations

import sys
from itertools import combinations, permutations
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.crypto import recovery, shares  # noqa: E402
from wardroom.crypto.shares import BadShare  # noqa: E402


@pytest.fixture(scope="module")
def kit():
    return shares.make()


def test_any_three_make_the_key_and_no_two_do(kit):
    public, five = kit
    wrapped = recovery.wrap(public, b"a user key", "user:ann")
    keys = {shares.join(list(chosen), public) for chosen in combinations(five, 3)} | {shares.join(five, public)} | {shares.join(list(p), public) for p in permutations(five[1:4])}
    assert len(five) == 5 == len(set(five)) and len(keys) == 1
    assert recovery.unwrap(keys.pop(), wrapped, "user:ann") == b"a user key"
    for few in (five[:2], [five[0]] * 3, [five[0], five[0], five[1]], []):
        with pytest.raises(BadShare, match="3 different shares"):
            shares.join(few, public)


def test_two_shares_say_nothing_about_the_key(kit):
    """With any made-up third, another key comes out, which is not taken for the real one."""
    public, five = kit
    made_up = shares._write(five[0].split("-")[1], 5, bytes(16))
    with pytest.raises(BadShare, match="do not make the recovery key"):
        shares.join([*five[:2], made_up], public)


def test_every_single_slip_is_noticed(kit):
    public, five = kit
    text = five[2]
    for i, c in enumerate(text):
        for wrong in ("A" if c != "A" else "B", "7" if c != "7" else "6", ""):
            typed = text[:i] + wrong + text[i + 1:]
            if typed.replace("-", "") == text.replace("-", "") and i > 15:
                continue                                   # only a dash between two groups
            with pytest.raises(BadShare) as e:
                shares.join([five[0], five[1], typed], public)
            assert "3" in str(e.value) and typed not in str(e.value)
    for a in range(16, len(text) - 1):
        swapped = text[:a] + text[a + 1] + text[a] + text[a + 2:]
        if swapped.replace("-", "") != text.replace("-", ""):
            with pytest.raises(BadShare):
                shares.join([five[0], five[1], swapped], public)


def test_typed_as_people_type(kit):
    public, five = kit
    key = shares.join(five[:3], public)
    assert shares.join([five[0].lower(), f"  {five[1]} \n", five[2].replace("-", " - ")], public) == key
    assert shares.join([s[:15] + s[15:].replace("O", "0").replace("I", "1").replace("B", "8") for s in five[:3]], public) == key


def test_a_share_of_another_kit(kit):
    public, five = kit
    _, others = shares.make()
    with pytest.raises(BadShare, match="share 2 belongs to another kit"):
        shares.join([five[0], others[1], five[2]], public)
