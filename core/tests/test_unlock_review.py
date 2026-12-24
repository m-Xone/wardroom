"""Supervised access against what a review found: people put out of the way, keys taken on a session alone, two things at the same
moment, a renewal replaced under an approval, searches without trace, the main origin, names that change, and stops half-way."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.unlock import service, view as view_module  # noqa: E402
from wardroom.unlock.store import Store  # noqa: E402

from helpers_oidc import sync  # noqa: E402
from test_shared import Browser  # noqa: E402
from test_unlock import UNLOCK, UnlockBrowser, begin, beside, key, opened, setup  # noqa: E402

pytestmark = pytest.mark.sqlite_only          # a database on a server cannot be encrypted yet

WEB = Path(__file__).resolve().parents[2] / "web" / "js"


async def disable(s, who: str, name: str, status: str = "disabled"):
    status_code, answer = await s.b[who].change("PATCH", f"/api/people/{s.ids[name]}", {"status": status})
    assert status_code == 200, answer


async def two_keys(s):
    for name in ("root", "rita"):
        assert (await s.register(name))[1]["state"] == "active"


# ------------------------------------------------------------------ 1. people disabled to keep them from hearing of it
@sync
async def test_people_put_out_of_the_way_are_told_and_an_emergency_is_refused(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        await disable(s, "root", "bob")
        await disable(s, "root", "sam")
        said = (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "emergency": True, "reason": "Emergency, servers on fire"}))[1]["error"]
        assert "Bob, Sam were disabled in the last 14 days" in said and "approves" in said
        asked = (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"}))[1]
        status, draft = await s.u["rita"].change("POST", "/unlock/api/drafts", {"act": "approve", "request": asked["id"]})
        assert [p["name"] for p in draft["act"]["disabled_lately"]] == ["Bob", "Sam"]                  # what Rita signs for
        await disable(s, "root", "ann")                                    # not concerned: neither a member nor an administrator
        done = await s.u["rita"].change("POST", "/unlock/api/sign", {"draft": draft["draft"], "signature": s.keys["rita"].get(draft["sign"])})
        assert done[1]["status"] == "open"
        assert len(s.mails_to("bob@example.com")) == 1                     # told, though disabled
        told = [e for e in s.log(everything=True) if e["what"] == "people told"][-1]
        assert {(p["id"], p["status"], p["outcome"]) for p in told["by_mail"]} == {(s.ids["bob"], "disabled", "sent")}
        assert [e for e in s.log() if e["what"] == "access opened"][-1]["notice"] == "to be given now"


@sync
async def test_an_approval_does_not_cover_somebody_disabled_after_it_was_prepared(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        asked = (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"}))[1]
        status, draft = await s.u["rita"].change("POST", "/unlock/api/drafts", {"act": "approve", "request": asked["id"]})
        await disable(s, "root", "sam")
        status, said = await s.u["rita"].change("POST", "/unlock/api/sign", {"draft": draft["draft"], "signature": s.keys["rita"].get(draft["sign"])})
        assert status == 400 and "disabled or enabled since this was prepared" in said["error"] and s.unlock._request(asked["id"])["status"] == "waiting"


@sync
async def test_a_disabled_administrator_is_alerted_of_an_emergency(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        s.core.db.run("UPDATE users SET status='disabled', disabled_at='2000-01-01T00:00:00.000Z' WHERE id=?", s.ids["sam"])     # long ago
        assert (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "emergency": True, "reason": "Emergency, servers on fire"}))[0] == 200
        assert len(s.mails_to("sam@example.com", "An emergency unlock")) == 1


# ------------------------------------------------------------------ 2. keys taken on a session alone
@sync
async def test_a_new_key_signs_nothing_until_another_administrator_vouches_and_everybody_is_told(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)                                                  # the first two, at set-up
        assert len(s.mails_to("sam@example.com", "A security key was registered")) == 2
        status, made = await s.register("sam")
        assert made["state"] == "pending"
        assert "have it vouched for" in (await s.act("sam", {"act": "request", "namespace_id": s.ids["bob"], "reason": "A reason long enough"}))[1]["error"]
        items = (await s.b["rita"].get("/api/attention"))[1]["items"]
        assert any(i["kind"] == "security_key" and "Sam (sam@example.com) registered" in i["title"] for i in items)
        assert len(s.mails_to("rita@example.com", "A security key was registered")) == 3
        # The voucher signs over that very key.
        status, draft = await s.u["root"].change("POST", "/unlock/api/drafts", {"act": "vouch-key", "credential": made["credential_id"]})
        der = s.unlock.store.val("SELECT public_key FROM keys WHERE credential_id=?", made["credential_id"])
        assert draft["act"]["key"] == hashlib.sha256(der).hexdigest() and draft["act"]["for"]["email"] == "sam@example.com"
        assert (await s.u["root"].change("POST", "/unlock/api/sign", {"draft": draft["draft"], "signature": s.keys["root"].get(draft["sign"])}))[1]["state"] == "pending"
        assert (await s.act("rita", {"act": "vouch-key", "credential": made["credential_id"]}))[1]["state"] == "active"     # a first key: two administrators
        assert "signs from" in (await s.act("sam", {"act": "request", "namespace_id": s.ids["bob"], "reason": "A reason long enough"}))[1]["error"]   # 72 hours on
        # A further key of one's own, vouched for by one's own; the same public key cannot go to another account.
        extra = key()
        assert (await s.register("sam", extra))[1]["state"] == "pending"
        assert "registered already" in (await s.register("root", extra))[1]["error"]
        # Forgotten keys: everybody told, and the next key waits again although set-up is long over.
        assert await s.unlock.forget_keys(s.ids["root"], "lost on a train") == 1
        assert len(s.mails_to("rita@example.com", "Security keys were forgotten")) == 1
        assert (await s.register("root", key()))[1]["state"] == "pending"
        assert "have it vouched for" in (await s.u["root"].change("POST", "/unlock/api/drafts", {"act": "request", "namespace_id": s.ids["bob"], "reason": "x" * 12}))[1]["error"]


# ------------------------------------------------------------------ 3. two emergencies at the same moment
@sync
async def test_two_emergencies_signed_at_the_same_moment_open_one(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        what = {"act": "request", "namespace_id": s.ids["bob"], "reason": "Emergency, servers on fire", "emergency": True}
        d1 = (await s.u["root"].change("POST", "/unlock/api/drafts", what))[1]
        d2 = (await s.u["root"].change("POST", "/unlock/api/drafts", what))[1]
        sig1, sig2 = s.keys["root"].get(d1["sign"]), s.keys["root"].get(d2["sign"])
        r = await asyncio.gather(s.u["root"].change("POST", "/unlock/api/sign", {"draft": d1["draft"], "signature": sig1}),
                                 s.u["root"].change("POST", "/unlock/api/sign", {"draft": d2["draft"], "signature": sig2}))
        assert sorted(status for status, _ in r) == [200, 400] and "has not been reviewed" in [b for st, b in r if st == 400][0]["error"]
        assert s.unlock.store.val("SELECT COUNT(*) FROM requests WHERE emergency=1 AND status='open'") == 1


# ------------------------------------------------------------------ 4. a renewal replaced under an approval
@sync
async def test_an_approval_of_a_renewal_is_of_that_renewal(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        asked = (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Court order in case C-1", "hold": {"case": "C-1", "days": 10}}))[1]
        await s.act("rita", {"act": "approve", "request": asked["id"]})
        await s.act("rita", {"act": "approve-hold", "request": asked["id"]})
        await s.act("root", {"act": "renew", "request": asked["id"], "case": "C-1", "days": 5})
        draft = (await s.u["rita"].change("POST", "/unlock/api/drafts", {"act": "approve-renewal", "request": asked["id"]}))[1]
        assert {k: draft["act"]["renewal"][k] for k in ("case", "days")} == {"case": "C-1", "days": 5}
        await s.act("root", {"act": "renew", "request": asked["id"], "case": "OTHER", "days": 90})
        status, said = await s.u["rita"].change("POST", "/unlock/api/sign", {"draft": draft["draft"], "signature": s.keys["rita"].get(draft["sign"])})
        assert status == 400 and "replaced" in said["error"] and s.unlock._request(asked["id"])["hold_case"] == "C-1"


# ------------------------------------------------------------------ 5. searches that find nothing
@sync
async def test_every_search_is_on_record_before_it_runs_and_counted_in_the_notice(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        rid, token = await opened(s, {"namespace_id": s.ids["bob"], "minutes": 15, "reason": "Looking into a leak report"})
        for q in ("salary", "pregnant", "resign"):
            assert (await s.read("root", token, "search", q=q))[1]["rows"] == []
        assert [e["query"] for e in s.log() if e["what"] == "search"] == ["salary", "pregnant", "resign"]
        s.sink.mode = "down"
        assert (await s.read("root", token, "search", q="anything"))[0] == 503            # not run unless on record
        s.sink.mode = "ok"
        s.clock.t += 16 * 60
        await s.unlock.tick()
        told = [n for n in await s.notices("bob")][0]
        assert told["searches"] == 3 and "and 3 searches" in s.mails_to("bob@example.com")[-1]


# ------------------------------------------------------------------ 6. an origin of its own
@sync
async def test_the_unlock_service_is_not_reachable_from_the_main_origin(tmp_path):
    async with setup(tmp_path) as s:
        assert (await Browser(s.app, s.u["root"].cookies).get("/unlock/api/me"))[0] == 403            # Wardroom's host is refused
        assert (await UnlockBrowser(s.app, s.b["root"].cookies).get("/unlock/api/me"))[0] == 403      # and Wardroom's cookie means nothing here
        misplaced = key()
        misplaced.rp_id, misplaced.origin = "wardroom.example", "https://wardroom.example"            # a signature a main page could get
        assert re.search("another (page|site)", (await s.register("root", misplaced))[1]["error"])
        u = UnlockBrowser(s.app)
        _, path = await begin(s.b["root"], u)
        assert (await u.ask("GET", path))[0] == 303
        assert (await u.ask("GET", path))[0] == 403                                                  # once only
        assert (await begin(s.b["ann"], UnlockBrowser(s.app)))[0] == 403                             # members are not handed over
        s.clock.t += 120
        u = UnlockBrowser(s.app)
        _, path = await begin(s.b["root"], u)
        assert (await u.ask("GET", path))[0] == 403                                                  # a minute at most (by the ticket's own time)


# ------------------------------------------------------------------ 7. names as they were
@sync
async def test_names_are_those_of_the_moment_of_signing_with_the_address(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        await opened(s, {"namespace_id": s.ids["bob"], "reason": "Looking into a leak report"})
        s.core.db.run("UPDATE users SET name='Bob' WHERE id=?", s.ids["root"])                       # an administrator takes another's name
        s.clock.t += 61 * 60
        await s.unlock.tick()
        told = (await s.notices("bob"))[0]
        assert told["by"] == {"id": s.ids["root"], "name": "Root", "email": "root@example.com"} and told["approved_by"]["email"] == "rita@example.com"


# ------------------------------------------------------------------ 8. smaller things
class ZeroKey:
    """A key whose counter stays at 0, as many do."""
    def __init__(self, inner):
        self.inner = inner

    def get(self, options, **kw):
        self.inner.count = -1
        return self.inner.get(options, **kw)


@sync
async def test_the_same_signature_sent_twice_at_once_is_carried_out_once(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        asked = (await s.act("rita", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"}))[1]
        draft = (await s.u["root"].change("POST", "/unlock/api/drafts", {"act": "approve", "request": asked["id"]}))[1]
        signature = ZeroKey(s.keys["root"]).get(draft["sign"])
        r = await asyncio.gather(*[s.u["root"].change("POST", "/unlock/api/sign", {"draft": draft["draft"], "signature": signature}) for _ in range(2)])
        assert sorted(st for st, _ in r) == [200, 400]
        assert [e["what"] for e in s.log()].count("access opened") == 1 and len(s.mails_to("bob@example.com")) == 1


@sync
async def test_rows_come_in_pages_that_say_there_is_more(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "PAGE", 1)
    async with setup(tmp_path) as s:
        await two_keys(s)
        _, token = await opened(s, {"namespace_id": s.ids["bob"], "reason": "Looking into a leak report"})
        first = (await s.read("root", token, "rows", kind="threads"))[1]
        second = (await s.read("root", token, "rows", kind="threads", offset=1))[1]
        assert first["more"] and not second["more"] and {first["rows"][0]["id"], second["rows"][0]["id"]} == {s.t1, s.t2}


@sync
async def test_what_the_service_may_write_in_the_main_database_is_the_notices(tmp_path):
    async with setup(tmp_path) as s:
        conn = s.unlock._notices_conn()
        try:
            for sql in ("DELETE FROM messages", "UPDATE users SET role='admin'", "INSERT INTO members (user_id, namespace_id, role, added_at) VALUES ('x','y','member','z')",
                        "DROP TABLE access_notices", "DELETE FROM access_notices"):
                with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
                    conn.execute(sql)
            conn.execute("SELECT COUNT(*) FROM access_notices").fetchone()
        finally:
            conn.close()


@sync
async def test_a_notice_is_withdrawn_when_opening_fails_after_it_was_written(tmp_path, monkeypatch):
    async with setup(tmp_path) as s:
        await two_keys(s)
        real = service.Unlock._write_notice

        async def fails_for_admins(self, req, audience, moment=""):
            if audience == service.ADMINS:
                raise sqlite3.OperationalError("database is locked")
            return await real(self, req, audience, moment)
        monkeypatch.setattr(service.Unlock, "_write_notice", fails_for_admins)
        status, _ = await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "emergency": True, "reason": "Emergency, servers on fire"})
        assert status == 400 and s.unlock.store.val("SELECT status FROM requests") == "waiting"
        assert [n["kind"] for n in await s.notices("bob")] == ["not opened"]
        assert not [i for i in (await s.b["bob"].get("/api/attention"))[1]["items"] if i["kind"].startswith("access")]


class Stop(BaseException):
    """The process stops here, as with a power cut: nothing that catches Exception runs."""


@sync
async def test_a_stop_in_the_middle_of_opening_leaves_no_false_notice(tmp_path, monkeypatch):
    async with setup(tmp_path) as s:
        await two_keys(s)
        asked = (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"}))[1]
        real = Store.run

        def stops(self, sql, *params):
            if sql.startswith("UPDATE requests SET status='open'"):
                raise Stop()
            return real(self, sql, *params)
        monkeypatch.setattr(Store, "run", stops)
        with pytest.raises(Stop):
            await s.unlock.sign(s.unlock.who(s.u["rita"].cookies["__Host-wardroom-unlock"]),
                                *(lambda d: (d["draft"], s.keys["rita"].get(d["sign"])))(s.unlock.prepare(s.unlock.who(s.u["rita"].cookies["__Host-wardroom-unlock"]),
                                                                                                         {"act": "approve", "request": asked["id"]})))
        monkeypatch.setattr(Store, "run", real)
        assert [n["kind"] for n in await s.notices("bob")] == ["open"]                # what a stop at that moment leaves behind
        again, _, ring = beside(s.cfg, tmp_path / "unlock", s.sink.url, None, s.clock)               # the service starts again
        try:
            assert [n["kind"] for n in await s.notices("bob")] == ["not opened"] and again._request(asked["id"])["status"] == "waiting"
        finally:
            again.close()
            ring.release()


@sync
async def test_keys_leave_memory_and_the_case_stays_out_of_mail(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        asked = (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "minutes": 15, "reason": "Court order in case C-9", "hold": {"case": "CASE-SECRET-9", "days": 1}}))[1]
        await s.act("rita", {"act": "approve", "request": asked["id"]})
        await s.act("rita", {"act": "approve-hold", "request": asked["id"]})
        token = (await s.act("root", {"act": "view", "request": asked["id"]}))[1]["view"]
        await s.read("root", token, "rows", kind="threads")
        assert any(not e.dead for e in s.unlock.ring._users.get(s.ids["bob"], []))
        s.clock.t += 2 * 86_400
        await s.unlock.tick()
        assert not any(not e.dead for e in s.unlock.ring._users.get(s.ids["bob"], []))
        mails = s.mails_to("bob@example.com")
        assert len(mails) == 1 and "CASE-SECRET-9" not in mails[0] and "legal case" in mails[0]


# ------------------------------------------------------------------ 9. what administrators write, members read
def test_text_from_administrators_is_never_put_into_a_page_as_markup():
    for name in ("pages/settings/supervised.js", "lib/attention.js", "unlock-page.js"):
        text = (WEB / name).read_text(encoding="utf-8")
        assert not re.search(r"innerHTML|dangerouslySetInnerHTML|Markdown|insertAdjacentHTML|document\.write", text), name
