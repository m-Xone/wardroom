"""How far one Wardroom core process goes with many agents at work at once. Results and what they mean: docs/SCALE.md.

    python ops/loadtest.py                                   # small and short: 10, 25, 50 agents, under ten minutes
    python ops/loadtest.py --steps 10,25,50,100,200,400 --step-seconds 120 --delay 2-20 --configs local,local-enc,shared-enc:8

Each configuration gets a throwaway core of its own, in a child process, on an empty data folder under the system temp
directory (or --work): the scripted model, no Docker, no Stoa, a port of its own. Nothing here touches a real install.

  local          one user, nothing encrypted          local-enc      one user, WARDROOM_ENCRYPTION=file
  shared-enc:N   N people signed in through a stand-in OIDC provider (core/tests/helpers_oidc.py), as the tests do, encrypted

The child's model is the scripted one with a delay that stands in for the API: every call takes a time drawn from --delay,
streams its answer as deltas over that time, and the request is serialised as the SDK would. A turn is --calls model calls:
write a file of --result-kb, read it back with a memory search beside it, then a recall search every fifth turn (--recall-every) and a
memory save every third, then an answer. When a lead's turn ends it is given the next message, so every agent in a step
stays at work. Every agent starts with --history-kb of transcript, and one big thread has --big-mb of it, 2000 messages
and 500 bus posts, for the heavy pages.

At each step the parent measures, from outside, what the web app would see (thread list, activity, attention, a message
posted, one live stream per person) and the process's CPU and memory; the child measures from inside the event loop's lag,
how long a message waits before an agent picks it up, the time between one model call of a turn and the next, model calls
made, time spent in SQLite and where the loop's time goes (a sampling profiler on the loop's thread). At the top step it
measures a recall search over the long history and the big thread's pages, then kills the process and times how long a
restart takes to have everybody at work again.

With --sdk the calls are real ones: the provider that talks to the Claude API, with the SDK, its HTTP client and TLS, to a stand-in
for the API in a process of its own on this machine, which says what the scripted model would have said. It has a certificate made
for the run (needs the `openssl` command), and a key that is not one. A call that would go anywhere else ends the run.

Only the standard library and what ops/requirements.txt has (aiohttp for the parent's requests).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, deque
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PUBLIC = "https://wardroom.example"
HOST = "wardroom.example"
BUSY_MESSAGE = "And one more thing, please."          # what the parent posts to a busy thread
WORDS = ("account agent alpha answer api archive audit balance batch billing branch budget build cache change check client "
         "cluster commit config contract customer data deploy design draft error estimate event export feature file filter "
         "forecast gateway index invoice issue journal ledger limit log market merge metric migration model module network "
         "order owner page payment pipeline plan policy price queue quota record refund release report request revenue review "
         "risk route schema search server service session shard signal source spec stage status storage stream summary "
         "supplier table task team tenant test ticket token trace update upload user vendor version warehouse worker").split()


# ====================================================================== the child: one core, instrumented from inside
def text_pool(rand: random.Random, n: int, size: int) -> list[str]:
    """Prose-like text with line breaks, made once: generating it per call would be counted as the core's time."""
    out = []
    for _ in range(n):
        lines, total = [], 0
        while total < size:
            line = " ".join(rand.choice(WORDS) for _ in range(rand.randint(6, 14))).capitalize() + "."
            lines.append(line)
            total += len(line) + 1
        out.append("\n".join(lines)[:size])
    return out


def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


class Sampler(threading.Thread):
    """A sampling profiler of the event loop's thread: every few milliseconds, where it is. 'idle' is the loop waiting in
    select(); anything else is the loop busy, attributed to the innermost frame in core/wardroom (and the two above it).
    Biased against C calls that hold the GIL for long (json, crypto): a sample waits until they let go."""

    def __init__(self, ident: int, every: float = 0.002):
        super().__init__(daemon=True)
        self.target, self.every = ident, every
        self.counts: Counter = Counter()
        self.chains: Counter = Counter()
        self.stop = False
        self.root = str(REPO / "core" / "wardroom")
        self.me = str(Path(__file__).resolve())

    def run(self) -> None:
        while not self.stop:
            time.sleep(self.every)
            frame = sys._current_frames().get(self.target)
            if frame is None:
                continue
            inner = frame.f_code
            if inner.co_name in ("select", "control", "poll") and ("selectors" in inner.co_filename or "asyncio" in inner.co_filename):
                self.counts["idle"] += 1
                continue
            ours, f = [], frame
            while f is not None and len(ours) < 3:
                name = f.f_code.co_filename
                if name.startswith(self.root):
                    ours.append(f"{Path(name).stem}.{f.f_code.co_name}")
                elif name == self.me and not ours and f.f_code.co_name not in ("<module>", "main", "child_main"):
                    ours.append(f"loadtest.{f.f_code.co_name}")          # the stand-in for the model and its SDK
                f = f.f_back
            if not ours:              # the loop itself, the web server, a library: by the innermost frame
                ours = [f"{Path(inner.co_filename).stem}.{inner.co_name}"]
            self.counts[ours[0]] += 1
            self.chains[" < ".join(ours)] += 1

    def take(self) -> dict:
        counts, chains = self.counts, self.chains
        self.counts, self.chains = Counter(), Counter()
        total = sum(counts.values()) or 1
        busy = total - counts.get("idle", 0)
        return {"samples": total, "busy_share": round(busy / total, 3),
                "top": [(k, round(v / total, 4)) for k, v in counts.most_common(25) if k != "idle"],
                "chains": [(k, round(v / total, 4)) for k, v in chains.most_common(25) if k != "idle"]}


