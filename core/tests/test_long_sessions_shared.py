"""Long sessions where every person may use an API key of their own: whose key a summary is written with, what its failure means,
and that what one account wrote, or may not have, is not reckoned with for another. The API is helpers_messages.StrictAPI, for
which every key is an account. The engine is not running: turns are taken one by one."""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.db import now  # noqa: E402

import test_own_keys  # noqa: E402
from helpers_messages import Refused, StrictAPI  # noqa: E402
from test_compaction import busy, grown, rows, state  # noqa: E402
from test_own_keys import KEYS, ORG, shared  # noqa: E402

WANTED = {"compact_at_tokens": 100_000, "daily_budget_usd": 0, "compactions_before_handover": 0}


def summary_only(status: int, says: str):
    """What goes wrong with calls for a summary, and with no other."""
    return lambda body: (status, says) if "compaction" in body else None


def on_shared(tmp_path, monkeypatch, scenario, calls: int = 12) -> None:
    """`scenario(here, api, new, turn)`: `new(who)` gives the lead of a new thread of theirs in a namespace that both are
    in, `turn(lead)` one turn of it."""
    api = StrictAPI(busy(calls), scale=2)
    monkeypatch.setattr(test_own_keys, "Keyed", lambda: api)
    monkeypatch.setattr("anthropic._constants.INITIAL_RETRY_DELAY", 0.0)

    async def go():
        async with shared(tmp_path, monkeypatch, running=False) as here:
            core = here.core
            for who in ("ann", "bob"):
                core.apply_global_settings({"limits": WANTED}, here.ids[who])

            team = core.namespaces.create(here.ids["ann"], "Team")["id"]
            core.namespaces.set_member(team, here.ids["bob"])

            def new(who: str) -> str:
                return core.store.thread_row(core.store.create_thread("T", here.ids[who], team)["id"])["lead_agent_id"]

            async def turn(lead: str) -> None:
                core.store.push(lead, "user_message", "Go on.", sender="user")
                await core.runtime._guarded_turn(lead)
            await scenario(here, api, new, turn)
    asyncio.run(go())


def due(core) -> set[str]:
    return {a["id"] for a in core.compaction.due() if core.compaction.pays(core.store.agent_row(a["id"]))}


def paid(core, agent_id: str) -> set[str]:
    return {r["paid_by"] for r in core.db.all("SELECT paid_by FROM usage_log WHERE agent_id=?", agent_id)}


def early(core, *people) -> None:
    for user in people:
        core.apply_global_settings({"limits": {"compact_at_tokens": 900_000, "rest_compact_at_tokens": 100_000}}, user)


