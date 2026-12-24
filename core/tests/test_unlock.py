"""Supervised access, through the unlock service's own pages, beside a shared install that runs encrypted. Two administrators
with security keys in software, two members, a log outside on loopback and a mail server on loopback. test_organization.py
has the same at the scale of an organization, and what the main server shows meanwhile."""
from __future__ import annotations

import json
import secrets
import sys
import threading
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import api as api_module, config, mail  # noqa: E402
from wardroom.crypto import Keyring, Mode  # noqa: E402
from wardroom.unlock import outlog, service, web  # noqa: E402
from wardroom.unlock.store import Store  # noqa: E402

from helpers_oidc import provider, sync  # noqa: E402
from helpers_webauthn import SoftKey  # noqa: E402
from test_sealing import FILE  # noqa: E402
from test_shared import BOB, PUBLIC, ROOT, Browser, Install  # noqa: E402
from test_unlock_parts import Collector, FakeSMTP  # noqa: E402

RITA = {"sub": "rita-1", "email": "rita@example.com", "name": "Rita", "groups": ["wardroom-admins"]}
SAM = {"sub": "sam-1", "email": "sam@example.com", "name": "Sam", "groups": ["wardroom-admins"]}
UNLOCK = "https://unlock.example"            # the unlock service's own origin: not Wardroom's (PUBLIC)


def key() -> SoftKey:
    return SoftKey(rp_id="unlock.example", origin=UNLOCK)


class UnlockBrowser(Browser):
    """A browser on the unlock service's origin, with that origin's cookies only."""

    def scope(self, method, target, headers):
        return super().scope(method, target, {"host": "unlock.example", **({"origin": UNLOCK} if method not in ("GET", "HEAD") else {}), **(headers or {})})


async def begin(main: Browser, u: "UnlockBrowser") -> tuple[int, str]:
    """The hand-over as a browser goes through it: begun on the unlock service's origin, through Wardroom's /auth/unlock, and back.
    (Wardroom's status, the path of the way back on the unlock service, or "")"""
    status, head, _ = await u.ask("GET", "/unlock/sign-in")
    assert status == 303 and head["location"].startswith(PUBLIC + "/auth/unlock?n=")
    asked = head["location"][len(PUBLIC):]
    status, head, text = await main.ask("GET", asked)
    if status != 200:
        return status, ""
    assert f'action="{asked}"' in text                                     # Wardroom asks first, on its own page
    status, head, _ = await main.ask("POST", asked)
    return status, head["location"][len(UNLOCK):] if status == 303 else ""


async def handed_over(main: Browser, app) -> "UnlockBrowser":
    u = UnlockBrowser(app)
    status, back = await begin(main, u)
    if status == 303:
        assert back.startswith("/unlock/hand-over?ticket=") and (await u.ask("GET", back))[0] == 303
    return u


ANN = {"sub": "ann-1", "email": "ann@example.com", "name": "Ann", "groups": ["others"]}


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


class Setup:
    """The install, the unlock service beside it, and a browser of each person for both."""

    async def act(self, name: str, what: dict, key: SoftKey | None = None, **tamper) -> tuple[int, dict]:
        status, draft = await self.u[name].change("POST", "/unlock/api/drafts", what)
        if status != 200:
            return status, draft
        signature = (key or self.keys[name]).get(draft["sign"], **tamper)
        return await self.u[name].change("POST", "/unlock/api/sign", {"draft": draft["draft"], "signature": signature})

    async def register(self, name: str, key: SoftKey | None = None) -> tuple[int, dict]:
        key = key or self.keys.setdefault(name, globals()["key"]())
        status, begun = await self.u[name].change("POST", "/unlock/api/keys/begin", {"label": f"{name}'s key"})
        assert status == 200, begun
        body = {"draft": begun["draft"], "credential": key.create(begun["create"])}
        return await self.u[name].change("POST", "/unlock/api/keys/finish", body)

    async def read(self, name: str, token: str, what: str, **query) -> tuple[int, dict]:
        q = "&".join(f"{k}={v}" for k, v in query.items())
        status, _, text = await self.u[name].ask("GET", f"/unlock/api/view/{what}{'?' + q if q else ''}", headers={"x-unlock-view": token})
        return status, json.loads(text)

    def log(self, everything: bool = False) -> list[dict]:
        """What the log outside got; without the entries that say who was told, unless asked for."""
        return [g["entry"] for g in self.sink.got if everything or g["entry"]["what"] != "people told"]

    def mails_to(self, address: str, subject: str = "") -> list[str]:
        return [m["data"] for m in self.smtp.mails if any(address in r for r in m["to"]) and f"Subject: {subject}" in m["data"]]

    async def notices(self, name: str) -> list[dict]:
        return (await self.b[name].get("/api/access"))[1]


