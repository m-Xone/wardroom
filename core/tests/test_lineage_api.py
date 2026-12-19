"""The HTTP contract for memory and lineage (docs/API.md), through the real ASGI app: routing, bodies, status codes."""
from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config, lineage_views, prompts  # noqa: E402
from wardroom.api import create_app  # noqa: E402

from helpers_lineage import call, crew, http, items, lesson  # noqa: E402
from test_bequeath import ADD  # noqa: E402
from test_succession import TESTAMENT, aged, hand_over  # noqa: E402

MEMORY_KEYS = {"namespace_id", "id", "kind", "scope", "thread_id", "title", "content", "tags", "pinned", "source", "created_at", "updated_at",
               "role", "mission_id", "author", "status", "retired_reason", "locked", "stats", "source_ref"}
AGENT_KEYS = {"id", "thread_id", "mission_id", "task_id", "role", "name", "model", "effort", "status", "activity",
              "pending_inbox", "turns", "created_at", "last_active_at", "usage", "error",
              "parent_id", "heir_id", "generation", "retired_at", "elder", "age"}
FAMILY_AGENT_KEYS = {"id", "name", "thread_id", "thread_title", "parent_id", "heir_id", "generation", "status", "created_at",
                     "retired_at", "turns", "cost_usd", "has_testament", "bequest"}


def make_api(tmp_path):
    cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="docker-not-installed-for-tests",
                  stoa_url="http://127.0.0.1:1")
    api = create_app(cfg)                     # the runtime is not started: these tests drive the API alone
    return api, api.state.core


def req(api, method: str, path: str, body: dict | None = None, query: str = ""):
    return asyncio.run(http(api, method, path, body, query))


def test_memory_endpoints_carry_the_hierarchy(tmp_path):
    api, app = make_api(tmp_path)
    c = crew(app)
    status, made = req(api, "POST", "/api/memory", {"kind": "lesson", "scope": "family", "role": "engineer", "title": "Pin the port",
                                                    "content": "Use 8443.", "locked": True, "source_ref": "docs/ports.md"})
    assert status == 200 and set(made) == MEMORY_KEYS
    assert (made["role"], made["locked"], made["status"], made["author"], made["source"], made["source_ref"]) == \
        ("engineer", True, "active", None, "user", "docs/ports.md")
    assert made["stats"] == {"kept": 0, "revised": 0, "dropped": 0}
    for body, problem in (({"kind": "lesson", "scope": "global", "title": "T"}, "cannot have scope"),
                          ({"kind": "lesson", "scope": "family", "title": "T"}, "needs the role"),
                          ({"kind": "memory", "scope": "mission", "title": "T"}, "need a mission_id")):
        status, err = req(api, "POST", "/api/memory", body)
        assert status == 400 and problem in err["error"], body
    status, note = req(api, "POST", "/api/memory", {"kind": "note", "scope": "mission", "mission_id": c["mid"], "title": "Crew note"})
    assert status == 200 and (note["thread_id"], note["mission_id"]) == (c["tid"], c["mid"])
    assert call(app, c["worker"], "bequeath", lessons=[{"action": "keep", "id": made["id"]}])[0]["recorded"]

    def listed(query: str) -> list[str]:
        status, rows = req(api, "GET", "/api/memory", query=query)
        assert status == 200
        return sorted(m["title"] for m in rows)

    assert listed("") == ["Crew note", "Pin the port"]
    assert listed("role=engineer") == ["Pin the port"] and listed("role=writer") == []
    assert listed(f"mission_id={c['mid']}") == ["Crew note"] and listed("scope=family&kind=lesson") == ["Pin the port"]
    assert req(api, "GET", "/api/memory", query="role=engineer")[1][0]["stats"] == {"kept": 1, "revised": 0, "dropped": 0}

    status, edited = req(api, "PATCH", f"/api/memory/{made['id']}", {"content": "Use 8443, never 8080.", "locked": False})
    assert status == 200 and (edited["content"], edited["locked"]) == ("Use 8443, never 8080.", False)
    status, retired = req(api, "PATCH", f"/api/memory/{made['id']}", {"status": "retired"})
    assert (retired["status"], retired["retired_reason"]) == ("retired", "retired by the user")
    assert listed("role=engineer") == [] and listed("role=engineer&status=retired") == ["Pin the port"]      # active by default
    assert listed("status=all") == ["Crew note", "Pin the port"] and req(api, "GET", "/api/memory", query="status=gone")[0] == 400
    status, restored = req(api, "PATCH", f"/api/memory/{made['id']}", {"status": "active"})
    assert (restored["status"], restored["retired_reason"]) == ("active", None)
    assert req(api, "PATCH", f"/api/memory/{made['id']}", {"scope": "global"})[0] == 400

    status, events = req(api, "GET", f"/api/memory/{made['id']}/history")
    assert status == 200 and [e["op"] for e in events] == ["created", "kept", "edited", "retired", "restored"]
    assert all(set(e) == {"ts", "op", "agent_id", "agent_name", "generation", "note", "before"} for e in events)
    assert (events[1]["agent_id"], events[1]["agent_name"], events[1]["generation"]) == (c["worker"], "Engineer 1", 1)
    assert (events[2]["agent_id"], events[2]["before"], events[2]["note"]) == (None, "Use 8443.", "changed: content, locked")
    assert req(api, "GET", "/api/memory/me_nope/history")[0] == 404
    assert req(api, "DELETE", f"/api/memory/{made['id']}") == (200, {"ok": True})
    assert req(api, "GET", f"/api/memory/{made['id']}/history")[0] == 404
    changed = [json.loads(e["data"])["op"] for e in app.db.all("SELECT data FROM events WHERE type='memory.changed' ORDER BY id")]
    assert changed == ["created", "created", "updated", "updated", "updated", "updated", "deleted"]      # the keep is the first update


