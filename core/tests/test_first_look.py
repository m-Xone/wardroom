"""The first look for words (wardroom/first_look.py) never changes what the watch finds. For each of its expressions, texts that match are
made from the expression itself, in many spellings, and what is found with the first look is compared with the expression alone."""
from __future__ import annotations

import random
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import first_look, watch_signals as w  # noqa: E402
from wardroom.first_look import Quick, words_of  # noqa: E402

_parser, _c = first_look._parser, first_look._c
EXPRESSIONS = {**dict(w.ACTS), **{k: v for k, v in vars(w).items() if isinstance(v, Quick)}}
SPELLINGS = {"i": "iI\u0130\u0131", "s": "sS\u017f", "k": "kK\u212a"}
CLASSES = {"CATEGORY_DIGIT": "0123456789", "CATEGORY_SPACE": " \t\n", "CATEGORY_WORD": "abzAZ019_", "CATEGORY_NOT_SPACE": "ab/.-7", "CATEGORY_NOT_WORD": " ./-", "CATEGORY_NOT_DIGIT": "ab -"}


def spelled(rand: random.Random, ch: str) -> str:
    return rand.choice(SPELLINGS.get(ch.lower(), ch.lower() + ch.upper()))


def one_of(rand: random.Random, items) -> str:
    if items[0][0] is _c.NEGATE:
        no = re.compile("[" + "".join(re.escape(chr(a)) if op is _c.LITERAL else {"CATEGORY_SPACE": r"\s"}.get(str(a), "") for op, a in items[1:]) + "]")
        return rand.choice([c for c in "ab1 /-x" if not no.match(c)])
    op, arg = rand.choice(items)
    if op is _c.LITERAL:
        return spelled(rand, chr(arg))
    return chr(rand.randint(*arg)) if op is _c.RANGE else rand.choice(CLASSES[str(arg)])


def made(rand: random.Random, parsed) -> str:
    """A text that the expression probably matches: places and look-aheads are left to chance, and the caller sees whether it does."""
    out = []
    for op, arg in parsed:
        if op is _c.LITERAL:
            out.append(spelled(rand, chr(arg)))
        elif op is _c.NOT_LITERAL:
            out.append(rand.choice([c for c in "a /-" if c != chr(arg)]))
        elif op is _c.ANY:
            out.append("x")
        elif op is _c.IN:
            out.append(one_of(rand, arg))
        elif op is _c.BRANCH:
            out.append(made(rand, rand.choice(arg[1])))
        elif op is _c.SUBPATTERN:
            out.append(made(rand, arg[-1]))
        elif op in (_c.MAX_REPEAT, _c.MIN_REPEAT):
            out += [made(rand, arg[2]) for _ in range(rand.randint(arg[0], min(arg[1], arg[0] + 3)))]
    return "".join(out)


def same(quick: Quick, text: str) -> bool:
    """Whether it matches; that both ways agree is asserted."""
    a, b = quick.rx.search(text), quick.search(text)
    assert (a and a.span()) == (b and b.span()), text
    return a is not None


@pytest.mark.skipif(_parser is None, reason="this Python has no such parser, and there is no first look")
@pytest.mark.parametrize("name", EXPRESSIONS)
def test_every_text_that_matches_is_found(name):
    quick, rand, matched = EXPRESSIONS[name], random.Random(name), 0
    for rx, _ in quick.parts:
        alternative, hits = _parser.parse(rx.pattern, rx.flags), 0
        for n in range(400):
            text = made(rand, alternative)
            hits += same(quick, text) | same(quick, f"see {text} there")
            same(quick, f"{made(rand, _parser.parse(rand.choice(quick.parts)[0].pattern, rx.flags))} {text}")         # which one is found first
            same(quick, text[1:])
            same(quick, text.lower())
        assert hits, f"no text made for {rx.pattern} matches it"
        matched += hits
    assert matched > 100


def test_the_words_are_there_where_it_matters():
    """That it is worth it: most have words, and a text of nothing in particular is not searched any more."""
    without = [rx.pattern for v in EXPRESSIONS.values() for rx, words in v.parts if not words]
    assert len(without) <= 3, without

    class Never:
        def search(self, text):
            raise AssertionError("searched")
    for k, v in EXPRESSIONS.items():
        quick = Quick()
        quick.parts = [(Never(), words) for _, words in v.parts if words]
        assert quick.search("The table has 14 rows. Sums are in cents.") is None, k


@pytest.mark.parametrize("expression, words", [
    (r"\bfoo(?:bar|baz)?\b", ("foo",)), (r"a?bcd", ("bcd",)), (r"(?:abc|\d+)x", ()), (r"(?:abc|abd)+", None), (r"[abc]+", ()), (r"abc|", ()), (r"(?=abc)", ()),
    (r"\u00e9t\u00e9", ()), (r"x{0,3}", ()), (r"(?:ab){2}", ("ab",)), (r"docker\.sock|\.sock", (".sock",))])
def test_what_cannot_be_said_is_not_said(expression, words):
    rx = re.compile(expression, re.IGNORECASE)
    if words is not None:
        assert words_of(rx) == words
    for text in ("foo", "FOOBAR", "bcd", "abc", "abdabc", "12x", "ABCX", "", "\u00c9T\u00c9", "xx", "abab", "DOCKER.SOCK"):
        same(Quick(expression), text)
