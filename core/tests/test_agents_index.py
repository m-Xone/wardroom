"""`GET /api/agents` (docs/API.md §1.3): the brief list of agents the command palette jumps from."""
from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config  # noqa: E402
from wardroom.api import create_app  # noqa: E402
from wardroom.db import now  # noqa: E402

from helpers_lineage import crew, http  # noqa: E402

KEYS = {"id", "name", "role", "status", "generation", "thread_id", "thread_title", "mission_id"}


def make_api(tmp_path):
    cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="docker-not-installed-for-tests",
                  stoa_url="http://127.0.0.1:1")
    api = create_app(cfg)
    return api, api.state.core


def agents(api, query: str = "") -> list[dict]:
    status, out = asyncio.run(http(api, "GET", "/api/agents", query=query))
    assert status == 200 and all(set(a) == KEYS for a in out)
    return out


def test_lists_living_agents_of_open_threads_with_their_thread(tmp_path):
    api, app = make_api(tmp_path)
    assert agents(api) == []
    c = crew(app, title="Importer", workers=2)
    other = app.store.create_thread("Archived work")
    app.store.touch_thread(other["id"], archived=1)

    got = agents(api)
    assert {a["id"] for a in got} == {c["lead"], c["director"], *c["workers"]}
    assert all(a["thread_id"] == c["tid"] and a["thread_title"] == "Importer" for a in got)
    by_id = {a["id"]: a for a in got}
    assert by_id[c["lead"]]["role"] == "lead" and by_id[c["lead"]]["mission_id"] is None
    assert by_id[c["worker"]]["mission_id"] == c["mid"] and by_id[c["worker"]]["generation"] == 1

    # a retired agent is left out unless asked for
    app.store.set_agent(c["workers"][1], status="retired", retired_at=now())
    assert c["workers"][1] not in {a["id"] for a in agents(api)}
    assert c["workers"][1] in {a["id"] for a in agents(api, "living=0")}
    # and the limit is honoured
    assert len(agents(api, "limit=2")) == 2


def test_most_recently_active_first(tmp_path):
    api, app = make_api(tmp_path)
    c = crew(app, title="Order", workers=2)
    app.db.update("agents", c["workers"][1], last_active_at="2099-01-01T00:00:00.000Z")
    assert agents(api)[0]["id"] == c["workers"][1]
