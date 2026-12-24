"""Supervised access against the reviewer's last look: links nobody can undo, a hand-over started by somebody else's link, and keys
set up again."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.unlock import service  # noqa: E402

from helpers_oidc import sync  # noqa: E402
from test_shared import PUBLIC  # noqa: E402
from test_unlock import key, setup  # noqa: E402
from test_unlock_review import two_keys  # noqa: E402
from test_unlock_round2 import act, me, reg  # noqa: E402

HASH = "a" * 64


# ------------------------------------------------------------------ A. only the owner vouches for a further key; a mistaken link can go
@sync
async def test_nobody_vouches_for_somebody_elses_further_key_so_no_link_is_forced_on_two_people(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        spare = await reg(s, "root", key())                                # root's further key, pending
        with pytest.raises(service.Refused, match="owner's own key"):
            await act(s, "rita", {"act": "vouch-key", "credential": spare["credential_id"]})
        assert not s.unlock.linked(s.ids["root"], s.ids["rita"])
        assert (await act(s, "root", {"act": "vouch-key", "credential": spare["credential_id"]}))["state"] == "active"
        assert not s.unlock.linked(s.ids["root"], s.ids["rita"])


@sync
async def test_whoever_runs_the_service_can_remove_a_mistaken_link_on_record(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        s.unlock.store.run("INSERT INTO vouches (voucher_id, account_id, at) VALUES (?, ?, 0)", s.ids["root"], s.ids["rita"])
        assert s.unlock.linked(s.ids["root"], s.ids["rita"])
        with pytest.raises(service.Refused, match="no such link"):
            await s.unlock.unlink(s.ids["rita"], s.ids["root"], "made by mistake in a test")
        await s.unlock.unlink(s.ids["root"], s.ids["rita"], "made by mistake when keys were moved")
        assert not s.unlock.linked(s.ids["root"], s.ids["rita"]) and s.log()[-1]["what"] == "link by vouching removed"
        assert s.unlock.store.val("SELECT outcome FROM mail WHERE request_id LIKE 'unlink:%' AND user_id=?", s.ids["sam"]) == "sent"
        assert any(n["what"] == "link by vouching removed" for n in await s.notices("sam"))


# ------------------------------------------------------------------ B. a hand-over is made only by Wardroom's own page
@sync
async def test_a_link_to_the_hand_over_makes_no_ticket_and_only_a_form_of_wardroom_does(tmp_path):
    async with setup(tmp_path) as s:
        before = s.core.db.val("SELECT COUNT(*) FROM unlock_tickets")
        status, _, text = await s.b["root"].ask("GET", f"/auth/unlock?n={HASH}")                 # what a link from anywhere does
        assert status == 200 and "Go on to the unlock service as Root?" in text and s.core.db.val("SELECT COUNT(*) FROM unlock_tickets") == before
        for origin in ("https://evil.example", None):                                            # a form of another site, or none
            status, _, _ = await s.b["root"].ask("POST", f"/auth/unlock?n={HASH}", headers={"origin": origin})
            assert status == 403
        assert s.core.db.val("SELECT COUNT(*) FROM unlock_tickets") == before
        status, head, _ = await s.b["root"].ask("POST", f"/auth/unlock?n={HASH}")
        assert status == 303 and s.core.db.val("SELECT COUNT(*) FROM unlock_tickets") == before + 1
        assert PUBLIC != head["location"][:len(PUBLIC)]


# ------------------------------------------------------------------ C. setting up again
@sync
async def test_set_up_again_refuses_linked_people_and_its_keys_wait_72_hours_unless_said(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        for name in ("root", "rita"):
            await s.unlock.forget_keys(s.ids[name], "lost in a fire")
        s.unlock.store.run("INSERT INTO vouches (voucher_id, account_id, at) VALUES (?, ?, 0)", s.ids["root"], s.ids["sam"])
        with pytest.raises(service.Refused, match="linked by vouching"):
            await s.unlock.set_up_again([s.ids["root"], s.ids["sam"]], "every key was lost in a fire")
        await s.unlock.set_up_again([s.ids["root"], s.ids["rita"]], "every key was lost in a fire")
        s.keys["root"], s.keys["rita"] = key(), key()
        for name in ("root", "rita"):
            assert (await reg(s, name, s.keys[name]))["state"] == "active"
        with pytest.raises(service.Refused, match="signs from"):
            await act(s, "root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"})
        s.clock.t += 72 * 3600 + 1
        assert (await act(s, "root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"}))["status"] == "waiting"


@sync
async def test_set_up_again_at_once_is_on_record_and_told(tmp_path):
    async with setup(tmp_path) as s:
        await two_keys(s)
        for name in ("root", "rita"):
            await s.unlock.forget_keys(s.ids[name], "lost in a fire")
        await s.unlock.set_up_again([s.ids["root"], s.ids["rita"]], "every key was lost, and we cannot wait", at_once=True)
        assert s.log()[-1]["keys_sign"].startswith("at once") and "They sign at once" in s.mails_to("sam@example.com", "Security keys")[-1]
        s.keys["root"] = key()
        await reg(s, "root", s.keys["root"])
        assert (await act(s, "root", {"act": "request", "namespace_id": s.ids["bob"], "reason": "Looking into a leak report"}))["status"] == "waiting"
