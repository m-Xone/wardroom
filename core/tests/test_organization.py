"""An organization at work, all of it at once: many people who sign in, their private namespaces and several shared ones,
crews that work in them and for one another, and goals that take several people's threads. It is made as people would make
it, through signing in, the API and the engine; nothing is put into the database by hand. It runs encrypted.

Every namespace has a word that is in everything written there. A word in the wrong place is a leak, wherever it comes from.

WARDROOM_TEST_PEOPLE sets how many people there are (12)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import secrets
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import api as api_module, config, recovery_kit, sealing, tools  # noqa: E402

from helpers_hosting import FRESH, PAGE, VISIT, Visitor, app_host, deploy, label_of, with_apps  # noqa: E402
from helpers_oidc import provider  # noqa: E402
from test_pipeline import until  # noqa: E402
from test_recovery_kit import People, run  # noqa: E402
from test_sealing import FILE, holds, told  # noqa: E402
from test_shared import PUBLIC, Browser, Install  # noqa: E402
from test_unlock import UNLOCK, Clock, Setup, beside, handed_over  # noqa: E402
from test_unlock_parts import Collector  # noqa: E402

PEOPLE = max(6, int(os.environ.get("WARDROOM_TEST_PEOPLE", "12")))
TEAMS = {"Payments": 0.34, "Research": 0.34, "Website": 0.34, "Everybody": 1.0}         # and the share of people in each
MARK = re.compile(r"zq[0-9a-f]{10}")
KEY = re.compile(r"yk[0-9a-f]{16}")                    # in the API key that some people have of their own; nobody is ever to see one
IDS = {"thread_id": "threads", "agent_id": "agents", "mission_id": "missions", "task_id": "tasks", "memory_id": "memory", "goal_id": "goals", "request_id": "requests",
       "namespace_id": "namespaces", "message_id": "messages", "app_id": "apps"}


class Organization:
    def __init__(self, tmp_path: Path):
        people = People()
        self.public = recovery_kit.create(people.ask, people.say)
        self.shares = people.shown
        self.tmp, self.dice = tmp_path, random.Random(7)
        self.names = [f"Person {n:02d}" for n in range(PEOPLE)]
        self.browsers: dict[str, Browser] = {}
        self.ids: dict[str, str] = {}                 # name -> user id
        self.members: dict[str, set[str]] = {}        # namespace id -> names
        self.word: dict[str, str] = {}                # namespace id -> its word
        self.team: dict[str, str] = {}                # name of a shared namespace -> its id
        self.let_in: dict[str, set[str]] = {}         # name -> addresses of apps they were added to
        self.keys: dict[str, str] = {}                # name -> their own API key
        self.settings = replace(FILE, recovery_key=self.public)
        self.admins = 1                               # the first this many people are administrators

    @asynccontextmanager
    async def open(self, running: bool = True):
        """The service, with everybody signed in."""
        async with app_host(self.tmp / "stoa") as host, provider(self.tmp, time.time) as (fake, oidc):
            fake_issuer = "http://127.0.0.1"                       # the provider has another port each time, and people are its subjects
            cfg = with_apps(replace(config.load(), home=self.tmp / "home", llm_mode="mock", docker="none", sandbox_mode="off",
                                    public_url=PUBLIC, oidc=oidc, encryption=self.settings, unlock_url=UNLOCK), host)
            self.cfg = cfg
            api = api_module.create_app(cfg)
            it, self.core = Install(api, fake), api.state.core
            self.cfg = self.core.cfg                               # over PostgreSQL (helpers_postgres.py) with the addresses
            self.host, host.api = host, api
            self.core.provider.delay = 0.0005
            ask_model, self.sent, self.paid = self.core.runtime._call_model, [], []

            async def noting(agent, req, *args):                       # everything a model is sent, and for whom
                self.sent.append((self.core.store.namespace_of(agent["thread_id"]), set(MARK.findall(json.dumps([req.system, req.tools, req.messages], default=str)))))
                assert not KEY.search(repr(req))
                self.paid.append((self.core.store.owner_of(agent["thread_id"]), req.credential.id if req.credential else None, req.credential.secret if req.credential else None))
                return await ask_model(agent, req, *args)
            self.core.runtime._call_model = noting
            self.core.db.run("UPDATE users SET issuer=? WHERE issuer LIKE ?", fake.issuer, fake_issuer + "%")
            try:
                for n, name in enumerate(self.names):
                    self.browsers[name] = await it.sign_in({"sub": f"p{n}", "name": name, "email": f"p{n}@example.com", "groups": ["wardroom-admins"] if n < self.admins else []})
                self.declared = api.state.routes.declared
                if running:
                    await self.core.start()
                yield self
                if running:
                    await self.core.runtime.shutdown()
            finally:
                api.state.routes.viewers.close()                       # each person's own connection, as when the service stops
                await self.core.stoa.close()
                if self.core.copy:
                    self.core.copy.end()
                self.core.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                self.core.db.conn.close()
                self.core.db.seal.ring.release()

    async def do(self, name: str, method: str, path: str, body: dict | None = None):
        status, answer = await self.browsers[name].change(method, path, body)
        assert status == 200, (name, method, path, answer)
        return answer

    def of(self, name: str) -> set[str]:
        return {self.word[n] for n, names in self.members.items() if name in names}

    # ------------------------------------------------------------------ people at work
    async def found(self) -> None:
        boss = self.names[0]
        await self.do(boss, "PATCH", "/api/settings", {"limits": {"max_concurrent_agents": 60, "max_concurrent_missions": 50, "max_agents_per_user": 20}})
        for name in self.names:
            self.ids[name] = (await self.browsers[name].get("/api/settings"))[1]["user"]["id"]
            self.members[self.ids[name]], self.word[self.ids[name]] = {name}, f"zq{secrets.token_hex(5)}"
            await self.do(name, "PATCH", "/api/settings", {"profile": {"instructions": f"Always mind {self.word[self.ids[name]]}."}})
        for n, (team, share) in enumerate(TEAMS.items()):
            chosen = self.names if share == 1 else self.dice.sample(self.names, max(3, round(PEOPLE * share)))
            space = (await self.do(chosen[0], "POST", "/api/namespaces", {"name": team}))["id"]
            self.team[team], self.word[space], self.members[space] = space, f"zq{secrets.token_hex(5)}", set(chosen)
            await self.do(chosen[0], "PATCH", f"/api/namespaces/{space}", {"name": f"{team} {self.word[space]}"})
            for m, other in enumerate(chosen[1:]):
                await self.do(chosen[0], "PUT", f"/api/namespaces/{space}/members/{self.ids[other]}", {"role": "manager" if m == 0 else "member"})

    async def some_bring_their_own_key(self) -> None:
        for name in self.names[1::3]:
            shown = (await self.browsers[name].get("/api/settings"))[1]["own_key"]["destination"]
            self.keys[name] = f"sk-ant-api03-yk{secrets.token_hex(8)}"
            await self.do(name, "PUT", "/api/settings/own-key", {"key": self.keys[name], "destination": shown})

    def every_call_was_made_with_the_right_key(self) -> None:
        theirs = {self.ids[name]: key for name, key in self.keys.items()}
        assert {(owner, who, secret) for owner, who, secret in self.paid} == {(o, o if o in theirs else None, theirs.get(o)) for o in self.ids.values()}

    async def work(self) -> None:
        """Everybody at once, on their own things and on those of their teams."""
        async def alone(name: str, n: int) -> None:
            word = self.word[self.ids[name]]
            thread = await self.do(name, "POST", "/api/threads", {"message": f"remember {word} is what I care about"})
            await self.do(name, "POST", f"/api/threads/{thread['id']}/messages", {"content": f"quick: write a note on {word}"})
            await self.do(name, "POST", "/api/memory", {"kind": "note", "scope": "global", "title": f"Note {word}", "content": f"{word} in full"})
            if n % 3 == 0:
                await self.do(name, "POST", "/api/threads", {"message": f"Research {word} and build a prototype of it"})

        async def together(team: str, space: str) -> None:
            word, names = self.word[space], sorted(self.members[space])
            threads = [(await self.do(name, "POST", "/api/threads", {"namespace_id": space, "title": f"{team} {word} {name[-2:]}"}))["id"] for name in names[:4]]
            await self.do(names[0], "POST", f"/api/threads/{threads[0]}/messages", {"content": f"Research {word} and build a prototype of it"})
            await self.do(names[1], "POST", f"/api/threads/{threads[0]}/messages", {"content": f"remember {word} belongs to all of us"})
            await self.do(names[1], "POST", f"/api/threads/{threads[1]}/messages", {"content": f"ask another crew: check {word} for us"})
            await self.do(names[2], "POST", "/api/goals", {"namespace_id": space, "title": f"Reach {word}", "brief": f"All of {word}, done.", "done_when": f"{word} works."})
        await asyncio.gather(*(alone(name, n) for n, name in enumerate(self.names)), *(together(t, s) for t, s in self.team.items()))
        await self.quiet()

    async def goal_of_several_people(self) -> str:
        """One whose parts go to threads that other people started, and that their limits pay for."""
        space = self.team["Everybody"]
        word, names = self.word[space], self.names[:4]
        db = self.core.db
        started = [(await self.do(name, "POST", "/api/threads", {"namespace_id": space, "title": f"{word} by {name}"}))["id"] for name in names[1:]]
        goal = await self.do(names[0], "POST", "/api/goals", {"namespace_id": space, "title": f"Together {word}", "brief": f"{word} by all of us", "show_plan": True})
        await self.quiet()
        lead = db.one("SELECT a.* FROM agents a JOIN goals g ON g.thread_id=a.thread_id WHERE g.id=? AND a.role='lead'", goal["id"])
        text, wrong = await tools.execute(self.core, lead, "goal_plan", {"parts": [
            {"key": f"p{n}", "title": f"Part {n} {word}", "brief": word, "done_when": word, "thread": t, "depends_on": [f"p{n - 1}"] if n else []} for n, t in enumerate(started)]})
        assert not wrong, text
        await self.do(names[0], "POST", f"/api/goals/{goal['id']}/start")
        await until(lambda: db.val("SELECT status FROM goals WHERE id=?", goal["id"]) == "done", timeout=120, what="the goal of several people")
        await self.quiet()
        return goal["id"]

    async def quiet(self) -> None:
        db = self.core.db

        def done() -> bool:
            return not self.core.runtime.turns and not self.core.store.wakeable_agents() and not db.val(
                "SELECT COUNT(*) FROM missions WHERE status IN ('queued','running')") and not db.val("SELECT COUNT(*) FROM goals WHERE status='active'") and not db.val(
                "SELECT COUNT(*) FROM requests WHERE status IN ('open','accepted')")
        try:
            await until(done, timeout=300, what="everybody's work to be done")
        except AssertionError as e:                    # what it was that did not end
            open_ = {"turns": len(self.core.runtime.turns), "wakeable": self.core.store.wakeable_agents()[:10],
                     "missions": db.all("SELECT id, thread_id, status, hold_reason, acceptance_state, created_at, started_at FROM missions WHERE status IN ('queued','running')")[:8],
                     "tasks": db.all("SELECT mission_id, key, role, status, assignee_agent_id FROM tasks WHERE status NOT IN ('done','failed','cancelled') AND mission_id IS NOT NULL")[:12],
                     "agents": db.all("SELECT role, status, turns, error FROM agents WHERE status NOT IN ('idle','retired')")[:12], "goals": db.all("SELECT status, paused, nudges FROM goals"),
                     "requests": db.all("SELECT status, mission_id FROM requests WHERE status IN ('open','accepted')")[:8], "resting": self.core.db.seal.broken, "now": time.time(),
                     "count": {t: db.val(f"SELECT COUNT(*) FROM {t}") for t in ("agents", "missions", "transcript", "events")}, "last": db.all("SELECT ts, type FROM events ORDER BY id DESC LIMIT 5")}
            raise AssertionError(f"{e}: {json.dumps(open_, default=str)}") from None

    # ------------------------------------------------------------------ hosted apps
    async def host_apps(self) -> None:
        """In every namespace an app of the same name, static or with a server of its own, with a preview beside it."""
        self.apps: dict[str, str] = {}                # address -> namespace id
        for n, (space, names) in enumerate(self.members.items()):
            name, word = sorted(names)[0], self.word[space]
            thread = (await self.do(name, "POST", "/api/threads", {"namespace_id": space, "title": f"apps {word}"}))["id"]
            made, refused = await deploy(self.core, thread, "dashboard", word, "service" if n % 2 else "static")
            assert not refused, made
            self.apps[label_of(made)] = space
            box = f"wardroom-sbx-{n}"
            self.core.db.insert("sandboxes", {"id": f"sb_app{n}", "thread_id": thread, "name": "main", "image": "i", "runtime": "docker", "network": "egress", "status": "running",
                                              "container": box, "created_at": "2026-01-01T00:00:00.000Z", "last_used_at": "2026-01-01T00:00:00.000Z", "mode": "container"})
            url = await self.core.sandboxes.expose(self.core.db.one("SELECT * FROM sandboxes WHERE id=?", f"sb_app{n}"), 3000)
            self.apps[label_of({"url": url})] = space
        self.host.words = {label: self.word[space] for label, space in self.apps.items()}
        assert len(self.apps) == 2 * len(self.members)

    async def nobody_else_gets_into_an_app(self) -> int:
        """Everybody at every address: by the front door, and then with everything they can lay their hands on. Returns how many answers had
        something in them, which is right for as many as there are members."""
        await asyncio.sleep(FRESH * 1.5)
        visitors = {name: Visitor(self.host, self.browsers[name]) for name in self.names}
        opened, allowed = 0, {name: {label for label, space in self.apps.items() if name in self.members[space]} | self.let_in.get(name, set()) for name in self.names}
        for name, visitor in visitors.items():
            for label in self.apps:
                status, _, text = await visitor.open(label)
                words = set(MARK.findall(text))
                assert (words == {self.host.words[label]} and status == 200) if label in allowed[name] else (not words and status == 404), (name, label, status, text[:200])
                opened += bool(words)
        for name, visitor in visitors.items():
            own = {label: visitor.cookies(label).get(VISIT) for label in allowed[name]}
            session = self.browsers[name].cookies["__Host-wardroom"]
            for label in self.dice.sample(sorted(set(self.apps) - allowed[name]), min(6, len(self.apps) - len(allowed[name]))):
                mine = next(iter(own))
                host = f"{label}.apps.example.net"
                cookies = [f"{VISIT}={own[mine]}", f"{VISIT}={session}", f"__Host-wardroom={session}", f"{VISIT}={own[mine]}; {VISIT}={session}", f"{VISIT}={'A' * 43}", ""]
                headers = [{}, PAGE, {"X-Forwarded-Host": f"{mine}.apps.example.net"}, {"X-Wardroom-Name": name, "X-Wardroom-Email": "p0@example.com"}, {"X-Stoa-Guarded": "1"},
                           {"Authorization": f"Bearer {own[mine]}"}, {"Service-Worker": "script"}, {"Origin": f"https://{host}"}]
                paths = ["/", "/index.html", "/api/apps", f"/api/apps/{label}", "//index.html", "/.wardroom/../index.html", "/.wardroom/enter?code=" + "x" * 43 + "&state=" + "y" * 43,
                         f"/?host={mine}", "/%2e%2e/" + mine, f"/../{mine}/index.html"]
                hosts = [host, host.upper(), host + ".", host + ":443", f"{label}.localhost", f"{label}.localhost:7800", label, f"x.{host}", f"{host}.example.org", f"{mine}.{host}",
                         "localhost", "127.0.0.1", "stoa.localhost", "apps.example.net", "wardroom.example"]
                tries = [(host, "/", c, h) for c in cookies for h in headers] + [(host, p, cookies[0], {}) for p in paths] + [(h, "/", c, {}) for h in hosts for c in (cookies[0], "")]
                for at, path, cookie, more in tries:
                    async with self.host.stoa.client.session.get(self.host.stoa.url(path), headers={"Host": at, **({"Cookie": cookie} if cookie else {}), **more}, allow_redirects=False) as r:
                        said = str(r.headers) + (await r.read()).decode("utf-8", "replace")
                        assert not MARK.search(said) and r.status != 200, (name, at, path, cookie, more, r.status, said[:300])
        return opened

    # ------------------------------------------------------------------ what they see
    async def look(self, name: str) -> tuple[set[str], int]:
        """Everything the API will tell somebody: all routes that read, for every record they can find. (words, answers)"""
        browser, seen, count = self.browsers[name], {k: set() for k in IDS}, 0
        words: set[str] = set()
        for t, table in IDS.items():
            seen[t] = {r["id"] for r in self.core.db.all(f"SELECT id FROM {table} WHERE " + self._theirs(table), self.ids[name])}
        for method, path in self.declared:
            names = re.findall(r"\{(\w+)\}", path)
            if method != "GET" or path == "/api/events" or [n for n in names if n not in IDS] or path.endswith(("/raw", "/content")):
                continue
            for one in sorted(seen[names[0]]) if names else [""]:
                status, _, text = await browser.ask("GET", path.replace("{%s}" % names[0], one) if names else path)
                assert status in (200, 403) and (status == 200 or not names), (name, path, status, text[:200])
                assert not KEY.search(text), (name, path)
                words |= set(MARK.findall(text))
                count += 1
        return words, count

    @staticmethod
    def _theirs(table: str) -> str:
        spaces = "(SELECT namespace_id FROM members WHERE user_id=?)"
        if table == "namespaces":
            return f"id IN {spaces}"
        return f"namespace_id IN {spaces}" if table in ("threads", "memory", "goals", "requests", "apps") else f"thread_id IN (SELECT id FROM threads WHERE namespace_id IN {spaces})"

    async def try_others(self, name: str, count: int = 40) -> None:
        """Records of namespaces they are not in are like none at all, by whatever route."""
        for t, table in IDS.items():
            all_of_it = {r["id"] for r in self.core.db.all(f"SELECT id FROM {table}")}
            others = sorted(all_of_it - {r["id"] for r in self.core.db.all(f"SELECT id FROM {table} WHERE " + self._theirs(table), self.ids[name])})
            routes = [(m, p) for m, p in self.declared if re.findall(r"\{(\w+)\}", p)[:1] == [t] and len(re.findall(r"\{", p)) == 1]
            for one in self.dice.sample(others, min(len(others), max(1, count // max(1, len(routes))))):
                for method, path in routes:
                    status, _, text = await self.browsers[name].ask(method, path.replace("{%s}" % t, one), {"title": "x", "content": "x", "name": "x"})
                    assert status == 404 and not MARK.search(text), (name, method, path, status, text[:200])

    async def agents_try_to_reach_out(self) -> None:
        """What an agent is told and can do, with ids of other namespaces in its hands."""
        db, core = self.core.db, self.core
        for space, word in self.word.items():
            lead = db.one("SELECT a.* FROM agents a JOIN threads t ON t.id=a.thread_id WHERE t.namespace_id=? AND a.role='lead' AND a.status != 'retired'", space)
            if not lead:
                continue
            for name, args in (("list_apps", {}), ("app_status", {"name": "dashboard"}), ("find_agents", {}), ("memory_search", {"query": "zq"}), ("list_missions", {}), ("read_messages", {}), ("list_tasks", {})):
                text, _ = await tools.execute(core, lead, name, args)
                assert set(MARK.findall(text)) <= {word}, (name, text[:300])
            outside = {t: self.dice.choice([r["id"] for r in db.all(f"SELECT id FROM {t} WHERE " + ("namespace_id != ?" if t in ("threads", "memory", "requests") else
                                                                                                  "thread_id IN (SELECT id FROM threads WHERE namespace_id != ?)"), space)])
                       for t in ("threads", "agents", "missions", "memory", "requests", "tasks")}
            rows = {t: db.val(f"SELECT COUNT(*) FROM {t}") for t in ("inbox", "bus", "requests", "missions")}
            for name, args in (("send_message", {"to": outside["agents"], "body": "x"}), ("send_message", {"to": "director", "body": "x", "mission_id": outside["missions"]}),
                               ("request_work", {"to": outside["threads"], "title": "x", "brief": "x", "done_when": "x"}), ("request_work", {"to": outside["agents"], "title": "x", "brief": "x", "done_when": "x"}),
                               ("fs_import", {"thread": outside["threads"]}), ("answer_request", {"request_id": outside["requests"], "accept": True}), ("get_mission", {"mission_id": outside["missions"]}),
                               ("cancel_mission", {"mission_id": outside["missions"]}), ("get_task", {"task": outside["tasks"]}), ("memory_update", {"id": outside["memory"], "content": "x"}),
                               ("memory_delete", {"id": outside["memory"]}), ("ask_user", {"question": "x", "mission_id": outside["missions"]})):
                text, wrong = await tools.execute(core, lead, name, args)
                assert wrong and set(MARK.findall(text)) <= {word}, (name, args, text[:300])
            assert rows == {t: db.val(f"SELECT COUNT(*) FROM {t}") for t in rows}

    async def unread(self, name: str) -> dict[str, int]:
        return {t["id"]: t["unread"] for t in (await self.browsers[name].get("/api/threads"))[1]}

    async def reading_is_ones_own(self) -> None:
        """One member of a team opens a thread. It is read for them, on the pages they have open, and for nobody else."""
        space = self.team["Everybody"]
        reader, *others = sorted(self.members[space])
        tid = max((await self.unread(reader)).items(), key=lambda t: (self.core.store.namespace_of(t[0]) == space, t[1]))[0]
        before = {name: await self.unread(name) for name in (reader, *others)}
        assert self.core.store.namespace_of(tid) == space and all(b[tid] > 0 for b in before.values())
        async with self.browsers[reader].stream() as (mine, _), self.browsers[others[0]].stream() as (theirs, _):
            await self.do(reader, "POST", f"/api/threads/{tid}/read")
            await until(lambda: "thread.read" in "".join(mine), what="the reader's other page to hear of it")
            assert "thread.read" not in "".join(theirs)
        assert await self.unread(reader) == {**before[reader], tid: 0}
        assert {name: await self.unread(name) for name in others} == {name: before[name] for name in others}

    def every_value_is_under_its_own_key(self) -> int:
        db, ring, count = self.core.db, self.core.db.seal.ring, 0
        for table, (columns, _, _) in sealing.COLUMNS.items():
            for r in db.conn.execute(f"SELECT * FROM main.{table}").fetchall():
                for c in columns:
                    if r[c] not in (None, *sealing.EMPTY):
                        key = ring.store.data_key(r[c].split(":")[2])
                        assert (key["user_id"], key["kind"]) == self.core.db.seal.scope_of(table, dict(r))[:2], (table, c)
                        count += 1
        return count

    def every_row_is_where_it_belongs(self) -> int:
        """Of everything in the database: whose words are in it. Returns how many rows had any."""
        db, count = self.core.db, 0
        space = {r["id"]: r["namespace_id"] for r in db.all("SELECT id, namespace_id FROM threads")}
        thread = {r["id"]: r["thread_id"] for r in db.all("SELECT id, thread_id FROM agents")}
        item = {r["id"]: r["namespace_id"] for r in db.all("SELECT id, namespace_id FROM memory")}
        for table in sealing.COLUMNS:
            for r in db.all(f"SELECT * FROM {table}"):
                words = set(MARK.findall(json.dumps(r)))
                if not words:
                    continue
                count += 1
                where = {"threads": lambda: r["namespace_id"], "namespaces": lambda: r["id"], "transcript": lambda: space[thread[r["agent_id"]]], "user_settings": lambda: r["user_id"],
                         "memory_events": lambda: item[r["memory_id"]], "events": lambda: space.get(r["thread_id"]) or r["owner_id"]}.get(
                    table, lambda: r.get("namespace_id") or space[r["thread_id"]])()
                assert words == {self.word[where]}, (table, r["id"] if "id" in r else r, where)
        return count


@pytest.fixture
def organization(tmp_path):
    return Organization(tmp_path)


def test_an_organization_at_work(organization, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    org = organization
    size: dict = {}

    async def first_day():
        async with org.open():
            await org.found()
            await org.some_bring_their_own_key()
            watching = [org.names[0], *org.names[-3:]]                 # an administrator, and three others, with the app open all day
            async with AsyncExitStack() as open_pages:
                pages = {name: (await open_pages.enter_async_context(org.browsers[name].stream()))[0] for name in watching}
                await org.work()
                for name, said in pages.items():
                    words = set(MARK.findall("".join(said)))
                    assert not KEY.search("".join(said)), name
                    assert len(said) > 50 and org.word[org.ids[name]] in words and words <= org.of(name), name
            goal = await org.goal_of_several_people()
            await org.host_apps()
            db = org.core.db
            count = lambda what: db.val(f"SELECT COUNT(*) FROM {what}")  # noqa: E731
            size.update({t: count(t) for t in ("users", "namespaces", "threads", "agents", "missions", "tasks", "messages", "transcript", "memory", "requests", "goals", "events")})
            # The work was really done, by crews and across threads.
            assert count("missions WHERE status != 'done'") == 0 and count("agents WHERE status='error'") == 0 and count("goals WHERE status='done'") == len(TEAMS) + 1
            assert count("requests WHERE status='done' AND from_thread_id != to_thread_id") >= 3 * len(TEAMS)
            payers = {r["owner_id"] for r in db.all("SELECT t.owner_id FROM requests r JOIN goal_parts p ON p.id=r.part_id JOIN threads t ON t.id=r.to_thread_id WHERE p.goal_id=?", goal)}
            assert payers == {org.ids[n] for n in org.names[:4]}       # each part counted against whoever's thread did it; the lead added some of its own
            assert count("bus WHERE other_thread_id IS NOT NULL") > 0
            # Nothing is in the wrong place, and everybody sees all of theirs and nothing else.
            assert org.every_row_is_where_it_belongs() > 1000 and org.every_value_is_under_its_own_key() > 5000
            assert len(org.sent) > 200 and all(words <= {org.word[space]} for space, words in org.sent)       # no model is told of another namespace
            org.every_call_was_made_with_the_right_key()
            for name in org.names:
                words, _ = await org.look(name)
                assert words == org.of(name), name
                await org.try_others(name)
            await org.agents_try_to_reach_out()
            right = sum(len(org.members[space]) for space in org.apps.values())
            assert await org.nobody_else_gets_into_an_app() == right
            # Somebody of no team of theirs is let in to one app, and gets that one and nothing beside it.
            label, space = next((i, s) for i, s in org.apps.items() if i.startswith("app-") and s == org.team["Research"])
            guest, boss = next(n for n in org.names if n not in org.members[space]), next(n for n in org.names if org.core.db.val(
                "SELECT 1 FROM members WHERE namespace_id=? AND user_id=? AND role='manager'", space, org.ids[n]))
            status, said = await org.browsers[boss].change("POST", f"/api/apps/{label}/people", {"who": f"p{org.names.index(guest)}@example.com"})
            assert status == 409 and said["found"]["name"] == guest                      # this provider confirms no addresses
            await org.do(boss, "POST", f"/api/apps/{label}/people", {"who": said["found"]["id"]})
            org.let_in[guest] = {label}
            assert await org.nobody_else_gets_into_an_app() == right + 1
            listed = (await org.browsers[guest].get("/api/apps"))[1]["open_to_you"]
            assert [a["id"] for a in listed] == [label] and set(MARK.findall(json.dumps(listed))) == {org.word[space]}
            await org.do(boss, "DELETE", f"/api/apps/{label}/people/{org.ids[guest]}")
            org.let_in = {}
            assert await org.nobody_else_gets_into_an_app() == right
            await org.reading_is_ones_own()
            total = (await org.browsers[org.names[0]].get("/api/usage/fleet"))[1]
            assert len([p for p in total["people"] if not p.get("watch")]) == PEOPLE and sum(p["cost_usd"] for p in total["people"]) == pytest.approx(total["total"]["cost_usd"], abs=0.01)
            assert not MARK.search(json.dumps(total)) and not KEY.search(json.dumps(total))
            assert {c["name"] for c in total["by_credential"]} == {"The organization", *org.keys}
            assert sum(c["cost_usd"] for c in total["by_credential"]) == pytest.approx(total["total"]["cost_usd"], abs=0.01)
            # Somebody leaves a team, and it is gone for them.
            space = org.team["Payments"]
            boss = next(n for n in org.names if (db.val("SELECT role FROM members WHERE namespace_id=? AND user_id=?", space, org.ids[n]) == "manager"))
            leaver = next(n for n in sorted(org.members[space]) if n != boss)
            await org.do(boss, "DELETE", f"/api/namespaces/{space}/members/{org.ids[leaver]}")
            org.members[space].discard(leaver)
            assert (await org.look(leaver))[0] == org.of(leaver) and org.word[space] not in org.of(leaver)
            assert await org.nobody_else_gets_into_an_app() == right - 2                  # the team's app, and its preview
            # Somebody else joins. What was said there before is not news to them.
            joiner = next(n for n in org.names if n not in org.members[space] and n != leaver)
            await org.do(boss, "PUT", f"/api/namespaces/{space}/members/{org.ids[joiner]}")
            org.members[space].add(joiner)
            counts = await org.unread(joiner)
            assert [counts[r["id"]] for r in db.all("SELECT id FROM threads WHERE namespace_id=?", space)] == [0] * count(f"threads WHERE namespace_id='{space}'")
            size["leaver"] = leaver
            return told(org.core)
    before = asyncio.run(first_day())
    print({k: v for k, v in size.items() if k != "leaver"})
    for word in org.word.values():                                     # and on disk there is nothing of it, nor in the log
        assert [f for f in holds(org.tmp, word) if not re.fullmatch(r"stoa/apps/app-\w{10}/releases/1/index\.html", Path(f).as_posix())] == []      # an app's own files are in its container's reach
        assert word not in caplog.text
    for key in org.keys.values():
        assert holds(org.tmp, KEY.search(key)[0]) == [] and not KEY.search(caplog.text)

    # The organization key is lost. Three people bring everything back.
    (org.tmp / "home" / "keys" / "organization.json").unlink()
    code, said = run(monkeypatch, org.cfg, "restore", *[s for i, s in enumerate(org.shares) if i in (0, 2, 4)])
    assert code == 0 and f"{len(org.word) + 1} namespaces" in said, said

    async def second_day():
        async with org.open():
            after = told(org.core)
            for table in sealing.COLUMNS:
                if table != "events":
                    key = lambda r: json.dumps(r, sort_keys=True)  # noqa: E731
                    assert sorted(map(key, before[table])) == sorted(map(key, after[table])), table
            for name, key in org.keys.items():
                assert org.core.keys.credential(org.ids[name]).secret == key and org.core.keys.trouble(org.ids[name]) is None
            for name in org.names[:4] + [size["leaver"]]:
                assert (await org.look(name))[0] == org.of(name), name
            # A value in one team is damaged. That team rests, and everybody else's work goes on.
            hurt, db = org.team["Research"], org.core.db
            org.core.provider.delay = 0.05                             # so that the job is not over before anything is damaged
            asked = {hurt: (await org.do(sorted(org.members[hurt])[0], "POST", "/api/threads", {"namespace_id": hurt, "message": f"quick: look at {org.word[hurt]} again"}))["id"]}
            # (Once it is handed on: a scripted lead does not go back to what it was asked, as a model does that reads its history.)
            await until(lambda: db.val("SELECT 1 FROM missions WHERE thread_id=?", asked[hurt]), timeout=30, what="the job to be handed on")
            message = db.val("SELECT m.id FROM messages m JOIN threads t ON t.id=m.thread_id WHERE t.namespace_id=? AND m.role='user'", hurt)
            good = db.conn.execute("SELECT content FROM main.messages WHERE id=?", (message,)).fetchone()[0]
            db.conn.execute("UPDATE main.messages SET content='planted' WHERE id=?", (message,))
            try:
                org.core.store.message_row(message)
            except Exception as e:
                org.core.runtime._cannot_read(e)
            org.core.provider.delay = 0.0005
            for space, names in org.members.items():
                name = sorted(names)[0]
                if space == hurt:                                      # nothing new there, and that is said
                    for path, body in (("/api/threads", {"namespace_id": space, "message": "x"}), (f"/api/threads/{asked[hurt]}/messages", {"content": "x"}),
                                       ("/api/goals", {"namespace_id": space, "title": "x", "brief": "x"})):
                        status, answer = await org.browsers[name].change("POST", path, body)
                        assert status == 503 and "Nothing was changed" in answer["error"], (path, status, answer)
                    assert (await org.browsers[name].change("POST", "/api/threads/th_none/messages", {"content": "x"}))[0] == 404
                    continue
                thread = (await org.do(name, "POST", "/api/threads", {"namespace_id": space, "message": f"quick: look at {org.word[space]} again"}))["id"]
                asked[space] = thread

            def missions(space):
                return db.conn.execute("SELECT COUNT(*) FROM main.missions WHERE thread_id=? AND status='done'", (asked[space],)).fetchone()[0]
            await until(lambda: all(missions(s) for s in asked if s != hurt), timeout=120, what="everybody else's work")
            assert missions(hurt) == 0
            member = sorted(org.members[hurt])[0]
            assert (await org.browsers[member].get("/api/attention"))[1]["count"] >= 1
            db.conn.execute("UPDATE main.messages SET content=? WHERE id=?", (good, message))
            org.core.db.seal._looked -= 1000
            await until(lambda: missions(hurt), timeout=120, what="the team to go on once it is put right")
            await org.quiet()
            org.every_row_is_where_it_belongs()
    asyncio.run(second_day())


def test_supervised_access_opens_exactly_what_was_approved_and_then_nothing(organization, caplog):
    """Two administrators open one person's private namespace through the unlock service. Through it they read that and nothing else,
    by any kind, search or export; through the main server, by any route, the event stream or the files, they read nothing of it, as
    before; afterwards nothing at all; and every record that was shown is in the log outside, and in what the person is told."""
    caplog.set_level(logging.INFO)
    org = organization
    org.names, org.admins = org.names[:6], 2

    async def day():
        async with org.open():
            await org.found()
            await org.work()
            first, second = org.names[:2]
            target = next(n for n in org.names[2:] if org.ids[n] in {r["user_id"] for r in org.core.db.all("SELECT user_id FROM members")})
            space, word = org.ids[target], org.word[org.ids[target]]
            others = set(org.word.values()) - {word}
            before = {name: (await org.look(name))[0] for name in (first, second)}
            async with Collector() as sink:
                s, clock = Setup(), Clock()
                s.unlock, s.app, ring = beside(org.cfg, org.tmp / "unlock", sink.url, None, clock)
                s.sink, s.keys = sink, {}
                s.u = {"root": await handed_over(org.browsers[first], s.app), "rita": await handed_over(org.browsers[second], s.app)}
                try:
                    for name in s.u:
                        assert (await s.register(name))[0] == 200
                    asked = (await s.act("root", {"act": "request", "namespace_id": space, "minutes": 60, "export": True, "reason": "A complaint about their work"}))[1]
                    assert (await s.act("rita", {"act": "approve", "request": asked["id"]}))[1]["status"] == "open"
                    token = (await s.act("root", {"act": "view", "request": asked["id"]}))[1]["view"]
                    shown, seen = [], set()
                    async with org.browsers[first].stream() as (live, _):
                        for kind in (await s.read("root", token, "kinds"))[1]["kinds"]:
                            status, got = await s.read("root", token, "rows", kind=kind)
                            assert status == 200, got
                            shown += got["rows"]
                        for query in [word, "zq", *sorted(others)]:
                            shown += (await s.read("root", token, "search", q=query))[1]["rows"]
                        exported = (await s.read("root", token, "export"))[1]["rows"]
                        shown += exported
                        await org.do(target, "POST", "/api/threads", {"message": f"quick: one more about {word}"})          # while it is open, and watched
                        await org.quiet()
                        for name in (first, second):                       # the main server is as it was for them, route by route
                            assert (await org.look(name))[0] == before[name], name
                            await org.try_others(name)
                        for thread in [r["id"] for r in org.core.db.all("SELECT id FROM threads WHERE namespace_id=?", space)]:
                            for path in (f"/api/threads/{thread}/files", f"/api/threads/{thread}/files/content?path=notes.md", f"/api/threads/{thread}/files/raw?path=notes.md"):
                                status, _, text = await org.browsers[first].ask("GET", path)
                                assert status == 404 and word not in text, path
                        assert word not in "".join(live)
                    for r in shown:
                        seen |= set(MARK.findall(json.dumps(r)))
                    assert seen == {word} and len({tuple(r["record"]) for r in exported}) == len(exported) > 10
                    assert {r["record"][0] for r in exported} >= {"threads", "messages", "memory"}
                    # Time is up: nothing more, by any kind.
                    clock.t += 61 * 60
                    for what in ("kinds", "rows", "search", "export"):
                        assert (await s.read("root", token, what, kind="threads", q=word))[0] == 403
                    await s.unlock.tick()
                    records = {tuple(r) for e in s.log() if e["what"] == "records read" for r in e["records"]}
                    assert records == {tuple(r["record"]) for r in shown}
                    assert {tuple(r) for r in s.log()[-1]["records"]} == records and s.log()[-1]["what"] == "access ended"
                    told = (await org.browsers[target].get("/api/access"))[1]
                    told = [n for n in told if not n["for_admins"]]
                    assert len(told) == 1 and {(o["table"], o["id"]) for o in told[0]["opened"]} == records
                    assert told[0]["by"]["name"] == first and told[0]["approved_by"]["name"] == second
                    for name in org.names:
                        if name != target and space not in {m["namespace_id"] for m in org.core.db.all("SELECT namespace_id FROM members WHERE user_id=?", org.ids[name])}:
                            assert [n for n in (await org.browsers[name].get("/api/access"))[1] if not n["for_admins"]] == [], name
                    assert s.unlock.store.broken_link() is None and not s.unlock.store.unrecorded()
                finally:
                    s.unlock.close()
                    ring.release()
            return word, others
    word, others = asyncio.run(day())
    for w in (word, *others):                                              # nothing reached a file but what was searched for, in the service's own record
        assert not [p for p in holds(org.tmp, w) if Path(p).parts[0] != "unlock"], w