def beside(cfg, folder: Path, log_url: str, sender, clock):
    """The unlock service for this install, in this process but with its own data, its own keyring and its own connections: (unlock, app, keyring)."""
    ring = Keyring(Mode.REQUIRED, cfg.encryption.store(cfg.home, create=False), cfg.encryption.kms(cfg.home))
    unlock = service.Unlock(cfg.db_path, Store(folder / "unlock.db"), ring, outlog.from_setting(log_url), service.Place(UNLOCK, "unlock.example"),
                            sender, PUBLIC, clock)
    return unlock, web.create(unlock, UNLOCK, cfg.web_dir, ticking=False), ring


@asynccontextmanager
async def setup(tmp_path, *, mailer: bool = True):
    s = Setup()
    s.clock, s.keys = Clock(), {}
    async with AsyncExitStack() as stack, provider(tmp_path, time.time) as (fake, oidc):
        cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off",
                      public_url=PUBLIC, oidc=oidc, encryption=FILE, unlock_url=UNLOCK)
        api = api_module.create_app(cfg)
        cfg = api.state.core.cfg                                # over PostgreSQL (helpers_postgres.py) with the addresses
        s.cfg, s.core, it = cfg, api.state.core, Install(api, fake)
        s.b = {n: await it.sign_in(p) for n, p in (("root", ROOT), ("rita", RITA), ("bob", BOB), ("ann", ANN), ("sam", SAM))}
        s.ids = {n: (await b.get("/api/settings"))[1]["user"]["id"] for n, b in s.b.items()}
        s.word = {k: f"zq{secrets.token_hex(5)}" for k in ("one", "two", "team", "memory")}
        s.t1 = (await s.b["bob"].change("POST", "/api/threads", {"title": f"Plans {s.word['one']}", "message": f"the {s.word['one']} figures"}))[1]["id"]
        s.t2 = (await s.b["bob"].change("POST", "/api/threads", {"title": f"Other {s.word['two']}", "message": f"the {s.word['two']} figures"}))[1]["id"]
        await s.b["bob"].change("POST", "/api/memory", {"kind": "note", "scope": "global", "title": f"Note {s.word['memory']}", "content": s.word["memory"]})
        s.team = (await s.b["ann"].change("POST", "/api/namespaces", {"name": "Team"}))[1]["id"]
        await s.b["ann"].change("PUT", f"/api/namespaces/{s.team}/members/{s.ids['rita']}")
        await s.b["ann"].change("POST", "/api/threads", {"namespace_id": s.team, "title": f"Team {s.word['team']}"})
        s.sink = await stack.enter_async_context(Collector())
        s.smtp = FakeSMTP()
        threading.Thread(target=s.smtp.serve_forever, daemon=True).start()
        stack.callback(s.smtp.server_close)
        stack.callback(s.smtp.shutdown)
        sender = mail.Mailer("127.0.0.1", "wardroom@example.org", s.smtp.server_address[1], "none") if mailer else None
        s.unlock, s.app, ring = beside(cfg, tmp_path / "unlock", s.sink.url, sender, s.clock)
        s.u = {n: await handed_over(b, s.app) for n, b in s.b.items()}
        try:
            yield s
        finally:
            s.unlock.close()
            ring.release()
            await s.core.stoa.close()
            s.core.db.seal.ring.release()


