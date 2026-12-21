"""A long made-up transcript with known facts in it, questions about them, and the search that Wardroom had before (not a test
module). The questions were written together with the facts, before the search was run on them, and by the same author: they
show that one search is better than the other on this material, not how either does on anybody's real work."""
from __future__ import annotations

import json
import math
import random
import re

from wardroom.recall import terms


# ------------------------------------------------------------------ the search as it was
def old_block_text(block: dict) -> str:
    t = block.get("type")
    if t == "text":
        return block.get("text") or ""
    if t == "tool_use":
        return f"{block.get('name')}: {json.dumps(block.get('input'), ensure_ascii=False)}"
    if t == "tool_result":
        c = block.get("content")
        return c if isinstance(c, str) else "\n".join(str(b.get("text") or "") for b in c or [] if isinstance(b, dict))
    return str(block.get("content") or "") if t == "compaction" else ""


def old_search(db, agent_ids: list[str], query: str, limit: int) -> list[dict]:
    """`search_transcripts` of recall.py up to e13f4f7, unchanged but for what it returns."""
    q = terms(query)
    if not q or not agent_ids:
        return []
    marks = ",".join("?" * len(agent_ids))
    likes = [f"%{t[:max(4, len(t) - 3)] if len(t) >= 4 else t}%" for t in q]
    rows = db.all(f"SELECT agent_id, seq, role, content, created_at FROM transcript WHERE agent_id IN ({marks}) AND role IN ('user','assistant') "
                  f"AND ({' OR '.join(['content LIKE ?'] * len(likes))}) ORDER BY created_at DESC, seq DESC LIMIT 1500", *agent_ids, *likes)
    exact = re.compile(re.escape(query.strip()), re.IGNORECASE)
    loose = [re.compile(r"\b" + re.escape(t[:max(4, len(t) - 3)] if len(t) >= 4 else t), re.IGNORECASE) for t in q]
    need = math.ceil(len(q) / 2)
    out = []
    for n, row in enumerate(rows):
        content = json.loads(row["content"])
        for block in content if isinstance(content, list) else []:
            text = old_block_text(block) if isinstance(block, dict) else ""
            if not text or text.startswith("<session_context>"):
                continue
            hit = exact.search(text)
            score = 100.0
            if not hit:
                found = [m for m in (r.search(text) for r in loose) if m]
                if len(found) < need:
                    continue
                hit, score = found[0], float(len(found))
            start, end = max(0, hit.start() - 300), min(len(text), hit.end() + 300)
            out.append((-score, n, {"text": text[start:end]}))
    return [x for _, _, x in sorted(out, key=lambda e: e[:2])[:limit]]


