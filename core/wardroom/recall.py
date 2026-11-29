"""Finding things by what they are about rather than by their exact wording.

`matches` scores a short text against a query: words are compared by their stems, in any order. `search_transcripts`
looks through what agents wrote, the commands they ran and the output they got, newest first.
"""
from __future__ import annotations

import json
import math
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .db import DB

WORD = re.compile(r"[a-z0-9_]+")
STOP = frozenset("a an and are as at be by for from how in is it of on or that the this to was what when where which who why with".split())
RADIUS = 300
SCAN_ROWS = 1500


def words(text: str) -> list[str]:
    return WORD.findall((text or "").lower())


def terms(query: str) -> list[str]:
    found = list(dict.fromkeys(words(query)))
    return [w for w in found if w not in STOP] or found


def same(q: str, w: str) -> bool:
    """Whether two words share a stem: equal, or one extends the other, or they differ only in their endings."""
    if q == w:
        return True
    if min(len(q), len(w)) < 4:
        return False
    stem = max(4, min(len(q), len(w)) - 3)
    return q.startswith(w) or w.startswith(q) or (q[:stem] == w[:stem] and abs(len(q) - len(w)) <= 4)


def matches(query: str, title: str, body: str = "") -> float:
    """0 when the text is not about the query; otherwise higher is better. At least half the words must be there."""
    q = terms(query)
    if not q:
        return 0.0
    if query.strip().lower() in f"{title}\n{body}".lower():
        return 100.0 + len(q)
    head, rest = set(words(title)), set(words(body))
    score = hit = 0.0
    for t in q:
        if any(same(t, w) for w in head):
            score, hit = score + 3, hit + 1
        elif any(same(t, w) for w in rest):
            score, hit = score + 1, hit + 1
    return score if hit >= math.ceil(len(q) / 2) else 0.0


def block_text(block: dict) -> str:
    t = block.get("type")
    if t == "text":
        return block.get("text") or ""
    if t == "tool_use":
        return f"{block.get('name')}: {json.dumps(block.get('input'), ensure_ascii=False)}"
    if t == "tool_result":
        c = block.get("content")
        return c if isinstance(c, str) else "\n".join(str(b.get("text") or "") for b in c or [] if isinstance(b, dict))
    if t == "compaction":
        return str(block.get("content") or "")
    return ""


LABEL = {"tool_use": "what it ran", "tool_result": "the output it got"}


def search_transcripts(db: "DB", agent_ids: list[str], query: str, limit: int) -> list[dict]:
    """Passages from these agents' transcripts, best match first, newest first among equals."""
    q = terms(query)
    if not q or not agent_ids:
        return []
    marks = ",".join("?" * len(agent_ids))
    # Stems narrow the rows in SQL; anything that could match holds at least one of them.
    likes = [f"%{t[:max(4, len(t) - 3)] if len(t) >= 4 else t}%" for t in q]
    rows = db.all(f"SELECT agent_id, seq, role, content, created_at FROM transcript WHERE agent_id IN ({marks}) AND role IN ('user','assistant') "
                  f"AND ({' OR '.join(['content LIKE ?'] * len(likes))}) ORDER BY created_at DESC, seq DESC LIMIT {SCAN_ROWS}", *agent_ids, *likes)
    exact = re.compile(re.escape(query.strip()), re.IGNORECASE)
    loose = [re.compile(r"\b" + re.escape(t[:max(4, len(t) - 3)] if len(t) >= 4 else t), re.IGNORECASE) for t in q]
    need = math.ceil(len(q) / 2)
    out: list[tuple[float, int, dict]] = []
    for n, row in enumerate(rows):
        content = json.loads(row["content"])
        for block in content if isinstance(content, list) else []:
            text = block_text(block) if isinstance(block, dict) else ""
            if not text or text.startswith("<session_context>"):
                continue
            hit = exact.search(text)
            score = 100.0
            if not hit:
                found = [m for m in (r.search(text) for r in loose) if m]
                if len(found) < need:
                    continue
                hit, score = found[0], float(len(found))
            start, end = max(0, hit.start() - RADIUS), min(len(text), hit.end() + RADIUS)
            out.append((-score, n, {"agent_id": row["agent_id"], "at": row["created_at"],
                                    "from": LABEL.get(block["type"]) or ("what it wrote" if row["role"] == "assistant" else "what it was sent"),
                                    "text": ("… " if start else "") + text[start:end] + (" …" if end < len(text) else "")}))
    return [x for _, _, x in sorted(out, key=lambda e: e[:2])[:limit]]