class Child:
    def __init__(self, spec: dict):
        self.spec = spec
        self.home = Path(spec["home"])
        self.rand = random.Random(spec.get("seed", 7))
        self.active: list[str] = []            # threads whose lead is kept at work
        self.lag: deque = deque(maxlen=20_000)  # (time.time(), lag in ms)
        self.waits: list[tuple[str, float]] = []
        self.gaps: list[float] = []
        self.db_seconds = 0.0
        self.db_calls = 0
        self.db_busy = 0
        self.writes = 0
        self.db_sites: Counter = Counter()      # seconds in SQLite by the function that asked, exactly (not sampled)
        self.calls_started = self.calls_done = 0
        self.turns_started = 0
        self.back: set[str] = set()            # active leads whose turn began since this process started
        self.boot = time.time()

    # ------------------------------------------------------------------ talking to the parent
    def say(self, **what) -> None:
        sys.__stdout__.write("@" + json.dumps(what, default=str) + "\n")
        sys.__stdout__.flush()

    async def commands(self) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        while line := await reader.readline():
            cmd = json.loads(line)
            try:
                await self.do(cmd)
            except Exception as e:          # the run goes on; the parent sees what went wrong
                self.core.log.exception("command %s failed", cmd)
                self.say(reply=cmd.get("cmd"), error=f"{e.__class__.__name__}: {e}")

    async def do(self, cmd: dict) -> None:
        what = cmd["cmd"]
        if what == "agents":
            await self.set_active(int(cmd["n"]))
            self.say(reply="agents", n=len(self.active))
        elif what == "profile":
            sites, self.db_sites = self.db_sites, Counter()
            self.say(reply="profile", profile={**self.sampler.take(), "db_sites": [(k, round(v, 3)) for k, v in sites.most_common(20)]})
        elif what == "lag_between":
            a, b = cmd["a"], cmd["b"]
            got = [v for t, v in self.lag if a <= t <= b]
            self.say(reply="lag_between", worst=max(got, default=None), p99=pct(got, 99), n=len(got))
        elif what == "recall":
            self.say(reply="recall", **await self.recall())
        elif what == "cprofile":
            self.say(reply="cprofile", **await self.cprofile(float(cmd.get("seconds", 10))))
        elif what == "stop":
            self.active = []
            self.server.should_exit = True

    # ------------------------------------------------------------------ instruments
    async def lag_probe(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            t = loop.time()
            await asyncio.sleep(0.02)
            self.lag.append((time.time(), round((loop.time() - t - 0.02) * 1000, 2)))

    async def report(self) -> None:
        """Every second: counters since the start, and the raw samples since the last report."""
        import resource
        sent = 0
        while True:
            await asyncio.sleep(1)
            r = resource.getrusage(resource.RUSAGE_SELF)
            now = time.time()
            lags = [v for t, v in list(self.lag)[-200:] if t > now - 1.0]
            waits, self.waits = self.waits, []
            gaps, self.gaps = self.gaps, []
            rt = self.core.runtime
            self.say(m={"t": now, "cpu": r.ru_utime + r.ru_stime, "maxrss": r.ru_maxrss, "lags": lags, "waits": waits, "gaps": gaps,
                        "db_s": round(self.db_seconds, 4), "db_n": self.db_calls, "db_busy": self.db_busy,
                        "calls_started": self.calls_started, "calls_done": self.calls_done, "turns": self.turns_started,
                        "running": len(rt.turns), "active": len(self.active), "back": len(self.back & set(self.active)),
                        "subs": len(self.core.events.subs), "writes": self.writes})
            sent += 1

    def time_db(self) -> None:
        """Time spent in the database, from the engine's handle and from the readers' (viewer.py), fetching included. Busy and
        locked errors are counted: with one writing connection in the process there should be none."""
        from wardroom import db as dbm, postgres, viewer
        me = self

        def timed(fn):
            def wrapper(*a, **k):
                t = time.perf_counter()
                try:
                    return fn(*a, **k)
                except Exception as e:
                    if "locked" in str(e) or "busy" in str(e):
                        me.db_busy += 1
                    raise
                finally:
                    took = time.perf_counter() - t
                    me.db_seconds += took
                    me.db_calls += 1
                    f = sys._getframe(1)            # who asked: the first caller outside the database classes
                    while f is not None and f.f_code.co_filename in plumbing:
                        f = f.f_back
                    if f is not None:
                        me.db_sites[f"{Path(f.f_code.co_filename).stem}.{f.f_code.co_name}"] += took
            return wrapper
        plumbing = {dbm.__file__, viewer.__file__, postgres.__file__}
        for cls, names in ((dbm.DB, ("_execute", "insert", "update")), (viewer.ReadDB, ("_ask",)), (postgres.ReadDB, ("_ask",))):
            for name in names:
                setattr(cls, name, timed(getattr(cls, name)))

    def count_writes(self) -> None:
        """Writes to sockets, all of them: the live streams' and the answers to requests."""
        from asyncio import selector_events
        write, me = selector_events._SelectorSocketTransport.write, self

        def counted(transport, data):
            me.writes += 1
            return write(transport, data)
        selector_events._SelectorSocketTransport.write = counted

    def watch(self) -> None:
        """How long a person's message waits before its agent takes it (at the start of a turn, or folded into one), and the
        next message for every lead in the step as soon as its turn ends."""
        from wardroom.db import parse_ts
        store, me = self.core.store, self
        claim = store.claim_inbox

        def claim_inbox(agent_id: str):
            status = me.core.db.val("SELECT status FROM agents WHERE id=?", agent_id)
            rows = claim(agent_id)
            at = time.time()
            for r in rows:
                if r["kind"] == "user_message":
                    # Sent to an agent at rest (by `nudge`), the wait is the scheduler's; sent while it was busy (by the
                    # parent), it is mostly the model call that was going on, and is shown apart.
                    kind = "busy" if r["body"] == BUSY_MESSAGE else "start" if status != "running" else "folded"
                    me.waits.append((kind, round((at - parse_ts(r["created_at"]).timestamp()) * 1000, 1)))
            return rows
        store.claim_inbox = claim_inbox
        emit = self.core.events.emit

        def watching(type, data, thread_id=None, agent_id=None, to=None, **more):
            emit(type, data, thread_id, agent_id, to, **more)
            if type == "agent.turn_started" and thread_id in me.leads:
                me.turns_started += 1
                me.back.add(thread_id)
            elif type == "agent.turn_finished" and thread_id in me.leads and thread_id in me.active and data.get("stop") != "error":
                asyncio.get_running_loop().call_later(0.5, me.nudge, thread_id)
        self.core.events.emit = watching
        store.events.emit = watching

    def nudge(self, thread_id: str) -> None:
        if thread_id in self.active and self.core.db.val("SELECT status FROM agents WHERE id=?", self.leads[thread_id]) != "running":
            self.core.post_user_message(thread_id, self.rand.choice(self.asks), self.owners[thread_id])

    async def set_active(self, n: int) -> None:
        before = set(self.active)
        self.active = self.threads[:n]
        for t in self.active:
            if t not in before:
                self.nudge(t)
                await asyncio.sleep(0)

    async def recall(self) -> dict:
        """A recall search over the big thread's long history: the first builds the index, the second uses it."""
        out = {}
        for label in ("cold", "warm"):
            a = time.time()
            t = time.perf_counter()
            hits = await self.core.history.search([self.big_lead], "invoice ledger refund migration", 8)
            took = time.perf_counter() - t
            got = [v for ts, v in self.lag if ts >= a]
            out[label] = {"seconds": round(took, 3), "hits": len(hits), "worst_lag_ms": max(got, default=None)}
        out["history_chars"] = self.core.db.val("SELECT SUM(LENGTH(content)) FROM main.transcript WHERE agent_id=?", self.big_lead)
        return out

    async def cprofile(self, seconds: float) -> dict:
        import cProfile
        import io
        import pstats
        prof = cProfile.Profile()
        prof.enable()
        await asyncio.sleep(seconds)
        prof.disable()
        out = {}
        for key in ("tottime", "cumulative"):
            buf = io.StringIO()
            pstats.Stats(prof, stream=buf).strip_dirs().sort_stats(key).print_stats(30)
            out[key] = buf.getvalue()
        buf = io.StringIO()                 # and who called the ten that cost the most
        stats = pstats.Stats(prof, stream=buf).sort_stats("tottime")
        for func in stats.fcn_list[:10]:
            stats.print_callers(re.escape(pstats.func_std_string(func)))
        out["callers"] = buf.getvalue()
        return out

    # ------------------------------------------------------------------ making the install
    async def main(self) -> None:
        from dataclasses import replace

        import uvicorn

        from wardroom import api as api_module, config, sealing
        resume = (self.home / "loadtest.json").is_file()
        fake = runner = oidc = None
        if self.spec["users"] > 1:
            sys.path.insert(0, str(REPO / "core" / "tests"))
            from aiohttp import web
            from helpers_oidc import CALLBACK, CLIENT, SECRET, FakeProvider
            from wardroom.oidc import OidcConfig
            fake = FakeProvider(time.time)
            runner = web.ServerRunner(web.Server(fake.serve), shutdown_timeout=0.1)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            fake.issuer = f"http://127.0.0.1:{runner.addresses[0][1]}"
            secret = self.home.parent / "client_secret"
            secret.write_text(SECRET + "\n", encoding="utf-8")
            oidc = OidcConfig(issuer=fake.issuer, client_id=CLIENT, redirect_uri=CALLBACK, client_secret_file=secret, admin_group="wardroom-admins")
        cfg = replace(config.load(), home=self.home, llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off",
                      port=self.spec["port"], encryption=sealing.Encryption("file") if self.spec["encrypt"] else None,
                      public_url=PUBLIC if oidc else "", oidc=oidc)
        self.time_db()
        self.count_writes()
        self.api = api_module.create_app(cfg)
        self.core = self.api.state.core
        self.core.provider = make_sdk_model()(cfg, self.core.endpoint, self.spec, self) if self.spec.get("api") else LoadModel(self.spec, self)
        if fake:
            self.core.db.run("UPDATE users SET issuer=? WHERE issuer LIKE 'http://127.0.0.1:%'", fake.issuer)      # its port is new each time
        self.asks = text_pool(self.rand, 40, 300)
        if resume:
            saved = json.loads((self.home / "loadtest.json").read_text())
        else:
            saved = await self.make(fake)
            (self.home / "loadtest.json").write_text(json.dumps(saved))
        self.threads, self.owners, self.leads = saved["threads"], saved["owners"], saved["leads"]
        self.big, self.big_lead = saved["big"], saved["leads"][saved["big"]]
        self.watch()
        self.server = uvicorn.Server(uvicorn.Config(self.api, host="127.0.0.1", port=self.spec["port"], log_level="warning", access_log=False,
                                                    timeout_graceful_shutdown=3, lifespan="on"))
        self.sampler = Sampler(threading.get_ident())
        self.sampler.start()
        tasks = [asyncio.create_task(c) for c in (self.lag_probe(), self.report(), self.commands())]
        serving = asyncio.create_task(self.server.serve())
        while not self.server.started:
            await asyncio.sleep(0.01)
        self.say(ready=True, resumed=resume, boot_seconds=round(time.time() - self.boot, 3), **saved["access"])
        await serving
        for t in tasks:
            t.cancel()
        if runner:
            await runner.cleanup()
        self.say(stopped=True)

    async def make(self, fake) -> dict:
        """People, limits raised so that every agent fits, threads, and history, made through the API where people would."""
        users = self.spec["users"]
        ask = Asgi(self.api)
        if fake:
            people = []
            for n in range(users):
                fake.person = {"sub": f"p{n}", "name": f"Person {n:02d}", "email": f"p{n}@example.com", "email_verified": True,
                               "groups": ["wardroom-admins"] if n == 0 else []}
                jar: dict = {}
                status, head, _ = await ask("GET", "/auth/sign-in?to=/", jar=jar)
                status, head, text = await ask("GET", "/auth/callback?" + fake.authorize(head["location"]), jar=jar)
                assert status == 303, text
                uid = (await ask("GET", "/api/settings", jar=jar))[2]["user"]["id"]
                people.append({"id": uid, "jar": jar})
            space = (await ask("POST", "/api/namespaces", {"name": "Everybody"}, jar=people[0]["jar"]))[2]["id"]
            for p in people[1:]:
                await ask("PUT", f"/api/namespaces/{space}/members/{p['id']}", {"role": "member"}, jar=people[0]["jar"])
            access = {"cookies": [p["jar"] for p in people]}
        else:
            token = self.api.state.access.token
            people = [{"id": "local", "bearer": token}]
            space = None
            access = {"token": token, "ticket": self.api.state.access.ticket}
        db = self.core.db
        db.set_setting("limits", {"max_concurrent_agents": 2000, "max_concurrent_missions": 50, "max_agents_per_user": 0, "daily_budget_per_user_usd": 0})
        for p in people:
            db.set_user_setting(p["id"], "limits", {"daily_budget_usd": 0, "mission_budget_usd": 0})
        threads, owners, leads, who = [], {}, {}, {}           # who: which of the people, for the parent's requests
        n = self.spec["threads"] + 1
        for i in range(n):
            p = people[i % len(people)]
            body = {"title": f"Load {i:03d}" if i else "The big thread"}
            if space and i % 4 == 3:
                body["namespace_id"] = space
            made = (await ask("POST", "/api/threads", body, jar=p.get("jar"), bearer=p.get("bearer")))[2]
            threads.append(made["id"])
            owners[made["id"]] = p["id"]
            who[made["id"]] = i % len(people)
            leads[made["id"]] = db.val("SELECT lead_agent_id FROM threads WHERE id=?", made["id"])
        big, threads = threads[0], threads[1:]
        pool = text_pool(self.rand, 30, self.spec["result_kb"] * 1024)
        t = time.perf_counter()
        for tid in threads:
            self.seed(leads[tid], self.spec["history_kb"] * 1024, pool)
            await asyncio.sleep(0)
        self.seed(leads[big], self.spec["big_mb"] * 1024 * 1024, pool)
        store = self.core.store
        for i in range(2000):
            store.add_message(big, "user" if i % 2 == 0 else "agent", self.rand.choice(pool)[:600], None if i % 2 == 0 else leads[big])
        for i in range(500):
            store.add_bus(big, None, leads[big], "Lead", "all", "everyone", self.rand.choice(pool)[:400])
        self.say(seeded=round(time.perf_counter() - t, 1))
        return {"threads": threads, "owners": owners, "leads": leads, "who": who, "big": big, "access": access}

    def seed(self, agent_id: str, size: int, pool: list[str]) -> None:
        """Earlier turns of an agent: a request, a file read, its result, an answer, until there is `size` of it."""
        store, n, done = self.core.store, 0, 0
        while done < size:
            n += 1
            body = self.rand.choice(pool)
            tool_id = f"toolu_seed_{n:05d}"
            store.append_transcript(agent_id, "user", [{"type": "text", "text": f"<item kind=\"user_message\" from=\"user\">\n{body[:300]}\n</item>"}])
            store.append_transcript(agent_id, "assistant", [{"type": "text", "text": "Reading the file."},
                                                            {"type": "tool_use", "id": tool_id, "name": "fs_read", "input": {"path": f"notes/seed{n}.md"}}])
            store.append_transcript(agent_id, "user", [{"type": "tool_result", "tool_use_id": tool_id, "content": body}])
            store.append_transcript(agent_id, "assistant", [{"type": "text", "text": body[:1500]}])
            done += len(body) + 2200


class Asgi:
    """Requests to the app in the same process, as a browser would make them (as core/tests/test_shared.py does)."""

    def __init__(self, api):
        self.api = api

    async def __call__(self, method: str, target: str, body: dict | None = None, jar: dict | None = None, bearer: str | None = None):
        from http.cookies import SimpleCookie
        path, _, query = target.partition("?")
        headers = {"host": HOST, "content-type": "application/json"}
        if jar is not None:
            headers["cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
            if method not in ("GET", "HEAD"):
                headers["origin"] = PUBLIC
        if bearer:
            headers["authorization"] = f"Bearer {bearer}"
            headers["host"] = "127.0.0.1"
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path, "raw_path": path.encode(),
                 "query_string": query.encode(), "root_path": "", "scheme": "http", "server": ("127.0.0.1", 7700), "client": ("127.0.0.1", 1),
                 "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
        inbound, sent = [{"type": "http.request", "body": json.dumps(body or {}).encode(), "more_body": False}], []

        async def receive():
            if inbound:
                return inbound.pop(0)
            await asyncio.sleep(3600)

        async def send(message):
            sent.append(message)
        await self.api(scope, receive, send)
        head = next(m for m in sent if m["type"] == "http.response.start")
        heads = {}
        for name, value in head["headers"]:
            heads[name.decode()] = value.decode()
            if name == b"set-cookie" and jar is not None:
                for c in SimpleCookie(value.decode()).values():
                    if c["max-age"] == "0":
                        jar.pop(c.key, None)
                    else:
                        jar[c.key] = c.value
        text = b"".join(m.get("body", b"") for m in sent).decode()
        try:
            parsed = json.loads(text) if text else None
        except ValueError:
            parsed = None
        return head["status"], heads, parsed


class Script:
    """What the model says at each step of a turn."""

    def __init__(self, spec: dict):
        self.calls, self.recall_every = spec["calls"], spec.get("recall_every", 5)
        self.rand = random.Random(spec.get("seed", 7) + 1)
        self.files = text_pool(self.rand, 30, spec["result_kb"] * 1024)
        self.answers = text_pool(self.rand, 30, spec["answer_chars"])

    def plan(self, aid: str, step: int, turn: int) -> tuple[list, str]:
        last = self.calls - 1
        path = f"notes/turn{turn}.md"
        if step >= last:
            return [], self.rand.choice(self.answers)
        if step == 0:
            return [("fs_write", {"path": path, "content": self.rand.choice(self.files), "overwrite": True})], "Writing that down first."
        if step == 1:
            return [("fs_read", {"path": path}), ("memory_search", {"query": " ".join(self.rand.sample(WORDS, 3))})], ""
        if self.recall_every and turn % self.recall_every == 0 and step == 2:
            return [("recall", {"query": " ".join(self.rand.sample(WORDS, 3))})], ""
        if turn % 3 == 0 and step == 2:
            return [("memory_save", {"kind": "memory", "scope": "thread", "title": f"Turn {turn} of {aid[-6:]}",
                                     "content": self.rand.choice(self.answers)[:600]})], ""
        return [("fs_list", {"path": "notes", "depth": 1})], ""

    def parts(self, aid: str, step: int, turn: int) -> tuple[list, str, list[tuple[int, str, str, str | None]]]:
        """The tool calls, the text, and both in the pieces they are streamed in."""
        calls, text = self.plan(aid, step, turn)
        parts: list = []
        if text:
            parts += [(0, "text", text[i:i + 40], None) for i in range(0, len(text), 40)]
        for index, (name, args) in enumerate(calls, 1 if text else 0):
            raw = json.dumps(args)
            parts += [(index, "tool_input", raw[i:i + 200], name) for i in range(0, len(raw), 200)]
        return calls, text, parts


def usage_of(prompt_chars: int, parts: list) -> dict:
    return {"input_tokens": 50, "output_tokens": max(1, sum(len(p[2]) for p in parts) // 4),
            "cache_read_input_tokens": max(0, prompt_chars // 4 - 2000), "cache_creation_input_tokens": 1950}


def make_load_model():
    from wardroom.llm import LLMResult, MockProvider

    class LoadModel(MockProvider):
        """The scripted model for a lead, with the time, the streaming and the request serialisation of a real call."""

        def __init__(self, spec: dict, child: Child):
            super().__init__(0.0)
            self.lo, self.hi = spec["delay"]
            self.child = child
            self.rand = random.Random(spec.get("seed", 7) + 2)
            self.script = Script(spec)
            self.step: dict[str, int] = {}
            self.turn: Counter = Counter()
            self.ended: dict[str, float] = {}

        async def stream(self, on_delta, seconds: float, parts: list[tuple[int, str, str, str | None]]) -> None:
            """Time to the first token, then the deltas spread over the rest, each parsed as an SSE event would be."""
            await asyncio.sleep(seconds * 0.3)
            if not parts:
                await asyncio.sleep(seconds * 0.7)
                return
            pause = seconds * 0.7 / len(parts)
            for index, kind, piece, name in parts:
                json.loads(json.dumps({"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": piece}}))
                on_delta(index, kind, piece, name)
                await asyncio.sleep(pause)

        async def complete(self, req, on_delta):
            child, aid = self.child, req.session
            began = time.monotonic()
            if req.hints.get("tool_results") and aid in self.ended:
                child.gaps.append(round((began - self.ended[aid]) * 1000, 1))
            child.calls_started += 1
            # What the SDK does for every request: the whole of it as JSON, on the event loop.
            sent = json.dumps({"model": req.model, "system": req.system, "tools": req.tools, "messages": req.messages}, separators=(",", ":"))
            seconds = self.rand.uniform(self.lo, self.hi)
            try:
                if req.compact:
                    await asyncio.sleep(seconds)
                    return self._summary(req)
                step = self.step[aid] = 0 if not req.hints.get("tool_results") else self.step.get(aid, 0) + 1
                if step == 0:
                    self.turn[aid] += 1
                turn = self.turn[aid]
                calls, text, parts = self.script.parts(aid, step, turn)
                await self.stream(on_delta, seconds, parts)
                content = ([{"type": "text", "text": text}] if text else []) + [
                    {"type": "tool_use", "id": f"toolu_load_{aid[-6:]}_{turn}_{step}_{i}", "name": n, "input": a} for i, (n, a) in enumerate(calls)]
                usage = usage_of(len(sent), parts)
                return LLMResult(content, "tool_use" if calls else "end_turn", usage, req.model)
            finally:
                self.ended[aid] = time.monotonic()
                child.calls_done += 1
    return LoadModel


# ---------------------------------------------------------------------- with --sdk: the real client, and a stand-in for the API
def make_sdk_model():
    from wardroom.llm import LiveProvider

    class SdkModel(LiveProvider):
        """The provider of a real install. What it does for a call is not touched; which step of the script is due goes with the
        request in a header, so that the stand-in need not read the conversation."""

        def __init__(self, cfg, endpoint, spec: dict, child: Child):
            super().__init__(cfg, endpoint)
            self.lo, self.hi = spec["delay"]
            self.child, self.rand = child, random.Random(spec.get("seed", 7) + 2)
            self.step: dict[str, int] = {}
            self.turn: Counter = Counter()
            self.ended: dict[str, float] = {}

        def _kwargs(self, req, feats, as_text=False):
            due = {"id": req.session, "step": self.step.get(req.session, 0), "turn": self.turn[req.session], "seconds": self.rand.uniform(self.lo, self.hi)}
            return {**super()._kwargs(req, feats, as_text), "extra_headers": {"x-load": json.dumps(due)}}

        async def complete(self, req, on_delta):
            child, aid = self.child, req.session
            if self._get_client().base_url.host != "127.0.0.1":
                child.core.log.error("the model endpoint is not this machine: %s", self._get_client().base_url.host)
                os._exit(3)
            if req.compact:
                raise RuntimeError("the histories of this test are not meant to need a summary")
            began = time.monotonic()
            if req.hints.get("tool_results") and aid in self.ended:
                child.gaps.append(round((began - self.ended[aid]) * 1000, 1))
            child.calls_started += 1
            self.step[aid] = 0 if not req.hints.get("tool_results") else self.step.get(aid, 0) + 1
            if self.step[aid] == 0:
                self.turn[aid] += 1
            try:
                return await super().complete(req, on_delta)
            finally:
                self.ended[aid] = time.monotonic()
                child.calls_done += 1
    return SdkModel


async def serve_api(spec: dict) -> None:
    """The Messages API as far as a load test needs it: every request is answered with the step its header names, streamed over
    the time it names. Ends with the process that started it."""
    import ssl

    from aiohttp import web
    script, n = Script(spec), 0

    async def messages(request):
        nonlocal n
        n += 1
        size, due, number = len(await request.read()), json.loads(request.headers["x-load"]), n
        calls, text, parts = script.parts(due["id"], due["step"], due["turn"])
        usage = usage_of(size, parts)
        response = web.StreamResponse(headers={"content-type": "text/event-stream", "request-id": f"req_load_{number}"})

        async def say(kind: str, **data) -> None:
            await response.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())
        await asyncio.sleep(due["seconds"] * 0.3)
        await response.prepare(request)
        await say("message_start", message={"id": f"msg_load_{number}", "type": "message", "role": "assistant", "model": due.get("model", "claude-load"),
                                            "content": [], "stop_reason": None, "stop_sequence": None, "usage": {**usage, "output_tokens": 1}})
        pause, at = due["seconds"] * 0.7 / max(1, len(parts)), -1
        for index, kind, piece, name in parts:
            if index != at:
                if at >= 0:
                    await say("content_block_stop", index=at)
                at = index
                await say("content_block_start", index=index, content_block={"type": "text", "text": ""} if kind == "text" else
                          {"type": "tool_use", "id": f"toolu_load_{number}_{index}", "name": name, "input": {}})
            await say("content_block_delta", index=index, delta={"type": "text_delta", "text": piece} if kind == "text" else
                      {"type": "input_json_delta", "partial_json": piece})
            await asyncio.sleep(pause)
        await say("content_block_stop", index=at)
        await say("message_delta", delta={"stop_reason": "tool_use" if calls else "end_turn", "stop_sequence": None}, usage={"output_tokens": usage["output_tokens"]})
        await say("message_stop")
        return response

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(spec["cert"], spec["cert_key"])
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_post("/v1/messages", messages)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls)
    await site.start()
    print(runner.addresses[0][1], flush=True)
    await asyncio.get_running_loop().run_in_executor(None, sys.stdin.read)          # until whoever started it is gone
    os._exit(0)


def start_api(spec: dict, work: Path) -> subprocess.Popen:
    """The stand-in in a process of its own, so that what it costs is not taken for the core's; its address goes into `spec`."""
    spec.update(cert=str(work / "api.pem"), cert_key=str(work / "api.key"))
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", spec["cert_key"], "-out", spec["cert"]], check=True, capture_output=True)
    path = work / "api.json"
    path.write_text(json.dumps(spec))
    proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--api", str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=open(work / "api.err", "ab"))
    port = proc.stdout.readline().strip()
    if not port:
        raise RuntimeError(f"the stand-in for the API did not start; see {work / 'api.err'}")
    spec["api"] = f"https://127.0.0.1:{int(port)}"
    return proc


def child_main(spec_path: str) -> None:
    spec = json.loads(Path(spec_path).read_text())
    os.environ.update({"WARDROOM_HOME": spec["home"], "WARDROOM_LLM": "mock", "WARDROOM_DOCKER": "docker-not-used", "STOA_URL": "http://127.0.0.1:1",
                       "WARDROOM_SANDBOX_MODE": "off", "CLAUDE_CONFIG_DIR": str(Path(spec["home"]).parent / "no-claude-config")})
    if spec.get("api"):
        for name in [n for n in os.environ if n.startswith("ANTHROPIC_") or n.lower() in ("http_proxy", "https_proxy", "all_proxy")]:
            del os.environ[name]
        os.environ.update({"ANTHROPIC_BASE_URL": spec["api"], "ANTHROPIC_API_KEY": "not-a-key", "SSL_CERT_FILE": spec["cert"]})
    os.environ.pop("WARDROOM_ENCRYPTION", None)
    os.environ.pop("WARDROOM_OIDC_ISSUER", None)
    Path(os.environ["CLAUDE_CONFIG_DIR"]).mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(REPO / "core"))
    import logging
    logging.basicConfig(filename=str(Path(spec["home"]).parent / "core.log"), level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    global LoadModel
    LoadModel = make_load_model()
    asyncio.run(Child(spec).main())


LoadModel = None


# ====================================================================== the parent: drives, measures from outside, reports
class Core:
    """One child process and the pipes to it."""

    def __init__(self, spec: dict, work: Path):
        self.spec, self.work = spec, work
        path = work / "spec.json"
        path.write_text(json.dumps(spec))
        self.proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--serve", str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=open(work / "child.err", "ab"), env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.metrics: list[dict] = []
        self.replies: asyncio.Queue = asyncio.Queue()
        self.ready: asyncio.Future = asyncio.get_running_loop().create_future()
        self.gone: asyncio.Future = asyncio.get_running_loop().create_future()
        self.started = time.time()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        loop = self.ready.get_loop()
        for raw in self.proc.stdout:
            line = raw.decode(errors="replace")
            if not line.startswith("@"):
                continue
            msg = json.loads(line[1:])
            if "m" in msg:
                self.metrics.append(msg["m"])
            elif "ready" in msg:
                loop.call_soon_threadsafe(lambda m=msg: self.ready.done() or self.ready.set_result(m))
            elif "reply" in msg:
                loop.call_soon_threadsafe(self.replies.put_nowait, msg)
            elif "seeded" in msg:
                print(f"    seeded history in {msg['seeded']} s", flush=True)
        loop.call_soon_threadsafe(lambda: self.gone.done() or self.gone.set_result(self.proc.wait()))

    async def up(self, timeout: float) -> dict:
        """Ready, or what went wrong: a child that dies on the way would otherwise be waited for until the timeout."""
        await asyncio.wait({self.ready, self.gone}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if not self.ready.done():
            raise RuntimeError(f"the core did not start; see {self.work / 'child.err'} and {self.work / 'core.log'}")
        return self.ready.result()

    async def ask(self, cmd: str, timeout: float = 600, **args) -> dict:
        self.proc.stdin.write((json.dumps({"cmd": cmd, **args}) + "\n").encode())
        self.proc.stdin.flush()
        while True:
            msg = await asyncio.wait_for(self.replies.get(), timeout)
            if msg["reply"] == cmd:
                if msg.get("error"):
                    raise RuntimeError(f"{cmd}: {msg['error']}")
                return msg

    def rss_mb(self) -> float | None:
        try:
            return int(subprocess.run(["ps", "-o", "rss=", "-p", str(self.proc.pid)], capture_output=True, text=True, timeout=5).stdout.strip()) / 1024
        except (OSError, ValueError, subprocess.SubprocessError):
            return None


class Web:
    """What the web app asks while people look at it, timed from outside the process."""

    def __init__(self, port: int, access: dict):
        import aiohttp
        self.base = f"http://127.0.0.1:{port}"
        self.access = access
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120))
        self.people = access.get("cookies") or [None]
        self.times: dict[str, list[float]] = {}
        self.errors: Counter = Counter()
        self.streams: list[asyncio.Task] = []
        self.events = 0
        self.chunks = 0

    def headers(self, who: int, write: bool = False) -> dict:
        jar = self.people[who % len(self.people)]
        if jar is None:
            return {"Authorization": f"Bearer {self.access['token']}"}
        h = {"Host": HOST, "Cookie": "; ".join(f"{k}={v}" for k, v in jar.items())}
        if write:
            h["Origin"] = PUBLIC
        return h

    async def timed(self, name: str, method: str, path: str, who: int = 0, body: dict | None = None) -> float | None:
        t = time.perf_counter()
        try:
            async with self.session.request(method, self.base + path, headers=self.headers(who, method != "GET"), json=body) as r:
                await r.read()
                if r.status != 200:
                    self.errors[f"{name} {r.status}"] += 1
                    return None
        except Exception as e:
            self.errors[f"{name} {e.__class__.__name__}"] += 1
            return None
        took = (time.perf_counter() - t) * 1000
        self.times.setdefault(name, []).append(took)
        return took

    async def stream(self, who: int) -> None:
        """One live stream per person, read and thrown away, as an open browser tab does."""
        path = "/api/events" + ("" if self.people[0] else f"?ticket={self.access['ticket']}")
        headers = {**self.headers(who), "X-Wardroom-Active": "1"}
        while True:
            try:
                async with self.session.get(self.base + path, headers=headers, timeout=None) as r:
                    async for chunk in r.content.iter_any():
                        self.chunks += 1
                        self.events += chunk.count(b"\ndata:") + chunk.startswith(b"data:")
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(1)

    def open_streams(self) -> None:
        self.streams = [asyncio.create_task(self.stream(n)) for n in range(len(self.people))]

    async def close(self) -> None:
        for s in self.streams:
            s.cancel()
        await asyncio.gather(*self.streams, return_exceptions=True)
        await self.session.close()

    def take(self) -> dict:
        times, self.times = self.times, {}
        errors, self.errors = self.errors, Counter()
        events, chunks, self.events, self.chunks = self.events, self.chunks, 0, 0
        out = {name: {"n": len(v), "p50": round(pct(v, 50), 1), "p95": round(pct(v, 95), 1), "worst": round(max(v), 1)} for name, v in times.items()}
        out["stream"] = {"events": events, "reads": chunks}           # reads, not writes: a read may join writes, never split one
        if errors:
            out["errors"] = dict(errors)
        return out


async def probe(web: Web, threads: list[str], who: dict, stop: asyncio.Event, post_every: float = 2.0) -> None:
    """Every second, what a person looking at the app asks; every few seconds, a message posted to a busy thread."""
    n, last_post = 0, 0.0
    while not stop.is_set():
        await web.timed("threads", "GET", "/api/threads", n)          # each of the people in turn
        await web.timed("activity", "GET", "/api/activity", n)
        await web.timed("attention", "GET", "/api/attention", n)
        if threads and time.time() - last_post > post_every:
            last_post = time.time()
            tid = threads[n % len(threads)]
            await web.timed("post message", "POST", f"/api/threads/{tid}/messages", who.get(tid, 0), {"content": BUSY_MESSAGE})
        n += 1
        try:
            await asyncio.wait_for(stop.wait(), 1.0)
        except asyncio.TimeoutError:
            pass


def window(metrics: list[dict], a: float, b: float) -> dict:
    """What the child measured between two times."""
    inside = [m for m in metrics if a < m["t"] <= b]
    before = [m for m in metrics if m["t"] <= a]
    if not inside or not before:
        return {}
    first, last = before[-1], inside[-1]
    secs = last["t"] - first["t"]
    lags = [v for m in inside for v in m["lags"]]
    starts = [w for m in inside for k, w in m["waits"] if k == "start"]
    folded = [w for m in inside for k, w in m["waits"] if k == "folded"]
    busy = [w for m in inside for k, w in m["waits"] if k == "busy"]
    gaps = [g for m in inside for g in m["gaps"]]

    def r(v, d=1):
        return None if v is None else round(v, d)
    return {"seconds": round(secs, 1), "lag_ms": {"p50": r(pct(lags, 50)), "p95": r(pct(lags, 95)), "p99": r(pct(lags, 99)), "worst": r(max(lags, default=None))},
            "wait_ms": {"start_p50": r(pct(starts, 50)), "start_p95": r(pct(starts, 95)), "start_worst": r(max(starts, default=None)),
                        "folded_p50": r(pct(folded, 50)), "busy_p50": r(pct(busy, 50)), "n": len(starts)},
            "gap_ms": {"p50": r(pct(gaps, 50)), "p95": r(pct(gaps, 95)), "worst": r(max(gaps, default=None)), "n": len(gaps)},
            "calls_per_min": round((last["calls_done"] - first["calls_done"]) / secs * 60, 1),
            "turns_per_min": round((last["turns"] - first["turns"]) / secs * 60, 1),
            "cpu_pct": round((last["cpu"] - first["cpu"]) / secs * 100, 1),
            "db_pct": round((last["db_s"] - first["db_s"]) / secs * 100, 1), "db_calls_per_s": round((last["db_n"] - first["db_n"]) / secs),
            "db_busy": last["db_busy"] - first["db_busy"], "running": max(m["running"] for m in inside),
            "socket_writes_per_s": round((last.get("writes", 0) - first.get("writes", 0)) / secs)}


async def run_config(name: str, args, work: Path) -> dict:
    users = int(name.split(":")[1]) if ":" in name else 1
    encrypt = name.startswith("shared") or name.endswith("-enc")
    home = work / name.replace(":", "-") / "home"
    shutil.rmtree(home.parent, ignore_errors=True)
    home.mkdir(parents=True)
    steps = [int(s) for s in args.steps.split(",")]
    lo, hi = (float(x) for x in args.delay.split("-"))
    spec = {"home": str(home), "port": args.port, "users": users, "encrypt": encrypt, "threads": max(steps), "delay": [lo, hi],
            "calls": args.calls, "result_kb": args.result_kb, "answer_chars": args.answer_chars, "history_kb": args.history_kb, "big_mb": args.big_mb, "recall_every": args.recall_every}
    print(f"\n== {name}: {users} user(s), {'encrypted' if encrypt else 'plain'}, steps {steps}, {args.step_seconds} s each, model {lo}-{hi} s per call", flush=True)
    api = start_api(spec, home.parent) if args.sdk else None
    core = Core(spec, home.parent)
    out: dict = {"config": name, "users": users, "encrypted": encrypt, "sdk": bool(api), "steps": []}
    try:
        ready = await core.up(1800)
        print(f"    ready after {time.time() - core.started:.1f} s", flush=True)
        saved = json.loads((home / "loadtest.json").read_text())
        web = Web(args.port, ready)
        web.open_streams()
        mean = (lo + hi) / 2
        for n in steps:
            await core.ask("agents", n=n)
            await asyncio.sleep(min(15, args.step_seconds / 4))           # let it settle into the new number
            stop = asyncio.Event()
            prober = asyncio.create_task(probe(web, saved["threads"][:n], saved.get("who", {}), stop))
            web.take()
            await core.ask("profile")
            a = time.time()
            rss = []
            while time.time() - a < args.step_seconds:
                await asyncio.sleep(2)
                rss.append(core.rss_mb())
            b = time.time()
            stop.set()
            await prober
            step = {"agents": n, **window(core.metrics, a, b), "possible_calls_per_min": round(n * 60 / mean, 1),
                    "rss_mb": round(max((x for x in rss if x), default=0), 1), "web_ms": web.take(), "profile": (await core.ask("profile"))["profile"]}
            if args.cprofile and n == steps[-1]:
                step["cprofile"] = {k: v for k, v in (await core.ask("cprofile", seconds=min(20, args.step_seconds))).items() if k != "reply"}
            out["steps"].append(step)
            print(f"    {n:4d} agents: lag p50/p99/worst {step['lag_ms']['p50']}/{step['lag_ms']['p99']}/{step['lag_ms']['worst']} ms, "
                  f"wait p50 {step['wait_ms']['start_p50']} ms, gap p50 {step['gap_ms']['p50']} ms, calls/min {step['calls_per_min']} of {step['possible_calls_per_min']}, "
                  f"cpu {step['cpu_pct']}%, db {step['db_pct']}%, rss {step['rss_mb']} MB, threads p95 {step['web_ms'].get('threads', {}).get('p95')} ms", flush=True)
        # ---- the heavy things, at the top step
        heavy = {"recall": {k: v for k, v in (await core.ask("recall")).items() if k != "reply"}}
        big, lead = saved["big"], saved["leads"][saved["big"]]
        for label, path in (("big activity", f"/api/threads/{big}/activity"), ("big messages", f"/api/threads/{big}/messages"),
                            ("big transcript page", f"/api/agents/{lead}/transcript?limit=200"), ("big usage", f"/api/threads/{big}/usage/requests")):
            a = time.time()
            took = [await web.timed(label, "GET", path) for _ in range(3)]
            lag = await core.ask("lag_between", a=a, b=time.time())
            heavy[label] = {"ms": [round(t, 1) if t else None for t in took], "worst_lag_ms": lag["worst"]}
        web.take()
        out["heavy"] = heavy
        print(f"    heavy: {json.dumps(heavy)}", flush=True)
        await web.close()
        # ---- a crash, and the restart that brings everybody back
        n = steps[-1]
        core.proc.kill()
        await core.gone
        t0 = time.time()
        core = Core(spec, home.parent)
        ready = await core.up(600)
        t_ready = time.time() - t0
        await core.ask("agents", n=n)
        marks: dict = {}
        deadline = time.time() + max(120, args.delay_hi_for_restart(hi))
        while time.time() < deadline and len(marks) < 3:
            await asyncio.sleep(0.25)
            back = core.metrics[-1]["back"] if core.metrics else 0
            for share in (0.5, 0.9, 1.0):
                if share not in marks and back >= share * n:
                    marks[share] = round(time.time() - t0, 2)
        out["restart"] = {"agents": n, "http_ready_s": round(t_ready, 2), "boot_s": ready.get("boot_seconds"),
                          "half_back_s": marks.get(0.5), "ninety_back_s": marks.get(0.9), "all_back_s": marks.get(1.0)}
        print(f"    restart after a crash: {out['restart']}", flush=True)
        t = time.time()
        core.proc.stdin.write(b'{"cmd": "stop"}\n')
        core.proc.stdin.flush()
        try:
            await asyncio.wait_for(asyncio.shield(core.gone), 30)
            out["graceful_stop_s"] = round(time.time() - t, 2)
        except asyncio.TimeoutError:
            out["graceful_stop_s"] = None
    finally:
        if core.proc.poll() is None:
            core.proc.kill()
            core.proc.wait()
        if api:
            api.kill()
            api.wait()
    out["machine"] = machine()
    return out


def machine() -> dict:
    import platform
    info = {"python": platform.python_version(), "system": f"{platform.system()} {platform.release()}", "cpus": os.cpu_count()}
    if sys.platform == "darwin":
        try:
            info["cpu"] = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=5).stdout.strip()
            info["power"] = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5).stdout.split("'")[1]
        except (OSError, IndexError, subprocess.SubprocessError):
            pass
    import sqlite3
    info["sqlite"] = sqlite3.sqlite_version
    return info