# ------------------------------------------------------------------ the transcript
# (what the fact looks like in the transcript, [(question, what has to be in a passage for it to be the answer)])
WROTE, RAN, READ = "wrote", "ran", "read"
FACTS = [
    ((WROTE, "We settled on Postgres rather than MySQL for the ledger, because we need partial indexes and MySQL has none."),
     [("why did we choose postgres over mysql", "partial indexes")]),
    ((RAN, "Measuring how fast login is under load.", "sandbox_exec", {"command": "bench --target /login --users 200 --seed 77"}, "requests 12000\nerrors 0\np50=38ms p95=210ms p99=412ms"),
     [("p99 login latency under load", "p99=412ms"), ("which seed did the login benchmark use", "--seed 77")]),
    ((WROTE, "I promised Dana that the export would be ready before the audit on Thursday the 14th."),
     [("what did I promise Dana", "Thursday the 14th"), ("deadline for the export", "Thursday the 14th")]),
    ((RAN, "The nightly job died again, looking at why.", "sandbox_exec", {"command": "journalctl -u nightly-sync --since yesterday"}, "nightly-sync: fatal: certificate has expired: CN=mirror.internal\nnightly-sync: exited with status 78"),
     [("why did the nightly sync job fail", "certificate has expired"), ("exit status of nightly-sync", "status 78")]),
    ((WROTE, "Trap: the staging cluster silently drops messages larger than 256 KB, so attachments have to go through the object store."),
     [("size limit for messages on staging", "256 KB"), ("where do attachments have to go and why", "object store")]),
    ((READ, "Checking the retry settings.", "fs_read", {"path": "services/courier/retry_policy.toml"}, "[retry]\nmax_attempts = 7\nbackoff_base_ms = 350\njitter = \"full\"\n"),
     [("how many attempts does the courier retry policy allow", "max_attempts = 7"), ("backoff base in retry_policy.toml", "backoff_base_ms = 350")]),
    ((WROTE, "The user wants invoices rounded per line, not on the total. They were quite firm about it."),
     [("how should invoices be rounded", "per line"), ("rounding preference of the user", "per line")]),
    ((RAN, "Bisecting the memory leak.", "sandbox_exec", {"command": "git bisect run ./leakcheck.sh"}, "4f9ac21d is the first bad commit\n    Cache parsed templates forever"),
     [("which commit introduced the memory leak", "4f9ac21d"), ("git bisect result", "4f9ac21d")]),
    ((WROTE, "Rejected: moving session state into cookies. The security review said tokens would end up in proxy logs."),
     [("did we consider keeping sessions in cookies", "proxy logs")]),
    ((READ, "Looking up what the vendor says about quotas.", "web_fetch_page", {"url": "https://docs.example.com/quotas"}, "Each project may create at most 45 webhooks. Deliveries are retried for 72 hours."),
     [("webhook quota per project", "45 webhooks"), ("how long are webhook deliveries retried", "72 hours")]),
    ((WROTE, "Renamed calculateTaxForRegion to regionalTax everywhere; the old name is only kept as an alias in legacy/shim.ts."),
     [("where is the alias for the old tax function", "legacy/shim.ts"), ("calculate tax for region rename", "regionalTax")]),
    ((RAN, "How big did the bundle get?", "sandbox_exec", {"command": "du -sh dist/app.bundle.js"}, "1.8M\tdist/app.bundle.js"),
     [("size of the javascript bundle", "1.8M")]),
    ((WROTE, "Feature flag `checkout_v2` stays off for customers in Japan until the consumption tax wording is approved by legal."),
     [("why is checkout_v2 disabled in japan", "approved by legal"), ("what are we waiting on legal for", "consumption tax wording")]),
    ((RAN, "Seeing how much disk the thumbnails take.", "sandbox_exec", {"command": "aws s3 ls --summarize s3://media-thumbs"}, "Total Objects: 918442\n   Total Size: 77310948312"),
     [("number of thumbnail objects in the bucket", "918442")]),
    ((WROTE, "The flaky test was a race: the worker acknowledged before the row was committed. Fixed by moving the ack after commit."),
     [("cause of the flaky test", "before the row was committed"), ("how was the race condition fixed", "after commit")]),
    ((RAN, "Trying the migration on a copy.", "sandbox_exec", {"command": "alembic upgrade head --sql | wc -l && time alembic upgrade head"}, "real\t11m42.118s\nuser\t0m3.1s"),
     [("how long did the database migration take on the copy", "11m42")]),
    ((WROTE, "Priya owns the pricing table; ask her before changing any tier, she got burned by a silent change last spring."),
     [("who to ask before changing prices", "Priya"), ("who owns the pricing table", "Priya")]),
    ((READ, "Opening the on-call notes.", "fs_read", {"path": "docs/runbooks/payments-oncall.md"}, "# Payments on call\nIf the PSP returns code R-19, switch the route with `payctl route --to backup`.\nPage the platform team after 15 minutes."),
     [("what to do when the PSP returns R-19", "payctl route --to backup"), ("payments runbook when to page platform", "15 minutes")]),
    ((WROTE, "Turns out the colour contrast on the disabled buttons is 2.9:1, below the 4.5:1 that accessibility needs."),
     [("contrast ratio of disabled buttons", "2.9:1")]),
    ((RAN, "Counting what the importer skipped.", "sandbox_exec", {"command": "grep -c SKIP import-2026-11.log"}, "1317"),
     [("how many rows were skipped by the importer", "1317")]),
]
# Written after the last change to the search, and never used to change it: the honest half of the comparison.
HELD_OUT = [
    ((WROTE, "Going with server-sent events for live updates; websockets would need sticky sessions on the balancer, which ops refuses."),
     [("why not websockets for live updates", "sticky sessions"), ("what does ops refuse on the load balancer", "sticky sessions")]),
    ((RAN, "Checking which Node the build image carries.", "sandbox_exec", {"command": "docker run build-image node --version"}, "v22.11.0"),
     [("node version in the build image", "v22.11.0")]),
    ((READ, "Reading the contract the supplier sent.", "fs_read", {"path": "contracts/supplier-2026.txt"}, "Termination requires ninety days of written notice.\nPenalty for late delivery: 3% per week."),
     [("notice period for terminating the supplier contract", "ninety days"), ("penalty for delivering late", "3% per week")]),
    ((WROTE, "Marcus asked for the weekly report on Mondays before 9, as a PDF and not as a link."),
     [("when does Marcus want the weekly report", "Mondays before 9"), ("format of the report for Marcus", "as a PDF")]),
    ((RAN, "Seeing why the container keeps restarting.", "sandbox_exec", {"command": "kubectl describe pod mailer-0"}, "Last State: Terminated\n  Reason: OOMKilled\n  Exit Code: 137\n  Limits: memory: 256Mi"),
     [("why does the mailer container restart", "OOMKilled"), ("memory limit of mailer-0", "256Mi")]),
    ((WROTE, "Dropped the idea of a nightly full reindex: it locks the catalogue for forty minutes. Incremental indexing every five minutes instead."),
     [("how often do we index the catalogue", "every five minutes"), ("problem with full reindexing", "forty minutes")]),
    ((RAN, "Verifying the backup.", "sandbox_exec", {"command": "pg_restore --list backup.dump | wc -l"}, "842"),
     [("how many entries are in the backup dump", "842")]),
    ((WROTE, "The API key for the maps provider is in the vault under maps/prod, not in the environment file."),
     [("where is the maps api key stored", "maps/prod")]),
]
SUBJECTS = ["importer", "login page", "ledger", "nightly job", "export", "pricing page", "webhook receiver", "checkout", "thumbnail service", "search box",
            "invoice view", "session store", "staging cluster", "migration", "template cache", "courier", "audit log", "release notes"]
