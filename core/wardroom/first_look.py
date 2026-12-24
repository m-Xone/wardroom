"""A cheap first look before a search with a regular expression.

`re` tries a case-insensitive expression with many alternatives at every place of a text, about 0.1 ms for each KB. Nearly every text has none
of the words that a match would have to contain, and to look for a word is a hundred times as fast. The words are taken from the parsed
expression itself, so that nobody has to keep a list of them; an expression without any is searched for as ever. What is found is the
same in every case (test_first_look.py)."""
from __future__ import annotations

import re

try:
    from re import _constants as _c, _parser          # not a public part of Python: without it there is no first look, and all still works
except ImportError:                                    # pragma: no cover
    _c = _parser = None                                # type: ignore[assignment]

SHORTEST, MOST_WORDS = 2, 80
# What `re` takes for an ASCII letter when case does not matter, and `lower()` does not make one.
ODD = {"\u0130": "i", "\u0131": "i", "\u017f": "s", "\u212a": "k"}


def folded(text: str) -> str:
    if not text.isascii():
        for odd, plain in ODD.items():
            text = text.replace(odd, plain)
    return text.lower()


def _better(a: set[str] | None, b: set[str] | None) -> set[str] | None:
    """Of two sets that a match has a word of, the one that says more: longer words, then fewer."""
    if not a or not b:
        return a or b
    return max(a, b, key=lambda s: (min(map(len, s)), -len(s)))


def _needed(parsed) -> set[str] | None:
    """Words, of which every match has at least one; None if that cannot be said."""
    best: set[str] | None = None
    run = ""
    for op, arg in parsed:
        if op is _c.LITERAL and arg < 128:
            run += chr(arg).lower()
            continue
        if op is _c.AT:                    # a place, which takes up nothing: the letters before and after it stand together
            continue
        best, run = _better(best, {run} if run else None), ""
        if op is _c.SUBPATTERN:
            best = _better(best, _needed(arg[-1]))
        elif op in (_c.MAX_REPEAT, _c.MIN_REPEAT) and arg[0] >= 1:
            best = _better(best, _needed(arg[2]))
        elif op is _c.BRANCH:
            each = [_needed(p) for p in arg[1]]
            if all(each):
                best = _better(best, set().union(*each))          # type: ignore[arg-type]
    return _better(best, {run} if run else None)


def words_of(rx: re.Pattern) -> tuple[str, ...]:
    if _parser is None:
        return ()
    words = _needed(_parser.parse(rx.pattern, rx.flags & ~re.DEBUG)) or set()
    words = {w for w in words if not any(o != w and o in w for o in words)}          # `sock` finds `docker.sock` as well
    return tuple(sorted(words)) if words and len(words) <= MOST_WORDS and min(map(len, words)) >= SHORTEST else ()


class Quick:
    """Alternatives, each an expression of its own, of which only `search` is wanted. What is found is what `one|two|three` finds:
    the first place at which any matches, and there the alternative that is named first."""

    def __init__(self, *parts: str, flags: int = re.IGNORECASE):
        self.rx = re.compile("|".join(parts), flags)
        self.parts = [(rx, words_of(rx)) for rx in (re.compile(p, flags) for p in parts)]

    def search(self, text: str) -> re.Match | None:
        low, best = folded(text), None
        for rx, words in self.parts:
            if words and not any(w in low for w in words):
                continue
            m = rx.search(text)
            if m and (best is None or m.start() < best.start()):
                best = m
        return best
