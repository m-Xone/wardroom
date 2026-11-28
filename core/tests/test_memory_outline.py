"""GET /api/memory/outline: the per-level counts behind the Memory page's outline (docs/API.md §1.4)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from helpers_lineage import crew  # noqa: E402
from test_lineage_api import make_api, req  # noqa: E402


def outline(api, query: str = "") -> dict:
    status, body = req(api, "GET", "/api/memory/outline", query=query)
    assert status == 200, body
    return body


def test_an_empty_store_has_an_empty_outline(tmp_path):
    api, _ = make_api(tmp_path)
    assert outline(api) == {"status": "active", "total": 0, "active": 0, "retired": 0, "about_you": 0, "notes": 0,
                            "families": {"count": 0, "roles": []}, "threads": {"count": 0, "threads": []}}


def test_every_item_is_counted_in_exactly_one_level(tmp_path):
    api, app = make_api(tmp_path)
    first = crew(app, title="First")
    second = crew(app, title="Second")
    make = app.store.memory_create
    make(kind="memory", scope="global", title="Prefers metric units")
    make(kind="memory", scope="global", title="Works in Lisbon")
    make(kind="note", scope="global", title="House style")
    make(kind="lesson", scope="family", role="writer", title="Lead with the answer")
    make(kind="lesson", scope="family", role="engineer", title="Run it first")
    make(kind="lesson", scope="family", role="engineer", title="Pin versions")
    make(kind="lesson", scope="family", role="lead", title="Ask once")
    make(kind="memory", scope="thread", thread_id=first["tid"], title="Repo layout")
    make(kind="lesson", scope="thread", thread_id=first["tid"], role="engineer", title="Use the staging port")
    make(kind="note", scope="mission", mission_id=first["mid"], title="Interface agreed")
    make(kind="memory", scope="mission", mission_id=first["mid"], title="Trap in the parser")
    make(kind="note", scope="thread", thread_id=second["tid"], title="Glossary")
    gone = make(kind="lesson", scope="family", role="engineer", title="Outdated")
    app.store.memory_update(gone["id"], status="retired")

    o = outline(api)
    assert (o["status"], o["total"], o["active"], o["retired"]) == ("active", 12, 12, 1)
    assert (o["about_you"], o["notes"]) == (2, 1)
    assert o["families"] == {"count": 4, "roles": [{"role": "lead", "label": "Lead", "count": 1},
                                                   {"role": "engineer", "label": "Engineer", "count": 2},
                                                   {"role": "writer", "label": "Writer", "count": 1}]}
    assert o["about_you"] + o["notes"] + o["families"]["count"] + o["threads"]["count"] == o["total"]
    threads = {t["title"]: t for t in o["threads"]["threads"]}
    assert set(threads) == {"First", "Second"} and o["threads"]["count"] == 5
    assert (threads["First"]["count"], threads["First"]["own"], threads["First"]["archived"]) == (4, 2, False)
    assert threads["First"]["missions"] == [{"mission_id": first["mid"], "title": "First mission", "status": "running", "count": 2}]
    assert (threads["Second"]["count"], threads["Second"]["own"], threads["Second"]["missions"]) == (1, 1, [])
    assert threads["First"]["thread_id"] == first["tid"]

    # the same counts are what the list returns for each level
    def listed(query: str) -> int:
        status, rows = req(api, "GET", "/api/memory", query=query)
        assert status == 200
        return len(rows)
    assert listed("scope=global&kind=memory") == o["about_you"]
    assert listed("scope=global&kind=note") == o["notes"]
    assert listed("scope=family&role=engineer") == 2
    assert listed(f"thread_id={first['tid']}") == threads["First"]["count"]
    assert listed(f"mission_id={first['mid']}") == 2


def test_the_retired_outline_counts_retired_items_only(tmp_path):
    api, app = make_api(tmp_path)
    c = crew(app)
    keep = app.store.memory_create(kind="lesson", scope="family", role="engineer", title="Kept")
    gone = app.store.memory_create(kind="lesson", scope="thread", thread_id=c["tid"], role="engineer", title="Dropped")
    app.store.memory_update(gone["id"], status="retired")
    o = outline(api, "status=retired")
    assert (o["status"], o["total"], o["active"], o["retired"]) == ("retired", 1, 1, 1)
    assert o["families"] == {"count": 0, "roles": []}
    assert [(t["thread_id"], t["count"], t["own"]) for t in o["threads"]["threads"]] == [(c["tid"], 1, 1)]
    app.store.memory_update(gone["id"], status="active")
    assert outline(api, "status=retired")["total"] == 0 and outline(api)["total"] == 2
    assert keep["id"]


def test_threads_are_ordered_by_recent_activity_and_roles_outside_the_catalogue_come_last(tmp_path):
    api, app = make_api(tmp_path)
    old = crew(app, title="Older")
    new = crew(app, title="Newer")
    app.db.update("threads", old["tid"], updated_at="2026-01-01T00:00:00.000Z")
    app.db.update("threads", new["tid"], updated_at="2026-02-01T00:00:00.000Z")
    app.store.memory_create(kind="memory", scope="thread", thread_id=old["tid"], title="A")
    app.store.memory_create(kind="memory", scope="thread", thread_id=new["tid"], title="B")
    lesson = app.store.memory_create(kind="lesson", scope="family", role="reviewer", title="Read the brief")
    app.db.update("memory", lesson["id"], role="inspector")         # a role this version's catalogue does not have
    app.store.memory_create(kind="lesson", scope="family", role="reviewer", title="Check the numbers")
    o = outline(api)
    assert [t["title"] for t in o["threads"]["threads"]] == ["Newer", "Older"]
    assert [(r["role"], r["label"]) for r in o["families"]["roles"]] == [("reviewer", "Reviewer"), ("inspector", "Inspector")]


def test_a_bad_status_is_refused(tmp_path):
    api, _ = make_api(tmp_path)
    status, body = req(api, "GET", "/api/memory/outline", query="status=all")
    assert status == 400 and "status" in body["error"]