async def opened(s: Setup, what: dict) -> tuple[str, str]:
    """A request by root, approved by rita, and root's view of it: (request id, view token)."""
    status, asked = await s.act("root", {"act": "request", **what})
    assert status == 200 and asked["status"] == "waiting", asked
    status, done = await s.act("rita", {"act": "approve", "request": asked["id"]})
    assert status == 200 and done["status"] == "open", done
    status, view = await s.act("root", {"act": "view", "request": asked["id"]})
    assert status == 200, view
    return asked["id"], view["view"]


# ------------------------------------------------------------------ the whole way
@sync
async def test_two_signatures_then_exactly_the_thread_then_nothing_and_everybody_told(tmp_path):
    async with setup(tmp_path) as s:
        status, _, page = await UnlockBrowser(s.app).ask("GET", "/unlock/")
        assert status == 200 and "/unlock/page.js" in page and (await UnlockBrowser(s.app).ask("GET", "/unlock/page.js"))[0] == 200
        assert (await UnlockBrowser(s.app, s.u["root"].cookies).ask("POST", "/unlock/api/keys/begin", headers={"origin": "https://evil.example"}))[0] == 403
        assert (await s.u["ann"].get("/unlock/api/me"))[0] == 403                     # members have nothing to do here
        assert (await UnlockBrowser(s.app).get("/unlock/api/me"))[0] == 403            # nor has anybody without a session
        for name in ("root", "rita"):
            assert (await s.register(name))[0] == 200
        assert (await s.act("root", {"act": "request", "thread_id": s.t1, "minutes": 10, "reason": "A complaint about this thread"}))[1]["error"].startswith("Access lasts")
        status, asked = await s.act("root", {"act": "request", "thread_id": s.t1, "minutes": 30, "reason": "A complaint about this thread"})
        assert status == 200 and asked["status"] == "waiting"
        status, said = await s.act("root", {"act": "approve", "request": asked["id"]})
        assert status == 400 and "another administrator" in said["error"]
        assert await s.notices("bob") == [] and s.mails_to("bob@example.com") == []    # nothing is open, and nothing said yet
        status, done = await s.act("rita", {"act": "approve", "request": asked["id"]})
        assert status == 200 and done["status"] == "open" and done["approved_by"]["name"] == "Rita"
        assert [e["what"] for e in s.log()] == ["security key added", "security key added", "unlock asked", "access opened"]
        # Bob is told, in Wardroom and by mail, with both names. Ann is in none of it.
        told = await s.notices("bob")
        assert len(told) == 1 and told[0]["kind"] == "open" and told[0]["by"]["name"] == "Root" and told[0]["approved_by"]["name"] == "Rita"
        assert told[0]["mail"] == {"open": "sent"} and told[0]["scope"] == {"namespace": s.ids["bob"], "thread": s.t1}
        assert any(i["kind"] == "access_open" and "Root (root@example.com), approved by Rita (rita@example.com)" in i["detail"] for i in (await s.b["bob"].get("/api/attention"))[1]["items"])
        assert await s.notices("ann") == [] and len(s.mails_to("bob@example.com")) == 1 and not s.mails_to("ann@example.com")
        # Only root, and only with one more signature, reads; and only that thread.
        assert (await s.act("rita", {"act": "view", "request": asked["id"]}))[0] == 400
        status, view = await s.act("root", {"act": "view", "request": asked["id"]})
        token = view["view"]
        assert (await s.read("root", "nonsense", "kinds"))[0] == 403 and (await s.read("rita", token, "kinds"))[0] == 403
        kinds = (await s.read("root", token, "kinds"))[1]["kinds"]
        assert "memory" not in kinds and "threads" in kinds
        threads = (await s.read("root", token, "rows", kind="threads"))[1]["rows"]
        assert [t["id"] for t in threads] == [s.t1] and s.word["one"] in threads[0]["title"]
        messages = (await s.read("root", token, "rows", kind="messages", thread_id=s.t1))[1]["rows"]
        assert messages and all(m["thread_id"] == s.t1 for m in messages)
        assert (await s.read("root", token, "rows", kind="messages", thread_id=s.t2))[1]["rows"] == []
        assert (await s.read("root", token, "rows", kind="memory"))[0] == 400
        assert (await s.read("root", token, "search", q=s.word["two"]))[1]["rows"] == []
        assert [r["record"] for r in (await s.read("root", token, "search", q=s.word["one"]))[1]["rows"]]
        assert (await s.read("root", token, "export"))[0] == 403                        # not asked for
        read = [tuple(r) for e in s.log() if e["what"] == "records read" for r in e["records"]]
        assert ("threads", s.t1) in read and {("messages", m["id"]) for m in messages} <= set(read)
        # Time is up: nothing more, and Bob learns what was read.
        s.clock.t += 31 * 60
        assert (await s.read("root", token, "rows", kind="threads"))[0] == 403
        await s.unlock.tick()
        assert s.log()[-1]["what"] == "access ended" and {tuple(r) for r in s.log()[-1]["records"]} == set(read)
        told = (await s.notices("bob"))[0]
        assert told["kind"] == "ended" and {(o["table"], o["id"]) for o in told["opened"]} == set(read) and told["mail"] == {"open": "sent", "ended": "sent"}
        assert all(o["title"] == f"Plans {s.word['one']}" for o in told["opened"])
        assert "What was opened" in s.mails_to("bob@example.com")[-1] and s.word["one"] not in s.mails_to("bob@example.com")[-1]     # titles stay out of mail
        assert (await s.act("root", {"act": "view", "request": asked["id"]}))[1]["error"] == "This access is not open."
        assert s.unlock.store.broken_link() is None and not s.unlock.store.unrecorded()


