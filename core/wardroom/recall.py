"""Finding things by what they are about rather than by their exact wording.

`matches` scores a short text against a query: words are compared by their stems, in any order.

`History` searches the transcripts of agents: what they wrote, what they were sent, the commands they ran, the output they
got, and the summaries of their earlier work. Each is cut into passages of about a thousand characters. A passage of output is
indexed with the command it came from and what the agent said it was doing, so that a bare figure is found by what it is
the figure of. SQLite's full-text search ranks them (BM25, English stems); without it, the same is worked out here, slower.

The index is in memory only, for every install: it is made from the transcript when an agent's history is first searched,
follows the transcript from then on, and is let go when it has not been used for longest, when the thread is deleted, or when
the keys to the namespace are dropped (sealing.py). So it never puts on the disk in clear text what is encrypted there.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import DB

WORD = re.compile(r"[a-z0-9_]+")
STOP = frozenset("a an and are as at be by for from how in is it of on or that the this to was what when where which who why with".split())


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


def fts5() -> bool:
    """Whether this Python's SQLite can search text."""
    try:
        with sqlite3.connect(":memory:") as conn:
            conn.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize='porter unicode61')")
        return True
    except sqlite3.Error:
        return False


PASSAGE = 1000                 # characters of one passage, about
AROUND = 300                   # ... and how much of what is before and after it is shown with it
OVERLAP = 120                  # of the passage before, so that a phrase across the seam is found
MAX_CHARS = 48_000_000         # of transcripts held in all; the longest unused are let go first
MAX_ONE = 24_000_000           # of one agent's, the latest
SLICE = 0.02                   # seconds of work before the event loop gets a turn
BATCH = 8                      # rows read at a time; one can hold several results of 60,000 characters
MAX_QUERY = 600                # characters of a question, and ...
MAX_WORDS = 24                 # ... words of it, that are looked for; the rest is left out
CANDIDATES = 400               # passages whose wording is looked at closely, for each agent
WINDOW = 160                   # characters in which words count as standing together
# Words of a question that say nothing about what is looked for.
ASKING = frozenset("did do does done we i me my you your our us be been was were will would could should can has have had than then much many there about into "
                   "if not no any so also just get got".split())
READ_CHARS = 12_000            # what reading on from a place returns
KINDS = {"wrote": "what it wrote", "command": "what it ran", "output": "the output it got", "received": "what it was sent",
         "summary": "a summary of its earlier work"}
WEIGHT = {"wrote": 1.1, "command": 1.0, "output": 1.0, "received": 1.0, "summary": 0.7}       # the original is better evidence than a summary of it
LOOKING_BACK = ("recall", "consult_ancestors")         # their questions and answers would be found instead of what they are about
# What looks like a path is cut out first and then judged, and so are words: one expression for both takes time in the square of
# the length of a text without spaces.
PATHLIKE = re.compile(r"[\w.@~/\\-]+")
EXTENSION = re.compile(r"[\w-]\.[A-Za-z][A-Za-z0-9]{0,7}\Z")
CAMEL = re.compile(r"[a-z0-9][A-Z]")
PLACE = re.compile(r"(ag_[A-Za-z0-9]+):(\d+)(?:\.(\d+))?(?:\+(\d+))?")