# ------------------------------------------------------------------ whose key
def test_a_summary_is_written_with_the_key_of_the_threads_owner_and_paid_by_them(tmp_path, monkeypatch):
    async def scenario(here, api, new, turn):
        core, ann = here.core, here.ids["ann"]
        await here.save("ann")
        hers, his = new("ann"), new("bob")
        await turn(hers)
        assert api.summaries >= 1 and set(api.accounts) == {KEYS["ann"]} and paid(core, hers) == {ann}
        first = len(api.accounts)
        await turn(his)
        assert set(api.accounts[first:]) == {ORG} and paid(core, his) == {""} and rows(core, his, "compaction")
        early(core, ann)
        rested = new("ann")
        grown(core, rested, 52)
        assert due(core) == {rested}
        await core.runtime._guarded_turn(rested, core.compaction.at_rest)
        assert rows(core, rested, "compaction") and api.accounts[-1] == KEYS["ann"]
        assert core.db.val("SELECT paid_by FROM usage_log WHERE agent_id=? ORDER BY id DESC", rested) == ann and api.dropped == []
    on_shared(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("status,says,problem", [(401, "invalid x-api-key {key}", "refused"), (402, "pay for {key}", "used_up"),
                                                 (400, "Your credit balance is too low, {key}", "used_up")])
def test_a_key_that_does_not_work_holds_the_work_and_is_no_failed_summary(tmp_path, monkeypatch, caplog, status, says, problem):
    caplog.set_level(logging.DEBUG)

    async def scenario(here, api, new, turn):
        core, ann, key = here.core, here.ids["ann"], KEYS["ann"]
        await here.save("ann")
        lead = new("ann")
        api.answers[key] = summary_only(status, says.format(key=key))
        await turn(lead)
        agent = core.store.agent_row(lead)
        assert (agent["status"], agent["activity"], agent["error"]) == ("waiting", "waiting for an API key", None)
        assert core.keys.trouble(ann) == problem and (await here.needs("ann"))[0]["problem"] == problem and core.orch.spending_hold(agent) == "own_key"
        assert not state(core, lead).get("compact_failures") and not state(core, lead).get("compact_busy") and not core.runtime.outages
        # At rest nobody waits for anything, and the agent stays as it is.
        api.answers.clear()
        await here.save("ann")
        early(core, ann)
        rested = new("ann")
        grown(core, rested, 52)
        api.answers[key] = summary_only(status, says.format(key=key))
        await core.runtime._guarded_turn(rested, core.compaction.at_rest)
        assert core.keys.trouble(ann) == problem and (core.store.agent_row(rested)["status"], core.store.agent_row(rested)["error"]) == ("idle", None)
        assert not state(core, rested).get("compact_again") and not rows(core, rested, "compaction")
        assert "zqann" not in caplog.text and "zqann" not in json.dumps([core.db.all("SELECT * FROM agents"), core.db.all("SELECT data FROM events"), core.db.all("SELECT body FROM inbox")])
    on_shared(tmp_path, monkeypatch, scenario)


def test_nothing_the_endpoint_says_about_a_summary_is_repeated(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    async def scenario(here, api, new, turn):
        core, key = here.core, KEYS["ann"]
        await here.save("ann")
        for status, says in ((400, "nothing doing, {}"), (400, "the compaction is odd, {}"), (413, "too large, {}"), (529, "Overloaded, {}"), (403, "not for {}"), (400, "prompt is too long, {}")):
            lead = new("ann")
            api.answers[key] = summary_only(status, says.format(key))
            await turn(lead)
            assert core.store.agent_row(lead)["status"] in ("idle", "queued") and api.turns % 13 == 0 and core.keys.trouble(here.ids["ann"]) is None, says          # its work went on
        # And of a summary that the API does not take, or a session that does not fit.
        lead = new("ann")
        api.answers.clear()
        await turn(lead)
        api.answers[key] = lambda body: (400, f"prompt is too long, {key}")
        await turn(lead)
        assert core.store.agent_row(lead)["error"] == "The session no longer fits the model claude-opus-5-5 (400)"
        assert "zqann" not in caplog.text and "zqann" not in json.dumps([core.db.all("SELECT * FROM agents"), core.db.all("SELECT data FROM events"),
                                                                          core.db.all("SELECT content, meta FROM messages"), core.db.all("SELECT body FROM inbox")])
    on_shared(tmp_path, monkeypatch, scenario)


def test_no_summary_at_rest_with_a_key_that_waits_is_tried_again_or_cannot_get_through(tmp_path, monkeypatch):
    async def scenario(here, api, new, turn):
        core, ann, bob = here.core, here.ids["ann"], here.ids["bob"]
        await here.save("ann")
        early(core, ann, bob)
        hers, his = new("ann"), new("bob")
        grown(core, hers, 52), grown(core, his, 52)
        assert due(core) == {hers, his}
        core.keys.failed(core.keys.credential(ann), "refused")
        assert due(core) == {his}
        core.db.run("UPDATE own_keys SET problem_at='2020-01-01T00:00:00.000Z'")                # its time has come: that try is for somebody's work
        assert core.keys.trouble(ann) is None and core.keys.due(ann) and due(core) == {his}
        await here.save("ann")
        grown(core, hers, 52)
        assert due(core) == {hers, his}
        core.runtime.outages[ann] = {"kind": "overloaded", "detail": "", "since": now(), "probes": 0, "next_probe": 0}
        assert due(core) == {his}
        core.runtime.outages = {"": core.runtime.outages[ann]}
        assert due(core) == {hers}
    on_shared(tmp_path, monkeypatch, scenario)


# ------------------------------------------------------------------ what was turned down
def test_what_an_account_may_not_have_and_what_a_session_cannot_are_kept_apart(tmp_path, monkeypatch):
    async def scenario(here, api, new, turn):
        core, ann = here.core, here.ids["ann"]
        await here.save("ann"), await here.save("bob")
        hers, also_hers, his, of_org = new("ann"), new("ann"), new("bob"), "ag_other"
        can = lambda: [core.provider.compacts("claude-opus-5-5", s, p) for s, p in ((hers, ann), (also_hers, ann), (his, here.ids["bob"]), (of_org, ""))]          # noqa: E731
        said = []

        def once(body):
            if not said and "compaction" in body:
                said.append(1)
                return 400, "messages.3: something about a compaction"
        api.answers[KEYS["ann"]] = once
        await turn(hers)
        assert said and can() == [False, True, True, True]                       # that was about her session
        api.answers[KEYS["ann"]] = summary_only(400, "compaction: Extra inputs are not permitted")
        await turn(also_hers)
        assert can() == [False, False, True, True] and not core.provider.compacts("claude-opus-5-5", "ag_new", ann)      # and that about her account
        await turn(his)
        assert rows(core, his, "compaction")
        api.answers.clear()
        await here.save("ann", "ann2")                                           # another key may be of another account
        assert can() == [True, True, True, True]
        await turn(new("ann"))                                                   # it has been used
        core.provider.cannot_compact("claude-opus-5-5", hers, ann)
        core.provider.cannot_compact("claude-opus-5-5", his, here.ids["bob"])
        assert can() == [False, True, False, True]                               # two sessions, and of two accounts
        assert core.provider.compacts("claude-opus-5-5", "ag_new", here.ids["bob"])
    on_shared(tmp_path, monkeypatch, scenario)


def test_what_the_organizations_account_may_not_have_is_no_matter_for_a_person_with_a_key(tmp_path, monkeypatch):
    async def scenario(here, api, new, turn):
        core, opus = here.core, "claude-opus-5-5"
        await here.save("ann")
        for feature in ("ondemand", "ttl1h"):
            core.provider._down.drop(feature, opus, "", True)
        hers, his = (core.store.agent_row(new(who)) for who in ("ann", "bob"))
        assert [core.compaction._can(a) for a in (hers, his)] == [True, False] and [core.compaction._ttl(a) for a in (hers, his)] == ["1h", "5m"]
        await turn(hers["id"]), await turn(his["id"])
        assert rows(core, hers["id"], "compaction") and not rows(core, his["id"], "compaction")
        # An answer in the place of a summary is held against the account that gave it.
        api.ignores_compaction = True
        for _ in range(2):
            await turn(new("ann"))
        assert not core.provider.compacts(opus, "ag_new", here.ids["ann"]) and [k for k in core.provider._down.sessions] == []
    on_shared(tmp_path, monkeypatch, scenario)


# ------------------------------------------------------------------ the prompt cache
def test_the_cache_of_another_account_is_not_reckoned_with(tmp_path, monkeypatch):
    async def scenario(here, api, new, turn):
        core, ann, bob = here.core, here.ids["ann"], here.ids["bob"]
        early(core, ann, bob)
        lead = new("ann")
        thread = core.store.agent_row(lead)["thread_id"]
        grown(core, lead, 52)
        warm = lambda: due(core) == {lead}                                       # noqa: E731
        assert warm()
        await here.save("ann")
        assert not warm()
        await here.do("ann", "DELETE", "/settings/own-key")                      # back with the organization's account, whose cache is still there
        assert warm()
        await here.save("ann")
        grown(core, lead, 52)
        assert warm()
        await here.save("ann")                                                   # the same key, saved again: that it is the same account is not known here
        assert not warm()
        grown(core, lead, 52)
        assert warm()
        core.store.set_owner(thread, bob)
        assert not warm()
        grown(core, lead, 52)
        assert warm()
        await here.do("root", "PUT", "/settings/api-key", {"key": ORG + "-another"})
        assert not warm()
        grown(core, lead, 52)
        monkeypatch.setattr(core.endpoint, "destination", lambda: "elsewhere")
        assert not warm()
    on_shared(tmp_path, monkeypatch, scenario)


def test_an_answer_says_which_cache_it_is_in(tmp_path, monkeypatch):
    async def scenario(here, api, new, turn):
        core = here.core
        lead = new("ann")
        await turn(lead)
        await here.save("ann")
        await turn(lead)
        caches = [json.loads(r["meta"])["by"] for r in rows(core, lead, "assistant")]
        assert len(set(caches)) == 2 and caches[-1] == core.compaction.cache_of(core.store.agent_row(lead)) and "zqann" not in str(caches) and ORG not in str(caches)
    on_shared(tmp_path, monkeypatch, scenario, calls=1)


# ------------------------------------------------------------------ a thread that changes hands
@pytest.mark.parametrize("refusal", [Refused("the block's signature is not valid", "compaction_signature_invalid"),
                                     Refused("messages.0.content.0: Invalid `signature` in `compaction` block"), None], ids=["with its code", "without", "taken"])
def test_a_session_goes_on_with_the_account_of_its_next_owner(tmp_path, monkeypatch, refusal):
    async def scenario(here, api, new, turn):
        core, bob = here.core, here.ids["bob"]
        api.foreign_summary = refusal
        await here.save("ann"), await here.save("bob")
        lead = new("ann")
        await turn(lead)
        before = len(rows(core, lead, "compaction"))
        assert before >= 1
        core.store.set_owner(core.store.agent_row(lead)["thread_id"], bob)
        seen = len(api.seen)
        await turn(lead)
        agent = core.store.agent_row(lead)
        assert (agent["status"], agent["error"]) == ("idle", None) and set(api.accounts[seen:]) == {KEYS["bob"]}
        first = api.seen[seen]["messages"][0]
        assert ("<summary_of_earlier_work>" in first["content"][0].get("text", "")) is (refusal is not None)       # what it says is not lost
        assert len([r for r in api.refused if "signature" in r]) == (1 if refusal else 0)                          # asked once, not at every call
        # It can be summarised again, by the account that has it now, and then nothing is left of the other.
        assert len(rows(core, lead, "compaction")) > before and core.provider.compacts("claude-opus-5-5", lead, bob)
        assert api.seen[-1]["messages"][0]["content"][0]["type"] == "compaction"
    on_shared(tmp_path, monkeypatch, scenario)