@sync
async def test_nothing_opens_or_is_shown_unless_the_log_confirms_it(tmp_path):
    async with setup(tmp_path) as s:
        for name in ("root", "rita"):
            await s.register(name)
        s.sink.mode = "down"
        status, said = await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"})
        assert status == 503 and "did not confirm" in said["error"] and s.unlock.store.val("SELECT COUNT(*) FROM requests WHERE status != 'failed'") == 0
        s.sink.mode = "ok"
        status, asked = await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"})
        assert status == 200
        assert [e["what"] for e in s.log()][-2:] == ["unlock asked", "unlock asked"]          # the one that was refused went first, in order
        assert [g["seq"] for g in s.sink.got] == sorted(g["seq"] for g in s.sink.got)
        s.sink.mode = "anything"                                                           # a proxy that says yes to all is not the log
        status, said = await s.act("rita", {"act": "approve", "request": asked["id"]})
        assert status == 503 and s.unlock.store.val("SELECT status FROM requests WHERE status != 'failed'") == "waiting" and await s.notices("bob") == []
        s.sink.mode = "ok"
        status, done = await s.act("rita", {"act": "approve", "request": asked["id"]})
        assert status == 200 and done["status"] == "open"
        token = (await s.act("root", {"act": "view", "request": asked["id"]}))[1]["view"]
        s.sink.mode = "down"
        status, said = await s.read("root", token, "rows", kind="threads")
        assert status == 503 and "rows" not in said and s.unlock.store.val("SELECT COUNT(*) FROM reads") == 0
        s.sink.mode = "ok"
        rows = (await s.read("root", token, "rows", kind="memory"))[1]["rows"]
        assert [r["title"] for r in rows] == [f"Note {s.word['memory']}"]               # a namespace includes its memory
        s.sink.mode = "down"
        assert (await s.u["root"].change("POST", f"/unlock/api/requests/{asked['id']}/end"))[1]["status"] == "ended"     # ending needs no log
        s.sink.mode = "ok"
        await s.unlock.tick()
        assert s.log()[-1]["what"] == "access ended" and not s.unlock.store.unrecorded()


