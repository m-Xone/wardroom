"""Three-way merge of text, by lines."""
from __future__ import annotations

from difflib import SequenceMatcher

MAX_LINES = 20_000
OURS, MID, THEIRS = "<<<<<<< yours", "=======", ">>>>>>> already in the workspace"


def _changes(base: list[str], new: list[str]) -> list[tuple[int, int, list[str]]]:
    return [(i1, i2, new[j1:j2]) for tag, i1, i2, j1, j2 in SequenceMatcher(None, base, new, autojunk=False).get_opcodes() if tag != "equal"]


def _apply(base: list[str], start: int, end: int, hunks: list[tuple[int, int, list[str]]]) -> list[str]:
    out, at = [], start
    for i1, i2, lines in hunks:
        out += base[at:i1] + lines
        at = i2
    return out + base[at:end]


def merge3(base: str, ours: str, theirs: str) -> tuple[str, int]:
    """(merged text, number of conflicts). Changes that overlap or touch, and differ, conflict and are both shown."""
    b, o, t = (x.splitlines(keepends=True) for x in (base, ours, theirs))
    if max(len(b), len(o), len(t)) > MAX_LINES:
        return ours, 1
    left, right = _changes(b, o), _changes(b, t)
    out: list[str] = []
    at = conflicts = i = j = 0
    while i < len(left) or j < len(right):
        start = min(x[0] for x in left[i:i + 1] + right[j:j + 1])
        end, mine, yours = start, [], []
        # Gather every hunk of either side that overlaps or touches the region, until it stops growing.
        while True:
            if i < len(left) and left[i][0] <= end and (left[i][0] < end or left[i][0] == start or yours or not mine):
                mine.append(left[i]); end = max(end, left[i][1]); i += 1
            elif j < len(right) and right[j][0] <= end and (right[j][0] < end or right[j][0] == start or mine or not yours):
                yours.append(right[j]); end = max(end, right[j][1]); j += 1
            else:
                break
        out += b[at:start]
        a_text, b_text = _apply(b, start, end, mine), _apply(b, start, end, yours)
        if not yours or a_text == b_text:
            out += a_text
        elif not mine:
            out += b_text
        else:
            conflicts += 1
            nl = lambda lines: lines and not lines[-1].endswith("\n") and ["\n"] or []
            out += [OURS + "\n", *a_text, *nl(a_text), MID + "\n", *b_text, *nl(b_text), THEIRS + "\n"]
        at = end
    return "".join(out + b[at:]), conflicts