async def parent(args) -> None:
    work = Path(args.work) if args.work else Path(tempfile.gettempdir()) / "wardroom-loadtest"
    work.mkdir(parents=True, exist_ok=True)
    args.delay_hi_for_restart = lambda hi: hi * args.calls * 2
    results = []
    for name in args.configs.split(","):
        results.append(await run_config(name.strip(), args, work))
        (work / "results.json").write_text(json.dumps(results, indent=1))
    print(f"\nEverything measured: {work / 'results.json'}")
    if not args.keep:
        for name in args.configs.split(","):
            shutil.rmtree(work / name.strip().replace(":", "-"), ignore_errors=True)


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        child_main(sys.argv[2])
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--api":
        asyncio.run(serve_api(json.loads(Path(sys.argv[2]).read_text())))
        return
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--configs", default="local,local-enc", help="local | local-enc | shared-enc:N, comma separated (default: local,local-enc)")
    p.add_argument("--steps", default="10,25,50", help="agents at work in each step (default 10,25,50)")
    p.add_argument("--step-seconds", type=float, default=40, help="measuring time per step (default 40)")
    p.add_argument("--delay", default="2-6", help="seconds a model call takes, low-high (default 2-6; the real API: 2-20)")
    p.add_argument("--calls", type=int, default=4, help="model calls in a turn (default 4)")
    p.add_argument("--result-kb", type=int, default=8, help="size of the file each turn writes and reads back (default 8)")
    p.add_argument("--answer-chars", type=int, default=1500, help="size of each answer (default 1500)")
    p.add_argument("--history-kb", type=int, default=150, help="transcript every agent starts with (default 150)")
    p.add_argument("--big-mb", type=float, default=3, help="transcript of the big thread's lead (default 3)")
    p.add_argument("--recall-every", type=int, default=5, help="every how many turns an agent searches its history with recall (default 5; 0: never)")
    p.add_argument("--sdk", action="store_true", help="real calls through the Claude SDK and TLS, to a stand-in for the API on this machine")
    p.add_argument("--port", type=int, default=7791)
    p.add_argument("--cprofile", action="store_true", help="also run cProfile for a while at the top step")
    p.add_argument("--work", help="folder for the throwaway data folders and results.json (default: <temp>/wardroom-loadtest)")
    p.add_argument("--keep", action="store_true", help="keep the data folders afterwards")
    args = p.parse_args()
    try:
        asyncio.run(parent(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    main()