@sync
async def test_who_may_approve_how_long_and_what_a_signature_stands_for(tmp_path):
    async with setup(tmp_path) as s:
        for name in ("root", "rita", ):
            await s.register(name)
        # Rita is in the team: she may not approve reading it.
        asked = (await s.act("root", {"act": "request", "namespace_id": s.team, "reason": "A question from the legal team"}))[1]
        assert "member of that namespace" in (await s.act("rita", {"act": "approve", "request": asked["id"]}))[1]["error"]
        # No "everyone", no unknown thread, nothing past eight hours.
        for what, said in (({}, "Choose one namespace"), ({"thread_id": "th_nothing"}, "no such thread"), ({"namespace_id": s.ids["bob"], "minutes": 481}, "Access lasts")):
            assert said in (await s.act("root", {"act": "request", "reason": "A reason long enough", **what}))[1]["error"]
        # A signature is for the act it was made over, once, and by a key of the person signing.
        asked = (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"}))[1]
        status, draft = await s.u["rita"].change("POST", "/unlock/api/drafts", {"act": "approve", "request": asked["id"]})
        other = (await s.u["rita"].change("POST", "/unlock/api/drafts", {"act": "approve", "request": asked["id"]}))[1]
        wrong = s.keys["rita"].get(other["sign"])
        assert "something else" in (await s.u["rita"].change("POST", "/unlock/api/sign", {"draft": draft["draft"], "signature": wrong}))[1]["error"]
        roots = s.keys["root"].get(draft["sign"])
        assert "not registered to you" in (await s.u["rita"].change("POST", "/unlock/api/sign", {"draft": draft["draft"], "signature": roots}))[1]["error"]
        assert (await s.act("rita", {"act": "approve", "request": asked["id"]}, key=key()))[1]["error"] == "That security key is not registered to you here."
        # An approval not given within 24 hours lapses.
        rita = s.unlock.who(s.u["rita"].cookies["__Host-wardroom-unlock"])
        s.clock.t += 24 * 3600 + 1
        with pytest.raises(LookupError):
            s.unlock._request("un_none")
        assert s.unlock._request(asked["id"])["status"] == "waiting"
        with pytest.raises(service.Refused, match="approved already|lapsed"):
            s.unlock.prepare(rita, {"act": "approve", "request": asked["id"]})
        assert s.unlock._request(asked["id"])["status"] == "lapsed"


@sync
async def test_an_emergency_alerts_every_administrator_and_waits_for_review(tmp_path):
    async with setup(tmp_path) as s:
        for name in ("root", "rita"):
            await s.register(name)
        assert "up to 60 minutes" in (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "emergency": True, "minutes": 90, "reason": "Account taken over, acting now"}))[1]["error"]
        assert "cannot be delayed" in (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "emergency": True, "reason": "Account taken over, acting now",
                                                            "hold": {"case": "C-1", "days": 5}}))[1]["error"]
        status, done = await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "emergency": True, "minutes": 20, "reason": "Account taken over, acting now"})
        assert status == 200 and done["status"] == "open" and done["approved_by"] is None
        assert [e["what"] for e in s.log()][-2:] == ["emergency unlock asked", "emergency access opened"]
        alarm = "An emergency unlock"
        assert len(s.mails_to("root@example.com", alarm)) == len(s.mails_to("rita@example.com", alarm)) == len(s.mails_to("sam@example.com", alarm)) == 1
        assert len(s.mails_to("bob@example.com")) == 1
        alert = [i for i in (await s.b["rita"].get("/api/attention"))[1]["items"] if i["kind"] == "emergency_review"]
        assert len(alert) == 1 and "Root (root@example.com) opened content alone" in alert[0]["detail"]
        assert [i for i in (await s.b["bob"].get("/api/attention"))[1]["items"] if i["kind"] == "access_open"][0]["detail"].startswith("Root (root@example.com), alone, in an emergency")
        assert not [i for i in (await s.b["bob"].get("/api/attention"))[1]["items"] if i["kind"] == "emergency_review"]       # for administrators
        again = await s.act("root", {"act": "request", "namespace_id": s.team, "emergency": True, "reason": "Another one, right away"})
        assert again[0] == 400 and "has not been reviewed" in again[1]["error"]
        assert "another administrator" in (await s.act("root", {"act": "review", "request": done["id"], "note": "fine"}))[1]["error"]
        status, reviewed = await s.act("rita", {"act": "review", "request": done["id"], "note": "Checked with security: the account was taken over."})
        assert status == 200 and reviewed["reviewed"]["by"]["name"] == "Rita"
        assert not [i for i in (await s.b["rita"].get("/api/attention"))[1]["items"] if i["kind"] == "emergency_review"]
        assert (await s.act("root", {"act": "request", "namespace_id": s.team, "emergency": True, "reason": "Another one, right away"}))[0] == 200


