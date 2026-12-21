"""`GET /api/attention` (docs/API.md §1.3): where the user is needed, worked out from the tables that say it.
Driven through the real ASGI app without the runtime, so every row is put there by the test."""
from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config  # noqa: E402
from wardroom.api import create_app  # noqa: E402
from wardroom.db import LOCAL, now  # noqa: E402

from helpers_lineage import crew, http  # noqa: E402

ITEM_KEYS = {"id", "kind", "thread_id", "thread_title", "mission_id", "agent_id", "title", "detail", "since"}


def make_api(tmp_path):
    cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="docker-not-installed-for-tests",
                  stoa_url="http://127.0.0.1:1")
    api = create_app(cfg)
    return api, api.state.core


def attention(api) -> dict:
    status, out = asyncio.run(http(api, "GET", "/api/attention"))
    assert status == 200 and set(out) == {"items", "count", "threads"}
    assert out["count"] == len(out["items"])
    assert all(ITEM_KEYS <= set(i) for i in out["items"])
    assert len({i["id"] for i in out["items"]}) == len(out["items"])          # ids are unique
    return out


def kinds(out: dict) -> list[str]:
    return sorted(i["kind"] for i in out["items"])


def tick() -> None:
    time.sleep(0.003)


def test_nothing_needs_the_user_on_a_new_install(tmp_path):
    api, app = make_api(tmp_path)
    assert attention(api) == {"items": [], "count": 0, "threads": {}}
    app.store.create_thread("Quiet")
    assert attention(api)["items"] == []


def test_an_open_question_is_listed_until_it_is_answered(tmp_path):
    api, app = make_api(tmp_path)
    thread = app.store.create_thread("Schema")
    lead = app.store.agent_row(thread["lead_agent_id"])
    q = app.ask_user(lead, "Which database should the prototype use?", [{"label": "SQLite"}, {"label": "Postgres"}])
    out = attention(api)
    assert kinds(out) == ["question"]
    item = out["items"][0]
    assert item["thread_id"] == thread["id"] and item["thread_title"] == "Schema"
    assert item["detail"] == "Which database should the prototype use?" and item["message_id"] == q["id"]
    assert out["threads"] == {thread["id"]: 1}

    app.answer_question(q["id"], option="SQLite")
    assert attention(api)["items"] == []


def test_holds_that_want_the_user_are_listed_and_the_others_are_not(tmp_path):
    api, app = make_api(tmp_path)
    c = crew(app, title="Importer")
    for reason in ("waiting", "paused"):                      # working as intended, or the user's own doing
        app.store.patch_mission_data(c["mid"], hold={"reason": reason, "detail": "", "since": now()})
        assert attention(api)["items"] == []
    for reason in ("budget", "stalled", "error"):
        app.store.patch_mission_data(c["mid"], hold={"reason": reason, "detail": "why", "since": now()})
        out = attention(api)
        assert kinds(out) == [reason]
        assert out["items"][0]["mission_id"] == c["mid"] and out["items"][0]["title"] == "Importer mission"
        assert out["items"][0]["detail"] == "why" and out["threads"] == {c["tid"]: 1}
    # a hold is only a hold while the mission is open
    app.db.update("missions", c["mid"], status="cancelled")
    assert attention(api)["items"] == []


def test_an_agent_in_error_is_listed_once(tmp_path):
    api, app = make_api(tmp_path)
    c = crew(app, title="Parser")
    app.store.set_agent(c["worker"], status="error", error="model refused")
    out = attention(api)
    assert kinds(out) == ["agent_error"]
    assert out["items"][0]["agent_id"] == c["worker"] and out["items"][0]["detail"] == "model refused"
    # when its mission is already listed as stopped on an error, the agent is not listed a second time
    app.store.patch_mission_data(c["mid"], hold={"reason": "error", "detail": "Engineer 1 stopped", "since": now()})
    assert kinds(attention(api)) == ["error"]
    # an agent left in error by a mission that is over is history, not something waiting on the user
    app.store.patch_mission_data(c["mid"], hold=None)
    app.db.update("missions", c["mid"], status="cancelled")
    assert attention(api)["items"] == []
    # a lead in error always is: nothing in its thread moves without it
    app.store.set_agent(c["lead"], status="error", error="no credentials")
    assert [i["agent_id"] for i in attention(api)["items"]] == [c["lead"]]