def _said(value: Any) -> str:
    """The text of a tool result, whatever its form."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        value = [value]
    return "\n".join(" ".join(str(b[k]) for k in ("title", "url", "text", "content") if isinstance(b.get(k), str)) for b in value or [] if isinstance(b, dict))


def pieces(role: str, content: Any) -> list[tuple[int, str, str, dict]]:
    """What there is to read in a row of a transcript: (block, kind, text, block itself). Thinking is left out."""
    if role == "system":
        return [(0, "received", content if isinstance(content, str) else _said(content), {})]
    out = []
    for n, b in enumerate(content if isinstance(content, list) else []):
        t = b.get("type") if isinstance(b, dict) else None
        if t == "text":
            out.append((n, "wrote" if role == "assistant" else "received", b.get("text") or "", b))
        elif t in ("tool_use", "server_tool_use"):
            args = b.get("input") if isinstance(b.get("input"), dict) else {}
            out.append((n, "command", "\n".join([str(b.get("name")), *(f"{k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}" for k, v in args.items())]), b))
        elif t == "tool_result" or (t or "").endswith("_tool_result"):
            out.append((n, "output", _said(b.get("content")), b))
        elif t == "compaction":
            out.append((n, "summary", b.get("content") or "", b))
    return [p for p in out if p[2] and not p[2].startswith("<session_context>")]


def files_in(text: str) -> list[str]:
    return [p for p in (m.rstrip(".-") for m in PATHLIKE.findall(text)) if len(p) <= 300 and EXTENSION.search(p[-12:])][:40]


def camel_words(text: str) -> str:
    """parseHTTPDate and the like, with a gap where a new word begins."""
    found = [w for w in re.findall(r"\w+", text) if len(w) <= 80 and CAMEL.search(w)][:60]
    return " ".join(CAMEL.sub(lambda m: f"{m[0][0]} {m[0][1]}", w) for w in found)


class Gently:
    """Runs generators to their end, one after the other, and lets other work go on between their steps."""

    def __init__(self) -> None:
        self.began = time.monotonic()

    async def run(self, steps: Any) -> Any:
        while True:
            try:
                next(steps)
            except StopIteration as done:
                return done.value
            if time.monotonic() - self.began > SLICE:
                await asyncio.sleep(0)
                self.began = time.monotonic()


def split(text: str) -> list[tuple[int, str]]:
    """Passages that together are the text, each ending at a line if one ends near, or else between words: (where, text)."""
    out, at = [], 0
    while len(text) - at > PASSAGE * 1.3:
        window = text[at:at + PASSAGE]
        cut = max(window.rfind("\n", PASSAGE // 2), 0) or max(window.rfind(" ", PASSAGE // 2), 0)
        cut = cut + 1 if cut else PASSAGE
        out.append((at, text[at:at + cut]))
        at += cut
    return [*out, (at, text[at:])]


def together(text: str, rare: dict[str, float]) -> float:
    """How much of what is looked for stands close together somewhere in the text: words of one sentence are about each other,
    words that are merely in the same file often are not. `rare`: the words, and what each is worth."""
    places = sorted((m.start(), w) for w in rare for m in re.finditer(r"(?<![a-z0-9])" + re.escape(w[:max(4, len(w) - 3)] if len(w) > 4 else w), text, re.IGNORECASE))
    best, first, inside = 0.0, 0, []
    for at, w in places:
        inside.append(w)
        while at - places[first][0] > WINDOW:
            inside.pop(0)
            first += 1
        best = max(best, sum(rare[x] for x in set(inside)))
    return best


class _Index:
    """One agent's history. A connection of its own, so that letting go of it frees all of it at once."""

    def __init__(self, namespace: str | None, use_fts: bool):
        self.namespace, self.fts = namespace, use_fts
        self.chars, self.seq, self.cut_off = 0, 0, False
        self.calls: dict[str, tuple[str, str, str]] = {}         # id of a tool call -> its name, what it says, its file
        self.lead = ""                                          # what the agent last said it was doing
        self.conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.conn.execute("PRAGMA temp_store=MEMORY")           # nothing of this in a temporary file either
        self.conn.execute("CREATE TABLE p (id INTEGER PRIMARY KEY, seq INT, block INT, start INT, kind TEXT, at TEXT, files TEXT, text TEXT, about TEXT, command TEXT)")
        if use_fts:
            self.conn.execute("CREATE VIRTUAL TABLE f USING fts5(text, about, files, content='p', content_rowid='id', tokenize=\"porter unicode61 remove_diacritics 2\")")

    def add(self, row: dict) -> Any:
        """Take a row in, passage by passage (see `Gently`)."""
        content = json.loads(row["content"])
        for n, kind, text, block in pieces(row["role"], content):
            name, about, file, said = "", "", "", ""
            if kind == "command":
                args = block.get("input") if isinstance(block.get("input"), dict) else {}
                name, file = str(block.get("name")), str(args.get("path") or args.get("file") or args.get("source") or "")
                about = self.lead
                self.calls[str(block.get("id"))] = (name, text[:300], file)
            elif kind == "output":
                name, said, file = self.calls.pop(str(block.get("tool_use_id")), ("", "", ""))
                about = f"{said}\n{self.lead}"
            elif kind == "wrote":
                self.lead = text[-300:]
            if name in LOOKING_BACK:
                continue
            before = ""
            for start, part in split(text):
                files = " ".join(dict.fromkeys([*([file] if file else []), *files_in(part)]))
                values = (part, f"{before} {about} {camel_words(part)}", files)
                cur = self.conn.execute("INSERT INTO p (seq, block, start, kind, at, files, text, about, command) VALUES (?,?,?,?,?,?,?,?,?)",
                                        (row["seq"], n, start, kind, row["created_at"], files, part, values[1], " ".join(said.split()) if kind == "output" else ""))
                if self.fts:
                    self.conn.execute("INSERT INTO f (rowid, text, about, files) VALUES (?,?,?,?)", (cur.lastrowid, *values))
                before = part[-OVERLAP:]
                self.chars += len(part)
                yield
        self.seq = row["seq"]

    # ------------------------------------------------------------------ looking
    def _having(self, word: str) -> Any:
        """The passages with this word or phrase, and how well each fits (higher is better). A generator."""
        if self.fts:
            quoted = '"' + word.replace('"', " ") + '"'
            for match in (quoted, f'"{word[:max(4, len(word) - 3)]}"*' if word.isalnum() and len(word) > 4 else None):
                if match:
                    try:
                        found = {r[0]: -r[1] for r in self.conn.execute("SELECT rowid, bm25(f, 1.0, 0.4, 0.6) FROM f WHERE f MATCH ?", (match,))}
                    except sqlite3.OperationalError:          # nothing in it but signs
                        return {}
                    if found:
                        return found
            return {}
        parts = words(word)
        if not parts:
            return {}
        stems = [re.escape(w[:max(4, len(w) - 3)] if len(w) > 4 else w) for w in parts]
        pattern = re.compile(r"(?<![a-z0-9])" + r"[a-z0-9]*[^a-z0-9]+".join(stems), re.IGNORECASE)
        counts = {}
        for i in range(0, self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM p").fetchone()[0] + 1, 100):
            yield
            for n, text, about, files in self.conn.execute("SELECT id, text, about, files FROM p WHERE id >= ? AND id < ?", (i, i + 100)):
                c = len(pattern.findall(text)) + 0.4 * len(pattern.findall(about)) + 0.6 * len(pattern.findall(files))
                if c:
                    counts[n] = c
        total = self.conn.execute("SELECT COUNT(*) FROM p").fetchone()[0]
        idf = math.log(1 + (total - len(counts) + 0.5) / (len(counts) + 0.5))
        return {i: idf * c * 2.2 / (c + 1.2) for i, c in counts.items()}

    def search(self, query: str, only: tuple[str, list]) -> Any:
        """Scored passages, best first. Anything in quotation marks has to be there. Of the other words at least half, not
        counting those that this history does not have at all, and never fewer than a third of all. A generator (see `Gently`)."""
        query = query[:MAX_QUERY]
        phrases = [" ".join(words(p)[:MAX_WORDS]) for p in re.findall(r'"([^"]+)"', query) if words(p)][:MAX_WORDS]
        rest = re.sub(r'"[^"]*"', " ", query)
        loose = terms(rest) if words(rest) else []
        loose = [w for w in loose if w not in ASKING][:MAX_WORDS] or loose[:MAX_WORDS]
        # A name with signs in it (rate_limit.py, p99=412ms) is looked for as it stands as well as word by word.
        named = [n for n in re.findall(r"\w+(?:[._/=:@-]+\w+)+", rest) if len(n) <= 100][:MAX_WORDS]
        must, have = [], {}
        for p in phrases:
            must.append((yield from self._having(p)))
            yield
        for w in loose:
            have[w] = yield from self._having(w)
            yield
        ids = set(must[0]).intersection(*must[1:]) if must else {i for found in have.values() for i in found}
        if not ids:
            return []
        extra = []
        for n in [*named, *([" ".join(words(rest))] if 1 < len(words(rest)) <= MAX_WORDS else [])]:
            extra.append((yield from self._having(n)))
            yield
        known = {w: found for w, found in have.items() if found}
        need = 0 if must else max(math.ceil(len(known) / 2), math.ceil(len(loose) / 3))
        scored = []
        for k, i in enumerate(ids):
            if k % 500 == 0:
                yield
            hits = [found[i] for found in known.values() if i in found]
            if len(hits) >= need:
                share = len(hits) / len(loose) if loose else 1.0
                scored.append(((sum(hits) + sum(found[i] for found in must)) * (0.5 + 0.5 * share) + sum(found.get(i, 0.0) for found in extra), i))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        total = self.conn.execute("SELECT COUNT(*) FROM p").fetchone()[0]
        rare = {w: math.log(1 + (total - len(found) + 0.5) / (len(found) + 0.5)) for w, found in known.items()}
        out: list[tuple[float, dict]] = []
        for score, i in scored:
            row = self.conn.execute(f"SELECT id, seq, block, start, kind, at, files, text, command FROM p WHERE id=? {only[0]}", (i, *only[1])).fetchone()
            if row:
                p = dict(zip(("id", "seq", "block", "start", "kind", "at", "files", "text", "command"), row))
                yield
                out.append(((score + together(f"{p['command']} {p['files']} {p['text']}", rare)) * WEIGHT[p["kind"]], p))
                if len(out) >= CANDIDATES:
                    break
        return sorted(out, key=lambda x: (-x[0], -x[1]["id"]))

    def shown(self, p: dict) -> str:
        """A passage with what is around it in the same text."""
        def near(id_: int) -> str:
            r = self.conn.execute("SELECT text FROM p WHERE id=? AND seq=? AND block=?", (id_, p["seq"], p["block"])).fetchone()
            return r[0] if r else ""
        before, after = near(p["id"] - 1), near(p["id"] + 1)
        more = after and (len(after) > AROUND or near(p["id"] + 2))
        return ("… " if p["start"] > len(before) or len(before) > AROUND else "") + before[-AROUND:] + p["text"] + after[:AROUND] + (" …" if more else "")


class History:
    def __init__(self, db: "DB"):
        self.db = db
        self.fts = fts5()
        self._open: OrderedDict[str, _Index] = OrderedDict()
        self._turn = asyncio.Lock()          # one agent's history at a time, so that no more is held than MAX_CHARS says

    # ------------------------------------------------------------------ keeping it
    def forget(self, agent_ids: list[str]) -> None:
        for a in agent_ids:
            self._open.pop(a, None)

    def forget_namespace(self, namespace: str) -> None:
        """Called when its keys are dropped, which another thread may do."""
        for a, index in list(self._open.items()):
            if index.namespace == namespace:
                self._open.pop(a, None)

    async def _ready(self, agent_id: str, gently: Gently) -> _Index:
        """The agent's index, up to date. Other work goes on while a long transcript is read."""
        index = self._open.get(agent_id)
        if index is None:
            namespace = self.db.val("SELECT t.namespace_id FROM agents a JOIN threads t ON t.id=a.thread_id WHERE a.id=?", agent_id)
            index = self._open[agent_id] = _Index(namespace, self.fts)
            index.seq, index.cut_off = self._start(agent_id)
        self._open.move_to_end(agent_id)
        try:
            while rows := self.db.all("SELECT seq, role, content, created_at FROM transcript WHERE agent_id=? AND seq > ? ORDER BY seq LIMIT ?",
                                      agent_id, index.seq, BATCH):
                for row in rows:
                    await gently.run(index.add(row))
                    self._let_go(agent_id)
        except BaseException:
            self._open.pop(agent_id, None)          # half a row may be in it
            raise
        return index

    def _let_go(self, but: str) -> None:
        held = sum(i.chars for i in self._open.values())
        for a in list(self._open):
            if held <= MAX_CHARS:
                break
            if a != but:
                held -= self._open.pop(a).chars

    def _start(self, agent_id: str) -> tuple[int, bool]:
        """The row after which to begin, so that no more than MAX_ONE is read; and whether that leaves some out. By the size as
        stored, which on an encrypted install is a third larger: it errs towards less."""
        held = 0
        for r in self.db.all("SELECT seq, LENGTH(content) AS n FROM main.transcript WHERE agent_id=? ORDER BY seq DESC", agent_id):
            held += r["n"]
            if held > MAX_ONE:
                return r["seq"], True
        return 0, False

    # ------------------------------------------------------------------ asking it
    async def search(self, agent_ids: list[str], query: str, limit: int, kinds: list[str] | None = None, since: str | None = None,
                     until: str | None = None, file: str | None = None) -> list[dict]:
        """Passages from these agents' histories, best first, no two from the same few lines and no two that say the same."""
        conditions, args = "", []
        if kinds:
            conditions, args = f"AND kind IN ({','.join('?' * len(kinds))})", list(kinds)
        for sql, value in (("AND at >= ?", since), ("AND at < ?", until)):
            if value:
                conditions, args = f"{conditions} {sql}", [*args, value]
        if file:
            conditions, args = f"{conditions} AND INSTR(LOWER(files), ?) > 0", [*args, file.lower().replace("\\", "/").removeprefix("/workspace/").removeprefix("./")]
        found: list[tuple[float, dict]] = []
        gently = Gently()
        for a in agent_ids:
            async with self._turn:
                index = await self._ready(a, gently)
                best = await gently.run(index.search(query, (conditions, args)))
                taken: set[tuple] = set()
                kept = 0
                for score, p in best:
                    here = (p["seq"], p["block"])
                    if any((*here, i) in taken for i in range(p["id"] - 1, p["id"] + 2)):
                        continue
                    taken.add((*here, p["id"]))
                    hit = {"agent_id": a, "place": f"{a}:{p['seq']}.{p['block']}" + (f"+{p['start']}" if p["start"] else ""), "at": p["at"],
                           "from": KINDS[p["kind"]], "text": index.shown(p), "same": " ".join(p["text"].split())}
                    if p["command"]:
                        hit["command"] = p["command"]
                    if index.cut_off:
                        hit["note"] = "The oldest part of this agent's history is too long ago to be searched."
                    found.append((score, hit))
                    kept += 1
                    if kept >= 3 * limit:            # some of them may say the same; the index itself is not held on to
                        break
                del index, best
        found.sort(key=lambda x: x[1]["at"], reverse=True)
        found.sort(key=lambda x: -x[0])
        out: list[dict] = []
        said: set[str] = set()
        for _, hit in found:
            same = hit.pop("same")
            if same not in said and len(out) < limit:
                said.add(same)
                out.append(hit)
        return out

    def read(self, agent_id: str, seq: int, block: int = 0, offset: int = 0) -> dict:
        """What stands at a place in an agent's transcript and after it, as far as it fits, and where to go on from there."""
        left, parts, onward = READ_CHARS, [], None
        for row in self.db.all("SELECT seq, role, content, created_at FROM transcript WHERE agent_id=? AND seq >= ? ORDER BY seq LIMIT 40", agent_id, seq):
            for n, kind, text, _ in pieces(row["role"], json.loads(row["content"])):
                if row["seq"] == seq and n < block:
                    continue
                start = offset if (row["seq"], n) == (seq, block) else 0
                if left <= 0:
                    onward = f"{agent_id}:{row['seq']}.{n}"
                    break
                part = text[start:start + left]
                parts.append({"at": row["created_at"], "from": KINDS[kind], "text": ("… " if start else "") + part})
                left -= len(part)
                if start + len(part) < len(text):
                    onward = f"{agent_id}:{row['seq']}.{n}+{start + len(part)}"
                    break
            if onward:
                break
        else:
            last = self.db.val("SELECT MAX(seq) FROM transcript WHERE agent_id=?", agent_id) or 0
            onward = f"{agent_id}:{seq + 40}" if last >= seq + 40 else None
        return {"passages": parts, "next": onward, "earlier": f"{agent_id}:{max(1, seq - 4)}" if seq > 1 else None}


def moment(text: str | None, end: bool = False) -> str | None:
    """A date, or a date and time, as the user of this machine means it, in the form transcripts are stamped with."""
    if not text:
        return None
    try:
        t = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"'{text}' is not a date such as 2026-12-20, or a time such as 2026-12-20T14:30") from None
    if end and len(text.strip()) <= 10:
        t += timedelta(days=1)
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