def test_the_agent_object_and_the_retire_endpoint(tmp_path):
    api, app = make_api(tmp_path)
    c = crew(app, workers=2)
    old, finished = c["workers"]
    app.db.update("tasks", c["tasks"][1], status="done")
    status, agent = req(api, "GET", f"/api/agents/{old}")
    assert status == 200 and set(agent) == AGENT_KEYS
    assert (agent["parent_id"], agent["heir_id"], agent["generation"], agent["retired_at"], agent["elder"]) == (None, None, 1, None, False)
    assert agent["age"] == {"tokens": 0, "lifespan": 120000, "pct": 0.0}
    aged(app, old, 30000)
    assert req(api, "GET", f"/api/agents/{old}")[1]["age"] == {"tokens": 30000, "lifespan": 120000, "pct": 25.0}

    assert req(api, "POST", f"/api/agents/{old}/retire") == (200, {"ok": True})          # whatever its age
    assert req(api, "POST", f"/api/agents/{old}/retire") == (200, {"ok": True})
    assert req(api, "GET", f"/api/agents/{old}")[1]["elder"] is True and len(items(app, old, "succession")) == 1
    status, err = req(api, "POST", f"/api/agents/{finished}/retire")
    assert status == 409 and "no open work" in err["error"]
    assert req(api, "POST", "/api/agents/ag_nope/retire")[0] == 404

    out, failed = call(app, old, "bequeath", lessons=[ADD], testament=TESTAMENT)
    assert not failed
    status, was = req(api, "GET", f"/api/agents/{old}")
    heir = was["heir_id"]
    assert (was["status"], was["elder"]) == ("retired", False) and was["retired_at"] and heir
    status, err = req(api, "POST", f"/api/agents/{old}/retire")
    assert status == 409 and "already retired" in err["error"]
    assert req(api, "POST", f"/api/agents/{old}/message", {"content": "Are you there?"}) == (200, {"ok": True})
    assert [i["body"] for i in items(app, heir, "message")] == ["Are you there?"] and not items(app, old, "message")

    status, view = req(api, "GET", f"/api/agents/{heir}/lineage")
    assert status == 200 and set(view) == {"agent", "ancestors", "descendants", "estate", "bequest", "testament"}
    assert set(view["agent"]) == AGENT_KEYS and (view["agent"]["id"], view["agent"]["generation"], view["agent"]["parent_id"]) == (heir, 2, old)
    assert [a["id"] for a in view["ancestors"]] == [old] and view["descendants"] == [] and view["testament"] is None
    status, view = req(api, "GET", f"/api/agents/{old}/lineage")
    assert view["ancestors"] == [] and [a["id"] for a in view["descendants"]] == [heir] and view["testament"] == TESTAMENT
    assert [(b["op"], b["title"], b["agent_id"]) for b in view["bequest"]] == [("created", ADD["title"], old)]
    assert set(view["bequest"][0]) == {"ts", "op", "memory_id", "title", "agent_id", "agent_name", "generation", "note", "before"}
    assert req(api, "GET", "/api/agents/ag_nope/lineage")[0] == 404

    # The estate is what the agent was shown at birth; an item deleted since is left out, a retired one is not.
    shown = [lesson(app, "engineer", title) for title in ("Stays", "Retired later", "Deleted later")]
    newborn = app.store.create_agent(c["tid"], "engineer", mission_id=c["mid"])["id"]
    app.runtime._context(app.store.agent_row(newborn))
    req(api, "PATCH", f"/api/memory/{shown[1]['id']}", {"status": "retired"})
    req(api, "DELETE", f"/api/memory/{shown[2]['id']}")
    estate = req(api, "GET", f"/api/agents/{newborn}/lineage")[1]["estate"]
    assert {(m["title"], m["status"]) for m in estate} == {("Stays", "active"), ("Retired later", "retired"), (ADD["title"], "active")}
    assert all(set(m) == MEMORY_KEYS for m in estate)