@sync
async def test_a_legal_hold_delays_the_notice_with_its_own_approval_and_the_log_shows_it(tmp_path):
    async with setup(tmp_path) as s:
        for name in ("root", "rita"):
            await s.register(name)
        assert "1 to 90 days" in (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Court order in case C-7", "hold": {"case": "C-7", "days": 91}}))[1]["error"]
        asked = (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "minutes": 15, "reason": "Court order in case C-7", "hold": {"case": "C-7", "days": 30}}))[1]
        done = (await s.act("rita", {"act": "approve", "request": asked["id"]}))[1]
        assert done["status"] == "waiting"                                                # the delay has its own approval
        done = (await s.act("rita", {"act": "approve-hold", "request": asked["id"]}))[1]
        assert done["status"] == "open" and done["held"]["case"] == "C-7"
        assert await s.notices("bob") == [] and not s.mails_to("bob@example.com")
        assert "delayed until" in s.log()[-1]["notice"] and "C-7" in s.log()[-1]["notice"]
        # Renewed the same way: asked by one, approved by another.
        await s.act("root", {"act": "renew", "request": asked["id"], "case": "C-7", "days": 20})
        assert "another administrator" in (await s.act("root", {"act": "approve-renewal", "request": asked["id"]}))[1]["error"]
        renewed = (await s.act("rita", {"act": "approve-renewal", "request": asked["id"]}))[1]
        assert s.log()[-1]["what"] == "delay of the notice renewed" and renewed["held"]["until"] > done["held"]["until"]
        s.clock.t += 16 * 60
        await s.unlock.tick()
        assert await s.notices("bob") == []                                               # ended, still held
        s.clock.t += 51 * 86_400
        await s.unlock.tick()
        told = await s.notices("bob")
        assert len(told) == 1 and told[0]["kind"] == "ended" and told[0]["held"]["case"] == "C-7" and len(s.mails_to("bob@example.com")) == 1
        assert s.log()[-1]["what"] == "delayed notice given"


@sync
async def test_mail_that_could_not_be_sent_is_said_in_wardroom(tmp_path):
    async with setup(tmp_path, mailer=False) as s:
        for name in ("root", "rita"):
            await s.register(name)
        await opened(s, {"namespace_id": s.ids["bob"], "reason": "Looking into a leak report"})
        item = [i for i in (await s.b["bob"].get("/api/attention"))[1]["items"] if i["kind"] == "access_open"][0]
        assert item["detail"].endswith("No email was sent: this install has no mail settings.")


@sync
async def test_a_key_outside_the_scope_is_never_used_whatever_the_query(tmp_path):
    """The views keep a query to the scope; this is the layer under them. Asked for a value of another thread, or of the namespace's own
    memory when one thread was approved, the view refuses before any key is unwrapped for it."""
    from wardroom.unlock.view import OutOfScope, ScopedView
    async with setup(tmp_path) as s:
        ring = s.unlock.ring
        await ring.open_personal(s.ids["bob"])
        view = ScopedView(s.core.cfg.db_path, ring, s.ids["bob"], s.t1)
        try:
            ask = "SELECT ul_open('{t}', '{c}', {c}, id) FROM main.{t} WHERE {w}"
            assert view.conn.execute(ask.format(t="messages", c="content", w="thread_id=?"), (s.t1,)).fetchall()
            for table, column, where, value in (("messages", "content", "thread_id=?", s.t2), ("threads", "title", "id=?", s.t2),
                                                ("memory", "title", "namespace_id=?", s.ids["bob"]), ("threads", "title", "namespace_id=?", s.team)):
                with pytest.raises(Exception):
                    view.conn.execute(ask.format(t=table, c=column, w=where), (value,)).fetchall()
                assert isinstance(view._failure, OutOfScope), (table, value)
                view._failure = None
            assert view.conn.execute("SELECT COUNT(*) FROM own_keys").fetchone()[0] == 0 and view.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
            assert view.conn.execute("SELECT COUNT(*) FROM user_settings").fetchone()[0] == 0 and view.conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0
            with pytest.raises(Exception, match="readonly|read-only|query_only|attempt to write"):
                view.conn.execute("DELETE FROM main.messages")
        finally:
            view.close()