VERBS = ["Reading", "Checking", "Tidying", "Testing", "Rewriting", "Looking at", "Reviewing", "Documenting"]
TAILS = ["Nothing surprising so far.", "The tests still pass.", "I will come back to this.", "The user should see no difference.", "Moving on to the next file.",
         "The benchmark runs again tonight.", "This was discussed before; no change.", "Will ask the director if it gets larger than expected.",
         "Latency is not a concern here.", "The retry policy stays as it is."]
PATHS = ["services/{}/main.py", "web/src/{}/index.ts", "docs/{}.md", "tests/test_{}.py", "infra/{}.yaml"]


def _noise(r: random.Random) -> tuple:
    subject = r.choice(SUBJECTS)
    slug = subject.replace(" ", "_")
    text = f"{r.choice(VERBS)} the {subject}. {r.choice(TAILS)} {r.choice(TAILS)}"
    kind = r.random()
    if kind < 0.35:
        return (WROTE, text)
    if kind < 0.7:
        lines = [f"{r.choice(['PASS', 'PASS', 'PASS', 'INFO', 'WARN'])} {slug}::{r.choice(['load', 'save', 'render', 'commit', 'login', 'export', 'retry', 'round'])}_{r.randrange(400)} "
                 f"{r.randrange(1, 900)}ms" for _ in range(r.randrange(15, 70))]
        return (RAN, text, "sandbox_exec", {"command": f"pytest -q tests/test_{slug}.py --seed {r.randrange(1000)}"}, "\n".join(lines))
    path = r.choice(PATHS).format(slug)
    lines = [r.choice([f"def {slug}_{r.randrange(90)}(session, user, limit={r.randrange(99)}):", f"    # the {subject} keeps a cache of templates per user",
                       f"    return commit(row, attempts={r.randrange(9)})", f"max_{slug} = {r.randrange(5000)}", f"See the {r.choice(SUBJECTS)} for how the export is rounded.", ""])
             for _ in range(r.randrange(20, 110))]
    return (READ, text, "fs_read", {"path": path}, "\n".join(lines))


def transcript(characters: int, seed: int = 5, facts: list = FACTS) -> list[tuple[str, list[dict]]]:
    """(role, content) of every row, about this many characters of them, the facts spread over all of it."""
    r = random.Random(seed)
    entries, size = [], 0
    while size < characters:
        entries.append(_noise(r))
        size += len(json.dumps(entries[-1]))
    for n, (fact, _) in enumerate(facts):
        entries.insert(int((n + 0.5) / len(facts) * len(entries)), fact)
    rows: list[tuple[str, list[dict]]] = [("user", [{"type": "text", "text": "<session_context>\nstart\n</session_context>"}])]
    for n, e in enumerate(entries):
        if e[0] == WROTE:
            rows += [("assistant", [{"type": "text", "text": e[1]}]), ("user", [{"type": "text", "text": "<item kind=\"message\">Go on.</item>"}])]
        else:
            rows += [("assistant", [{"type": "text", "text": e[1]}, {"type": "tool_use", "id": f"t{n}", "name": e[2], "input": e[3]}]),
                     ("user", [{"type": "tool_result", "tool_use_id": f"t{n}", "content": e[4]}])]
    return rows


def questions(facts: list = FACTS) -> list[tuple[str, str]]:
    return [q for _, asked in facts for q in asked]


def ranks(found: list[list[dict]], asked: list[tuple[str, str]], limit: int = 8) -> dict:
    """How often the answer is in the first passage, in the first three, and in the first `limit`; and the mean of 1/rank."""
    places = [next((i for i, hit in enumerate(hits[:limit], 1) if answer in hit["text"]), 0) for hits, (_, answer) in zip(found, asked, strict=True)]
    n = len(places)
    return {"questions": n, "first": sum(p == 1 for p in places), "in_3": sum(0 < p <= 3 for p in places), "in_8": sum(p > 0 for p in places),
            "mrr": round(sum(1 / p for p in places if p) / n, 3), "missed": [q for (q, _), p in zip(asked, places) if not p]}
