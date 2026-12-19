"""What administrators see of everybody's use (usage.py)."""
from __future__ import annotations

import asyncio
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import models, usage  # noqa: E402
from wardroom.db import LOCAL, today  # noqa: E402

from helpers_lineage import crew  # noqa: E402
from test_long_mission import make_app  # noqa: E402

OPUS, HAIKU = "claude-opus-5-5", "claude-haiku-5-5"


def spend(app, user, ago, model, *, fresh=0, cached=0, stored=0, written=0, cost=0.0, requests=1):
    day = (date.fromisoformat(today()) - timedelta(days=ago)).isoformat()
    app.db.run("INSERT INTO usage_daily (user_id, day, model, requests, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd) "
               "VALUES (?,?,?,?,?,?,?,?,?)", user, day, model, requests, fresh, written, cached, stored, cost)


def test_the_numbers(tmp_path):
    app = make_app(tmp_path)
    app.store.add_user("ann", "Ann")
    spend(app, "ann", 0, OPUS, fresh=1000, cached=8000, stored=1000, written=500, cost=0.02)
    spend(app, "ann", 6, HAIKU, fresh=1_000_000, cost=0.10, requests=3)
    spend(app, "gone", 2, OPUS, cached=90_000, stored=10_000, cost=0.07)
    spend(app, "ann", 7, OPUS, fresh=500, cached=500, cost=5.0)            # the week before
    spend(app, "ann", 13, OPUS, cost=1.0)
    spend(app, "ann", 14, OPUS, cost=99.0)                                 # and the one before that
    f = usage.fleet(app, 7)
    assert [d["day"] for d in f["by_day"]] == [(date.fromisoformat(today()) - timedelta(days=n)).isoformat() for n in range(6, -1, -1)]
    assert (f["from"], f["to"]) == (f["by_day"][0]["day"], today())
    assert f["total"]["cost_usd"] == pytest.approx(0.19) and f["before"]["cost_usd"] == pytest.approx(6.0) and f["total"]["requests"] == 5
    assert f["by_day"][-1]["cached_pct"] == 80.0 and f["by_day"][-1]["prompt_tokens"] == 10_000 and f["by_day"][-2]["cached_pct"] is None
    assert f["before"]["cached_pct"] == 50.0
    assert [(p["id"], p["name"], p["cost_usd"]) for p in f["people"]] == [("ann", "Ann", 0.12), ("gone", None, 0.07)]
    assert [m["model"] for m in f["by_model"]] == [HAIKU, OPUS] and f["by_model"][0]["label"] == "Claude Haiku 5.5"
    m = models.get(OPUS)
    assert f["by_day"][-1]["uncached_cost_usd"] == pytest.approx((10_000 * m.input + 500 * m.output) / 1e6)
    for part in ("by_day", "people", "by_model"):                          # each way of dividing it comes to the same
        for k in ("cost_usd", "prompt_tokens", "requests", "uncached_cost_usd"):
            assert sum(r[k] for r in f[part]) == pytest.approx(f["total"][k]), (part, k)


def test_what_agents_really_use_arrives_there(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    used = {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 70, "cache_creation_input_tokens": 20}
    app.store.add_usage(c["worker"], OPUS, used)
    asyncio.run(app.delete_thread(c["tid"]))                               # which gives nothing back
    f = usage.fleet(app, 1)
    assert len(f["by_day"]) == 1 and f["total"]["cached_pct"] == 70.0 and f["total"]["cost_usd"] == pytest.approx(models.cost_usd(OPUS, used), abs=1e-4)
    assert [p["id"] for p in f["people"]] == [LOCAL]


def test_an_install_without_any_and_odd_periods(tmp_path):
    app = make_app(tmp_path)
    f = usage.fleet(app, 0)
    assert len(f["by_day"]) == 1 and f["total"]["cached_pct"] is None and f["people"] == [] and f["total"]["uncached_cost_usd"] == 0
    assert len(usage.fleet(app, 10**9)["by_day"]) == usage.MAX_DAYS
    spend(app, LOCAL, 0, "a-model-of-the-organization", fresh=100)
    assert usage.fleet(app, 1)["by_model"][0]["label"] == "a-model-of-the-organization"


def test_it_says_nothing_about_the_work(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, title="zebrafinch")
    app.store.add_usage(c["worker"], OPUS, {"input_tokens": 10})
    app.db.update("agents", c["worker"], status="running")
    f = usage.fleet(app, 30)
    assert f["now"]["running_agents"] == 1 and "zebrafinch" not in str(f) and c["tid"] not in str(f)