def test_a_report_delivered_unchecked_is_listed_until_the_thread_is_read(tmp_path):
    api, app = make_api(tmp_path)
    c = crew(app, title="Report")
    app.store.add_message(c["tid"], "agent", "Earlier reply.", c["lead"]); tick()
    asyncio.run(http(api, "POST", f"/api/threads/{c['tid']}/read"))
    tick()
    for state in ("accepted", "pending", "sent_back"):       # checked, or still being worked on: nothing to flag
        app.store.patch_mission_data(c["mid"], acceptance={"state": state, "round": 1})
        app.db.update("missions", c["mid"], status="done", finished_at=now())
        assert attention(api)["items"] == []
    for state in ("skipped", "unavailable"):
        app.store.patch_mission_data(c["mid"], acceptance={"state": state, "round": 2})
        app.db.update("missions", c["mid"], status="done", finished_at=now()); tick()
        # not read since it finished: the thread shows nothing unread yet, so the user has had no chance to miss it
        assert attention(api)["items"] == []
        app.store.add_message(c["tid"], "agent", "The mission finished.", c["lead"]); tick()
        out = attention(api)
        assert kinds(out) == ["unchecked"] and out["items"][0]["state"] == state and out["items"][0]["mission_id"] == c["mid"]
        asyncio.run(http(api, "POST", f"/api/threads/{c['tid']}/read"))
        assert attention(api)["items"] == []
        tick()
    # a later, unrelated reply does not bring an old unchecked report back
    app.store.add_message(c["tid"], "agent", "Something else.", c["lead"])
    assert attention(api)["items"] == []


def test_refused_sites_the_user_could_allow_are_listed(tmp_path):
    api, app = make_api(tmp_path)
    thread = app.store.create_thread("Scraper")
    row = {"thread_id": thread["id"], "sandbox_id": None, "port": 443, "action": "deny"}
    app.db.insert("egress_log", {**row, "ts": now(), "host": "api.example.com", "reason": "host not on the allowlist"})
    app.db.insert("egress_log", {**row, "ts": now(), "host": "10.0.0.8", "reason": "private address"})
    app.db.insert("egress_log", {**row, "ts": now(-3 * 24 * 3600), "host": "old.example.com", "reason": "host not on the allowlist"})
    out = attention(api)
    assert [(i["kind"], i["host"]) for i in out["items"]] == [("blocked", "api.example.com")]
    assert out["items"][0]["thread_id"] == thread["id"]
    # allowing the site takes it off the list
    status, _ = asyncio.run(http(api, "PATCH", "/api/settings", {"egress": {"allow": ["api.example.com"]}}))
    assert status == 200
    assert attention(api)["items"] == []


def test_archived_threads_are_left_out(tmp_path):
    api, app = make_api(tmp_path)
    thread = app.store.create_thread("Done with this")
    app.ask_user(app.store.agent_row(thread["lead_agent_id"]), "Still there?")
    assert kinds(attention(api)) == ["question"]
    app.store.touch_thread(thread["id"], archived=1)
    assert attention(api)["items"] == []


def test_what_a_new_install_may_spend(tmp_path):
    """Enough for a crew at work for days; a limit that somebody has set stays as it is."""
    api, app = make_api(tmp_path)
    limits = app.store.limits(LOCAL)
    assert [limits[k] for k in ("mission_budget_usd", "long_mission_budget_usd", "goal_budget_usd", "daily_budget_usd")] == [250, 1500, 2500, 1000]
    asyncio.run(http(api, "PATCH", "/api/settings", {"limits": {"mission_budget_usd": 20}}))
    assert app.store.limits(LOCAL)["mission_budget_usd"] == 20


def test_close_to_the_daily_limit_is_said_while_agents_are_at_work(tmp_path):
    api, app = make_api(tmp_path)
    lead = app.store.create_thread("Spend")["lead_agent_id"]
    asyncio.run(http(api, "PATCH", "/api/settings", {"limits": {"daily_budget_usd": 10}}))

    def spend(cost):
        app.db.add_usage(LOCAL, "m", {"input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": cost})
    app.db.update("agents", lead, status="running")
    spend(7.9)
    assert attention(api)["items"] == []
    spend(0.2)
    out = attention(api)
    assert kinds(out) == ["daily_soon"] and out["items"][0]["cap_usd"] == 10 and "8.10 spent of $10.00" in out["items"][0]["detail"]
    app.db.update("agents", lead, status="idle")
    assert attention(api)["items"] == []                               # nothing is about to pause
    spend(2)
    assert kinds(attention(api)) == ["daily_limit"]


def test_the_daily_limit_is_listed_when_reached(tmp_path):
    api, app = make_api(tmp_path)
    thread = app.store.create_thread("Spend")
    asyncio.run(http(api, "PATCH", "/api/settings", {"limits": {"daily_budget_usd": 1}}))
    assert attention(api)["items"] == []
    app.db.add_usage(LOCAL, "m", {"input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 1.5})
    out = attention(api)
    assert kinds(out) == ["daily_limit"] and out["items"][0]["thread_id"] is None and out["threads"] == {}
