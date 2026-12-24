"""Supervised access against the second review: one person behind two accounts, a hand-over sent to somebody else, the 14 days,
no keys left at all, and mail after a stop."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.unlock import service  # noqa: E402

from helpers_oidc import sync  # noqa: E402
from test_unlock import UnlockBrowser, begin, beside, key, setup  # noqa: E402
from test_unlock_review import Stop, disable, two_keys  # noqa: E402

pytestmark = pytest.mark.sqlite_only          # a database on a server cannot be encrypted yet


def me(s, name: str) -> dict:
    """Who somebody is to the service itself, for steps days later, when a session of the page would have ended."""
    u = s.core.db.one("SELECT id, name, email, role FROM users WHERE id=?", s.ids[name])
    return {**u, "email": u["email"] or ""}


async def act(s, name: str, what: dict, k=None) -> dict:
    draft = s.unlock.prepare(me(s, name), what)
    return await s.unlock.sign(me(s, name), draft["draft"], (k or s.keys[name]).get(draft["sign"]))


async def reg(s, name: str, k) -> dict:
    begun = s.unlock.begin_key(me(s, name), "another key")
    return await s.unlock.finish_key(me(s, name), begun["draft"], k.create(begun["create"]))


# ------------------------------------------------------------------ 1. two accounts, one person
@sync
async def test_a_vouched_key_waits_72_hours_and_signs_nothing_with_whoever_vouched(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        made = (await s.register("sam"))[1]                                # an account of root's, say
        await act(s, "root", {"act": "vouch-key", "credential": made["credential_id"]})
        await act(s, "rita", {"act": "vouch-key", "credential": made["credential_id"]})
        with pytest.raises(service.Refused, match="signs from"):
            await act(s, "sam", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"})
        s.clock.t += 72 * 3600 + 1
        asked = await act(s, "root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"})
        with pytest.raises(service.Refused, match="vouched for the other's"):
            await act(s, "sam", {"act": "approve", "request": asked["id"]})
        # and the other way round: a request signed with a key that the approver vouched for
        asked = await act(s, "sam", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"})
        with pytest.raises(service.Refused, match="vouched for the other's"):
            await act(s, "root", {"act": "approve", "request": asked["id"]})
        with pytest.raises(service.Refused, match="vouched for the other's"):        # rita vouched too: with three administrators, sam pairs with nobody
            await act(s, "rita", {"act": "approve", "request": asked["id"]})


# ------------------------------------------------------------------ 2. the hand-over is the browser's that began it
@sync
async def test_a_hand_over_link_does_not_sign_another_browser_in_and_signing_out_of_wardroom_ends_it(tmp_path):
    async with setup(tmp_path) as s:
        mine = UnlockBrowser(s.app)
        _, back = await begin(s.b["root"], mine)
        colleague = UnlockBrowser(s.app)                                    # Rita's browser, sent root's link
        status, _, text = await colleague.ask("GET", back)
        assert status == 403 and "another browser" in text and (await colleague.get("/unlock/api/me"))[0] == 403
        assert (await mine.ask("GET", back))[0] == 303 and (await mine.get("/unlock/api/me"))[1]["user"]["name"] == "Root"
        assert (await s.u["root"].get("/unlock/api/me"))[0] == 200
        await s.b["root"].change("POST", "/auth/sign-out")
        assert (await s.u["root"].get("/unlock/api/me"))[0] == 403 and (await mine.get("/unlock/api/me"))[0] == 403


# ------------------------------------------------------------------ 3. the 14 days
@sync
async def test_only_members_and_administrators_the_requester_disabled_block_an_emergency_and_a_second_signature_lifts_it(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        await disable(s, "rita", "sam")                                    # off-boarded by somebody else
        what = {"act": "request", "namespace_id": s.team, "emergency": True, "reason": "Emergency, servers on fire"}
        assert (await s.act("root", what))[0] == 200
        await act(s, "rita", {"act": "review", "request": s.unlock.store.val("SELECT id FROM requests"), "note": "Checked: the servers were on fire."})
        await disable(s, "rita", "sam", "active")
        await disable(s, "root", "sam")                                    # by the one who asks
        assert "Sam was disabled" in (await s.act("root", what))[1]["error"]
        await act(s, "root", {"act": "lift-block", "namespace_id": s.team, "people": [s.ids["sam"]]})       # by oneself it counts for nothing
        assert "Sam was disabled" in (await s.act("root", what))[1]["error"]
        await act(s, "rita", {"act": "lift-block", "namespace_id": s.team, "people": [s.ids["sam"]]})
        assert (await s.act("root", what))[0] == 200 and s.log()[-1]["what"] == "emergency access opened"
        assert any(e["what"] == "emergency let go ahead although people were disabled" for e in s.log())


# ------------------------------------------------------------------ 4. no key left at all
@sync
async def test_with_no_key_left_two_named_administrators_set_up_again_and_everybody_is_told(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        with pytest.raises(service.Refused, match="still has a security key"):
            await s.unlock.set_up_again([s.ids["root"], s.ids["rita"]], "every key was lost in a fire")
        for name in ("root", "rita"):
            await s.unlock.forget_keys(s.ids[name], "lost in a fire")
        assert (await s.register("root", key()))[1]["state"] == "pending"
        with pytest.raises(service.Refused, match="two different administrators"):
            await s.unlock.set_up_again([s.ids["root"], s.ids["bob"]], "every key was lost in a fire")
        await s.unlock.set_up_again([s.ids["root"], s.ids["rita"]], "every key was lost in a fire")
        assert len(s.mails_to("sam@example.com", "Security keys in Wardroom's unlock service are being set up again")) == 1
        assert s.log()[-1]["what"] == "set-up opened again"
        assert (await s.register("sam", key()))[1]["state"] == "pending"            # only the two named
        s.keys["root"], s.keys["rita"] = key(), key()
        assert (await s.register("root"))[1]["state"] == "active" and (await s.register("rita"))[1]["state"] == "active"
        assert (await s.register("root", key()))[1]["state"] == "pending"           # and no more than that


# ------------------------------------------------------------------ 5. mail after a stop
@sync
async def test_opening_mail_is_sent_after_a_stop_in_the_middle_of_sending(tmp_path, monkeypatch):
    async with setup(tmp_path) as s:
        await two_keys(s)
        asked = (await s.act("root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"}))[1]
        real = service.Unlock._mail

        async def stops(self, request_id, person, what, subject, text):
            raise Stop()
        monkeypatch.setattr(service.Unlock, "_mail", stops)
        with pytest.raises(Stop):
            await act(s, "rita", {"act": "approve", "request": asked["id"]})
        monkeypatch.setattr(service.Unlock, "_mail", real)
        assert s.unlock._request(asked["id"])["status"] == "open" and not s.mails_to("bob@example.com")
        again, _, ring = beside(s.cfg, tmp_path / "unlock", s.sink.url, s.unlock.mailer, s.clock)      # the service starts again
        try:
            await again.tick()
            await again.tick()
            assert len(s.mails_to("bob@example.com")) == 1                                      # once, not twice
        finally:
            again.close()
            ring.release()


# ------------------------------------------------------------------ the same, through an account's own further keys, and for lifting a block
@sync
async def test_a_chain_through_an_accounts_own_key_still_links_it(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        made = (await s.register("sam"))[1]
        await act(s, "root", {"act": "vouch-key", "credential": made["credential_id"]})
        await act(s, "rita", {"act": "vouch-key", "credential": made["credential_id"]})
        s.clock.t += 72 * 3600 + 1
        further = key()
        made2 = await reg(s, "sam", further)
        await act(s, "sam", {"act": "vouch-key", "credential": made2["credential_id"]})
        s.clock.t += 72 * 3600 + 1
        assert s.unlock.store.val("SELECT vouched_by FROM keys WHERE credential_id=?", made2["credential_id"]) == s.ids["sam"]   # the key itself says only "sam"
        asked = await act(s, "root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"})
        with pytest.raises(service.Refused, match="vouched for the other's"):
            await act(s, "sam", {"act": "approve", "request": asked["id"]}, k=further)
        await s.unlock.forget_keys(s.ids["sam"], "lost")                                             # forgetting keys does not forget the link
        assert s.unlock.linked(s.ids["sam"], s.ids["root"]) and not s.unlock.linked(s.ids["rita"], s.ids["root"])


@sync
async def test_a_block_lifted_by_a_linked_or_disabled_administrator_stays(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        made = (await s.register("sam"))[1]
        await act(s, "root", {"act": "vouch-key", "credential": made["credential_id"]})
        await act(s, "rita", {"act": "vouch-key", "credential": made["credential_id"]})
        s.clock.t += 72 * 3600 + 1
        await disable(s, "root", "ann")
        await s.b["ann"].change("PUT", f"/api/namespaces/{s.team}/members/{s.ids['sam']}")          # (ann is disabled; the team still has her)
        what = {"act": "request", "namespace_id": s.team, "emergency": True, "reason": "Emergency, servers on fire"}
        with pytest.raises(service.Refused, match="Ann was disabled"):
            await act(s, "root", what)
        await act(s, "sam", {"act": "lift-block", "namespace_id": s.team, "people": [s.ids["ann"]]})   # an account root vouched for
        with pytest.raises(service.Refused, match="Ann was disabled"):
            await act(s, "root", what)
        await act(s, "rita", {"act": "lift-block", "namespace_id": s.team, "people": [s.ids["ann"]]})
        s.core.db.run("UPDATE users SET status='disabled' WHERE id=?", s.ids["rita"])                  # the one who lifted it is gone
        with pytest.raises(service.Refused, match="Ann was disabled"):
            await act(s, "root", what)
        s.core.db.run("UPDATE users SET status='active' WHERE id=?", s.ids["rita"])
        assert (await act(s, "root", what))["status"] == "open"                                        # by rita, active and not linked, it counts


@sync
async def test_links_go_through_any_number_of_accounts_and_only_along_vouching(tmp_path):
    async with setup(tmp_path) as s:
        for voucher, account in (("usr_a", "usr_b"), ("usr_b", "usr_c"), ("usr_c", "usr_d"), ("usr_x", "usr_d")):
            s.unlock.store.run("INSERT INTO vouches (voucher_id, account_id, at) VALUES (?, ?, 0)", voucher, account)
        assert s.unlock.linked("usr_a", "usr_d") and s.unlock.linked("usr_d", "usr_a") and s.unlock.linked("usr_x", "usr_d")
        assert not s.unlock.linked("usr_a", "usr_x") and not s.unlock.linked("usr_b", "usr_x")      # two who vouched for the same account are not linked


# ------------------------------------------------------------------ siblings
@sync
async def test_one_administrator_alone_cannot_make_an_account_that_signs(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        made = (await s.register("sam"))[1]                                # root's puppet, say
        assert (await act(s, "root", {"act": "vouch-key", "credential": made["credential_id"]}))["state"] == "pending"
        with pytest.raises(service.Refused, match="vouched for this key already"):
            await act(s, "root", {"act": "vouch-key", "credential": made["credential_id"]})
        s.unlock.store.run("INSERT INTO vouches (voucher_id, account_id, at) VALUES (?, ?, 0)", s.ids["root"], s.ids["rita"])   # were rita root's...
        with pytest.raises(service.Refused, match="linked by vouching"):
            await act(s, "rita", {"act": "vouch-key", "credential": made["credential_id"]})
        assert s.unlock.store.val("SELECT state FROM keys WHERE credential_id=?", made["credential_id"]) == "pending"


@sync
async def test_siblings_of_one_voucher_are_linked_and_of_two_unlinked_vouchers_are_not(tmp_path):
    async with setup(tmp_path) as s:
        for voucher, account in (("usr_v", "usr_p"), ("usr_v", "usr_q"),                               # one person's two puppets, from before the rule
                                 ("usr_r", "usr_a"), ("usr_t", "usr_a"), ("usr_r", "usr_b"), ("usr_t", "usr_b")):   # a small organization: r and t vouched for everybody
            s.unlock.store.run("INSERT INTO vouches (voucher_id, account_id, at) VALUES (?, ?, 0)", voucher, account)
        assert s.unlock.linked("usr_p", "usr_q")
        assert not s.unlock.linked("usr_a", "usr_b") and not s.unlock.linked("usr_r", "usr_t")       # honest pairs can still approve each other
        assert s.unlock.linked("usr_r", "usr_a")


# ------------------------------------------------------------------ the table of vouching: from older keys, and with the key or not at all
def test_vouching_is_filled_in_from_keys_vouched_for_before(tmp_path):
    from wardroom.unlock.store import Store
    store = Store(tmp_path / "unlock.db")
    store.run("INSERT INTO keys (credential_id, user_id, label, alg, public_key, key_hash, count, added_at, state, vouched_by) VALUES "
              "('c1', 'usr_b', 'k', -7, x'00', 'h1', 0, 1, 'active', 'usr_a'), ('c2', 'usr_b', 'k', -7, x'01', 'h2', 0, 2, 'active', 'usr_b')")
    store.run("DROP TABLE vouches")                                         # as a database from before the table
    store.close()
    store = Store(tmp_path / "unlock.db")
    assert store.all("SELECT voucher_id, account_id FROM vouches") == [{"voucher_id": "usr_a", "account_id": "usr_b"}]
    store.close()


@sync
async def test_a_key_is_never_active_without_its_link(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        made = (await s.register("sam"))[1]
        await act(s, "root", {"act": "vouch-key", "credential": made["credential_id"]})
        s.unlock.store.run("CREATE TEMP TRIGGER breaks BEFORE INSERT ON vouches BEGIN SELECT RAISE(ABORT, 'the disk is full'); END")
        with pytest.raises(Exception, match="the disk is full"):
            await act(s, "rita", {"act": "vouch-key", "credential": made["credential_id"]})
        assert s.unlock.store.val("SELECT state FROM keys WHERE credential_id=?", made["credential_id"]) == "pending"
        assert s.unlock.store.val("SELECT COUNT(*) FROM pending_vouches WHERE voucher_id=?", s.ids["rita"]) == 0


@sync
async def test_a_first_vouch_does_not_count_for_another_key_under_the_same_id(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        old = key()
        made = (await s.register("sam", old))[1]
        await act(s, "root", {"act": "vouch-key", "credential": made["credential_id"]})              # one of two
        await s.unlock.forget_keys(s.ids["sam"], "replaced")
        assert s.unlock.store.val("SELECT COUNT(*) FROM pending_vouches") == 0                        # gone with the key
        new = key()
        new.id = old.id                                                                               # another key, the same id
        assert (await s.register("sam", new))[1]["credential_id"] == made["credential_id"]
        # A first vouch left behind from before, for the old key: it does not count for the new one either
        old_hash = "0" * 64
        s.unlock.store.run("INSERT INTO pending_vouches (credential_id, key_hash, user_id, voucher_id, at) VALUES (?, ?, ?, ?, 0)",
                           made["credential_id"], old_hash, s.ids["sam"], s.ids["root"])
        assert (await act(s, "rita", {"act": "vouch-key", "credential": made["credential_id"]}))["state"] == "pending"
        assert s.unlock.store.val("SELECT state FROM keys WHERE credential_id=?", made["credential_id"]) == "pending"
