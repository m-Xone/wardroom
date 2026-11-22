"""Measure prompt caching on the running system with real model calls. Not part of the pytest suite.

    python core/tests/measure_caching.py            # conversation + cross-thread checks (a handful of small calls)
    python core/tests/measure_caching.py --mission  # also run a small real mission and measure the crew

It talks to the running core over HTTP (default http://127.0.0.1:7700), creates threads titled "Cache measurement",
and prints the per-request cache accounting the API reported. Nothing is estimated: every number is from
`usage` on a real response.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

B = "http://127.0.0.1:7700/api"


def call(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(B + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if body is not None else {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{method} {path} -> {e.code} {e.read().decode()[:300]}")


def settle(tid: str, timeout: float = 900) -> dict:
    """Wait until nothing in the thread is running or queued and no mission is open."""
    end = time.time() + timeout
    quiet = 0
    while time.time() < end:
        t = call("GET", f"/threads/{tid}")
        quiet = quiet + 1 if t["state"] == "idle" else 0
        if quiet >= 3:
            return t
        time.sleep(1)
    raise SystemExit("timed out waiting for the thread to settle")


def say(tid: str, text: str) -> str:
    before = len(call("GET", f"/threads/{tid}/messages"))
    call("POST", f"/threads/{tid}/messages", {"content": text})
    settle(tid)
    new = call("GET", f"/threads/{tid}/messages")[before:]
    for m in new:
        if m["role"] == "notice" and m["meta"].get("kind") == "error":
            raise SystemExit(f"agent error: {m['content']}")
    reply = " ".join(m["content"] for m in new if m["role"] == "agent")
    print(f"    you: {text}\n    lead: {' '.join(reply.split())[:160]}")
    return reply


def table(rows: list[dict], title: str) -> None:
    print(f"\n{title}")
    print(f"  {'#':>3} {'agent':<16} {'model':<18} {'prompt':>8} {'uncached':>9} {'cache wr':>9} {'cache rd':>9} {'cached':>7} {'out':>6} {'cost $':>8}")
    for i, r in enumerate(rows, 1):
        print(f"  {i:>3} {(r['agent'] or '?')[:16]:<16} {r['model'][:18]:<18} {r['prompt_tokens']:>8} {r['input_tokens']:>9} "
              f"{r['cache_write_tokens']:>9} {r['cache_read_tokens']:>9} {r['cached_pct']:>6}% {r['output_tokens']:>6} {r['cost_usd']:>8.4f}")
    prompt = sum(r["prompt_tokens"] for r in rows)
    read = sum(r["cache_read_tokens"] for r in rows)
    wrote = sum(r["cache_write_tokens"] for r in rows)
    print(f"  total: {len(rows)} requests, {prompt} prompt tokens, {read} read from cache ({100 * read / max(prompt, 1):.1f}%), "
          f"{wrote} written, ${sum(r['cost_usd'] for r in rows):.4f}")


def main() -> int:
    s = call("GET", "/settings")
    if s["llm"]["mode"] != "live" or not s["llm"]["api_key"]["present"]:
        raise SystemExit(f"needs live mode with credentials; got {s['llm']}")
    print(f"credentials: {s['llm']['api_key']['source']} | lead model: {s['defaults']['lead_model']} | crew model: {s['defaults']['crew_model']}")
    failures: list[str] = []

    def expect(what: str, ok: bool, detail: str = "") -> None:
        print(f"  {'ok  ' if ok else 'FAIL'}  {what}" + (f"   [{detail}]" if detail else ""))
        if not ok:
            failures.append(what)

    print("\n== thread A: three turns in one conversation")
    a = call("POST", "/threads", {"title": "Cache measurement A"})["id"]
    say(a, "In one short sentence: what is a tide?")
    say(a, "And in one short sentence: why are there usually two high tides a day?")
    say(a, "Thanks. Reply with just the word: done")
    rows_a = call("GET", f"/threads/{a}/usage/requests")
    table(rows_a, "thread A requests")
    first, later = rows_a[0], rows_a[1:]
    static_prefix = first["cache_write_tokens"] + first["cache_read_tokens"]
    expect("first request caches the static prefix (tools + system prompt)", static_prefix > 2000,
           f"{first['cache_write_tokens']} written, {first['cache_read_tokens']} read")
    expect("every later request reads the prefix from cache", all(r["cache_read_tokens"] >= static_prefix * 0.9 for r in later),
           f"reads: {[r['cache_read_tokens'] for r in later]}")
    expect("cache reads grow as the conversation grows (the tail is cached too)",
           all(b["cache_read_tokens"] >= a_["cache_read_tokens"] for a_, b in zip(later, later[1:])) and later[-1]["cache_read_tokens"] > static_prefix,
           f"reads: {[r['cache_read_tokens'] for r in later]} vs static prefix {static_prefix}")
    expect("uncached input stays small on later turns", all(r["input_tokens"] < 2000 for r in later),
           f"uncached: {[r['input_tokens'] for r in later]}")

    print("\n== thread B: a different thread, a different agent, the same static prefix")
    b = call("POST", "/threads", {"title": "Cache measurement B"})["id"]
    say(b, "In one short sentence: what is a neap tide?")
    rows_b = call("GET", f"/threads/{b}/usage/requests")
    table(rows_b, "thread B requests")
    expect("a brand-new lead agent reads the shared prefix another thread wrote", rows_b[0]["cache_read_tokens"] >= static_prefix * 0.9,
           f"{rows_b[0]['cache_read_tokens']} read vs {static_prefix} static")

    if "--mission" in sys.argv:
        print("\n== thread C: a small real mission (director + specialists + a reviewer)")
        c = call("POST", "/threads", {"title": "Cache measurement C"})["id"]
        call("POST", f"/threads/{c}/messages", {"content": (
            "Please commission a crew for this (use a work order, do not do it yourself): write a Python function that "
            "returns the n-th Fibonacci number, with a small pytest file, run the tests in a sandbox, and have a "
            "reviewer check it. Keep the crew small: one engineer and one reviewer.")})
        time.sleep(5)
        settle(c, 1800)
        act = call("GET", f"/threads/{c}/activity")
        print("  missions:", [(m["status"], m["counts"]) for m in act["missions"]])
        print("  agents:", ", ".join(f"{x['name']}[{x['turns']} turns]" for x in act["agents"]))
        rows_c = call("GET", f"/threads/{c}/usage/requests")
        table(rows_c, "thread C requests")
        crew = [r for r in rows_c if r["role"] != "lead"]
        by_agent: dict[str, list[dict]] = {}
        for r in crew:
            by_agent.setdefault(r["agent"], []).append(r)
        firsts = {name: reqs[0] for name, reqs in by_agent.items()}
        print("  first request of each crew agent (does it read the crew prefix someone else wrote?):")
        for name, r in firsts.items():
            print(f"    {name:<16} read {r['cache_read_tokens']:>7}  wrote {r['cache_write_tokens']:>7}  uncached {r['input_tokens']:>6}")
        ordered = sorted(firsts.values(), key=lambda r: r["id"])
        expect("the mission ran to completion", bool(act["missions"]) and act["missions"][0]["status"] == "done", str(act["missions"][0]["status"] if act["missions"] else "no mission"))
        expect("crew agents after the first read the shared crew prefix on their very first request",
               len(ordered) >= 2 and all(r["cache_read_tokens"] > 2000 for r in ordered[1:]),
               f"first-request reads in start order: {[r['cache_read_tokens'] for r in ordered]}")
        multi = [reqs for reqs in by_agent.values() if len(reqs) > 1]
        expect("inside each agent's tool loop, later requests are mostly cache reads",
               bool(multi) and all(r["cached_pct"] > 70 for reqs in multi for r in reqs[1:]),
               f"lowest later-request cached share: {min((r['cached_pct'] for reqs in multi for r in reqs[1:]), default=0)}%")

    print()
    print("caching verified" if not failures else f"caching problems: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