def test_the_family_views(tmp_path, monkeypatch):
    api, app = make_api(tmp_path)
    a = crew(app, title="A", workers=2)
    b = crew(app, title="B", role="writer")
    lesson(app, "engineer", "Family, active", kept=2)
    gone = lesson(app, "engineer", "Family, retired")
    app.store.memory_update(gone["id"], status="retired")
    lesson(app, "engineer", "In thread A", scope="thread", thread_id=a["tid"])
    lesson(app, "engineer", "In thread B", scope="thread", thread_id=b["tid"])
    lesson(app, "writer", "For writers")

    status, out = req(api, "GET", "/api/lineage")
    families = out["families"]
    assert status == 200 and [f["role"] for f in families] == ["lead", *prompts.ROLES]          # catalogue order, lead first
    assert all(set(f) == {"role", "label", "agents", "living", "generations", "lessons", "last_born_at"} for f in families)
    by_role = {f["role"]: f for f in families}
    newest = app.db.val("SELECT MAX(created_at) FROM agents WHERE role='engineer'")
    assert by_role["engineer"] == {"role": "engineer", "label": "Engineer", "agents": 2, "living": 2, "generations": 1,
                                   "lessons": {"family": 1, "thread": 2}, "last_born_at": newest}
    assert (by_role["lead"]["label"], by_role["lead"]["agents"], by_role["writer"]["lessons"]) == ("Lead", 2, {"family": 1, "thread": 0})
    assert by_role["planner"] == {"role": "planner", "label": "Planner", "agents": 0, "living": 0, "generations": 0,
                                  "lessons": {"family": 0, "thread": 0}, "last_born_at": None}

    first, second = a["workers"]
    heir = hand_over(app, first)["id"]
    engineers = next(f for f in req(api, "GET", "/api/lineage")[1]["families"] if f["role"] == "engineer")
    assert (engineers["agents"], engineers["living"], engineers["generations"]) == (3, 2, 2)

    status, family = req(api, "GET", "/api/lineage/engineer")
    assert status == 200 and (family["role"], family["label"]) == ("engineer", "Engineer")
    assert [x["id"] for x in family["agents"]] == [first, second, heir] and all(set(x) == FAMILY_AGENT_KEYS for x in family["agents"])
    old, _, new = family["agents"]
    assert (old["status"], old["heir_id"], old["has_testament"], old["thread_title"], old["generation"]) == ("retired", heir, True, "A", 1)
    assert old["retired_at"] and old["bequest"] == {"added": 0, "kept": 0, "revised": 0, "dropped": 0} and old["cost_usd"] == 0.0
    assert (new["status"], new["parent_id"], new["generation"], new["has_testament"], new["name"]) == ("queued", first, 2, False, "Engineer 1 II")
    assert sorted(m["title"] for m in family["lessons"]) == ["Family, active", "Family, retired"]      # every status
    status, family = req(api, "GET", "/api/lineage/engineer", query=f"thread_id={a['tid']}")
    assert sorted(m["title"] for m in family["lessons"]) == ["Family, active", "Family, retired", "In thread A"]
    assert len(family["agents"]) == 3 and all(set(m) == MEMORY_KEYS for m in family["lessons"])           # the thread narrows lessons only
    assert req(api, "GET", "/api/lineage/engineer", query="thread_id=th_nope")[0] == 404
    assert req(api, "GET", "/api/lineage/wizard") == (200, {"role": "wizard", "label": "Wizard", "agents": [], "lessons": []})

    call(app, second, "bequeath", lessons=[{**ADD, "title": "One"}, {**ADD, "title": "Two"}])
    monkeypatch.setattr(lineage_views, "FAMILY_AGENTS", 2)                                                # the most recent, oldest first
    recent = req(api, "GET", "/api/lineage/engineer")[1]["agents"]
    assert [x["id"] for x in recent] == [second, heir] and recent[0]["bequest"] == {"added": 2, "kept": 0, "revised": 0, "dropped": 0}


def test_settings_carry_the_lineage_limits(tmp_path):
    api, app = make_api(tmp_path)

    async def scenario():
        status, settings = await http(api, "GET", "/api/settings")
        limits = settings["limits"]
        assert status == 200 and (limits["lifespan_tokens"], limits["estate_size"], limits["legacy_reflection"]) == (120000, 12, 1)
        for patch, expected in (({"lifespan_tokens": 5_000_000, "estate_size": 1, "legacy_reflection": 7}, (2_000_000, 3, 1)),
                                ({"lifespan_tokens": -5, "estate_size": 99, "legacy_reflection": 0}, (0, 40, 0)),
                                ({"estate_size": 20}, (0, 20, 0))):
            status, settings = await http(api, "PATCH", "/api/settings", {"limits": patch})
            got = settings["limits"]
            assert status == 200 and (got["lifespan_tokens"], got["estate_size"], got["legacy_reflection"]) == expected, patch
        assert (await http(api, "PATCH", "/api/settings", {"limits": {"estate_size": "many"}}))[0] == 400
        assert {k: v for k, v in settings["limits"].items() if k not in ("lifespan_tokens", "estate_size", "legacy_reflection")} == \
            {k: v for k, v in limits.items() if k not in ("lifespan_tokens", "estate_size", "legacy_reflection")}
        await app.stoa.close()

    asyncio.run(scenario())
    lead = app.store.agent_row(app.store.create_thread("t")["lead_agent_id"])
    assert app.lineage.estate_size(lead) == 20 and app.lineage.lifespan(lead) == 0
