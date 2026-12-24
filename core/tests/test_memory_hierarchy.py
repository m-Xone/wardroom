"""The four levels of memory (global, family, thread, mission), who may write each, and what changes are recorded."""
from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import tools  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.db import LOCAL, DB  # noqa: E402
from wardroom.events import Events  # noqa: E402
from wardroom.store import Store  # noqa: E402

from helpers_lineage import call, crew, history, lesson, memory  # noqa: E402
from test_pipeline import make_app  # noqa: E402

ALLOWED = {("global", "memory"), ("global", "note"), ("family", "lesson"), ("thread", "memory"), ("thread", "note"),
           ("thread", "lesson"), ("mission", "memory"), ("mission", "note")}

# The tables this test touches, exactly as the previous release created them (no lineage columns anywhere).
OLD_SCHEMA = """
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE threads (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  archived INTEGER NOT NULL DEFAULT 0, lead_agent_id TEXT, settings TEXT NOT NULL DEFAULT '{}',
  unread INTEGER NOT NULL DEFAULT 0, msg_seq INTEGER NOT NULL DEFAULT 0, task_seq INTEGER NOT NULL DEFAULT 0,
  agent_seq TEXT NOT NULL DEFAULT '{}');
CREATE TABLE agents (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, mission_id TEXT, task_id TEXT, role TEXT NOT NULL,
  name TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'idle',
  activity TEXT NOT NULL DEFAULT '', turns INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
  last_active_at TEXT NOT NULL, usage TEXT NOT NULL DEFAULT '{}', error TEXT, state TEXT NOT NULL DEFAULT '{}');
CREATE INDEX agents_thread ON agents (thread_id);
CREATE TABLE memory (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, scope TEXT NOT NULL, thread_id TEXT, title TEXT NOT NULL,
  content TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '[]', pinned INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'user', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE memory_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, op TEXT NOT NULL, memory_id TEXT NOT NULL,
  kind TEXT NOT NULL, scope TEXT NOT NULL, thread_id TEXT, title TEXT NOT NULL, actor TEXT NOT NULL);
CREATE TABLE usage_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, thread_id TEXT NOT NULL, agent_id TEXT NOT NULL,
  model TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
  cache_write_tokens INTEGER, cost_usd REAL);
CREATE TABLE missions (
  id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, title TEXT NOT NULL, brief TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued', director_agent_id TEXT, created_by TEXT, created_at TEXT NOT NULL,
  started_at TEXT, finished_at TEXT, report TEXT, data TEXT NOT NULL DEFAULT '{}');
"""
TS = "2026-01-01T00:00:00.000Z"


def setup(tmp_path) -> tuple[App, dict]:
    app = make_app(tmp_path)
    return app, crew(app)


@pytest.mark.parametrize("scope", ["global", "family", "thread", "mission"])
@pytest.mark.parametrize("kind", ["memory", "note", "lesson"])
def test_scope_and_kind_matrix(tmp_path, scope, kind):
    app, c = setup(tmp_path)
    args = dict(kind=kind, scope=scope, title="T", content="c", thread_id=c["tid"], mission_id=c["mid"],
                role="engineer" if kind == "lesson" else None)
    if (scope, kind) not in ALLOWED:
        with pytest.raises(ValueError, match=f"a {kind} cannot have scope '{scope}'"):
            app.store.memory_create(**args)
        assert app.store.memory_list(LOCAL, status="all") == []
        return
    m = app.store.memory_create(**args)
    assert (m["kind"], m["scope"], m["status"], m["locked"], m["source"]) == (kind, scope, "active", False, "user")
    assert m["stats"] == {"kept": 0, "revised": 0, "dropped": 0} and m["author"] is None
    # each scope carries exactly its own key columns
    assert m["thread_id"] == (c["tid"] if scope in ("thread", "mission") else None)
    assert m["mission_id"] == (c["mid"] if scope == "mission" else None)
    assert m["role"] == ("engineer" if kind == "lesson" else None)
    assert history(app, m["id"]) == ["created"]


@pytest.mark.parametrize("args, problem", [
    (dict(kind="fact", scope="global"), "kind must be"),
    (dict(kind="memory", scope="team"), "scope must be"),
    (dict(kind="lesson", scope="family"), "needs the role"),
    (dict(kind="lesson", scope="family", role="wizard"), "unknown role"),
    (dict(kind="memory", scope="global", role="engineer"), "only lessons carry a role"),
    (dict(kind="memory", scope="thread"), "need a thread_id"),
    (dict(kind="memory", scope="thread", thread_id="th_nope"), "unknown thread"),
    (dict(kind="memory", scope="mission"), "need a mission_id"),
    (dict(kind="memory", scope="mission", mission_id="mi_nope"), "unknown mission"),
])
def test_invalid_items_are_refused_with_a_reason(tmp_path, args, problem):
    app = make_app(tmp_path)
    with pytest.raises(ValueError, match=problem):
        app.store.memory_create(title="T", **args)
    assert app.store.memory_list(LOCAL, status="all") == []


def test_an_edit_must_leave_a_valid_item(tmp_path):
    app, c = setup(tmp_path)
    m = lesson(app, "engineer", "Family lesson")
    with pytest.raises(ValueError, match="cannot have scope"):
        app.store.memory_update(m["id"], scope="global")
    with pytest.raises(ValueError, match="status must be"):
        app.store.memory_update(m["id"], status="archived")
    assert memory(app, m["id"])["scope"] == "family"
    moved = app.store.memory_update(m["id"], scope="thread", thread_id=c["tid"])            # still a lesson, now for one thread
    assert (moved["scope"], moved["thread_id"], moved["role"]) == ("thread", c["tid"], "engineer")
    plain = app.store.memory_update(m["id"], kind="memory")                                # no longer a lesson: the role goes
    assert (plain["kind"], plain["role"]) == ("memory", None)


@pytest.mark.sqlite_only
def test_a_database_from_the_previous_schema_is_migrated(tmp_path):
    path = tmp_path / "old" / "wardroom.db"
    path.parent.mkdir()
    old = sqlite3.connect(path)
    old.executescript(OLD_SCHEMA)
    old.execute("INSERT INTO threads (id, title, created_at, updated_at, lead_agent_id) VALUES ('th_old','Old',?,?,'ag_old')", (TS, TS))
    old.execute("INSERT INTO agents (id, thread_id, role, name, model, effort, created_at, last_active_at) "
                "VALUES ('ag_old','th_old','lead','Lead','claude-opus-5-5','medium',?,?)", (TS, TS))
    old.execute("INSERT INTO memory (id, kind, scope, title, content, created_at, updated_at) "
                "VALUES ('me_old','memory','global','Units','metric',?,?)", (TS, TS))
    old.execute("INSERT INTO missions (id, thread_id, title, brief, created_at) VALUES ('mi_old','th_old','M','b',?)", (TS,))
    old.commit()
    old.close()

    for _ in range(2):                                                # opening it a second time changes nothing
        db = DB(path)
        store = Store(db, Events(db))
        m = store.memory_obj(store.memory_row("me_old"))
        assert (m["title"], m["content"], m["status"], m["locked"], m["role"], m["mission_id"]) == ("Units", "metric", "active", False, None, None)
        assert m["stats"] == {"kept": 0, "revised": 0, "dropped": 0} and m["author"] is None and m["retired_reason"] is None
        a = store.agent_obj("ag_old")
        assert (a["generation"], a["parent_id"], a["heir_id"], a["retired_at"], a["elder"]) == (1, None, None, None, False)
        assert a["age"] == {"tokens": 0, "lifespan": 0, "pct": 0.0}
        assert store.memory_list(LOCAL) == [m] and store.memory_history("me_old") == []
        db.conn.close()

    db = DB(path)                                                     # and the new levels work on the migrated tables
    store = Store(db, Events(db))
    new = store.memory_create(kind="lesson", scope="family", role="engineer", title="New", content="c", locked=True)
    assert new["locked"] and store.memory_list(LOCAL, scope="family", role="engineer") == [new]
    assert store.memory_create(kind="note", scope="mission", mission_id="mi_old", title="N")["thread_id"] == "th_old"
    assert store.create_agent("th_old", "engineer")["generation"] == 1
    db.conn.close()


def test_crew_agents_save_only_for_their_own_mission(tmp_path):
    app, c = setup(tmp_path)
    other = crew(app, title="Other")
    saved, err = call(app, c["worker"], "memory_save", kind="memory", scope="mission", title="API is paginated",
                      content="Page size 50.", source_ref="task w0")
    assert not err and saved["scope"] == "mission"
    m = memory(app, saved["id"])
    assert (m["mission_id"], m["thread_id"], m["source"], m["source_ref"]) == (c["mid"], c["tid"], "agent", "task w0")
    assert m["author"] == {"agent_id": c["worker"], "name": "Engineer 1", "generation": 1}
    assert not call(app, c["director"], "memory_save", kind="note", scope="mission", title="Plan", content="...")[1]

    before = len(app.store.memory_list(LOCAL, status="all"))
    for args in (dict(kind="memory", scope="global"), dict(kind="memory", scope="thread"), dict(kind="lesson", scope="family"),
                 dict(kind="lesson", scope="mission"), dict(kind="memory", scope="family")):
        text, err = call(app, c["worker"], "memory_save", title="T", content="c", **args)
        assert err and "`bequeath`" in text and "the lead" in text, args
    text, err = call(app, c["worker"], "memory_save", kind="memory", scope="mission", title="T", content="c", mission_id=other["mid"])
    assert err and "own mission" in text
    assert len(app.store.memory_list(LOCAL, status="all")) == before
    assert not memory(app, call(app, c["worker"], "memory_save", kind="memory", scope="mission", title="Pinned?", content="c",
                                pinned=True)[0]["id"])["pinned"]                      # pinning is not a crew's to do


def test_the_lead_saves_globally_for_its_thread_and_for_its_own_missions(tmp_path):
    app, c = setup(tmp_path)
    other = crew(app, title="Other")
    for scope in ("global", "thread"):
        saved, err = call(app, c["lead"], "memory_save", kind="memory", scope=scope, title=f"At {scope}", content="c")
        assert not err and memory(app, saved["id"])["thread_id"] == (c["tid"] if scope == "thread" else None)
    saved, err = call(app, c["lead"], "memory_save", kind="note", scope="mission", title="For the crew", content="c", mission_id=c["mid"])
    assert not err and memory(app, saved["id"])["mission_id"] == c["mid"]
    assert "needs the mission_id" in call(app, c["lead"], "memory_save", kind="note", scope="mission", title="T", content="c")[0]
    text, err = call(app, c["lead"], "memory_save", kind="note", scope="mission", title="T", content="c", mission_id=other["mid"])
    assert err and "not one of this thread's missions" in text
    for args in (dict(kind="lesson", scope="thread"), dict(kind="lesson", scope="family"), dict(kind="memory", scope="family")):
        text, err = call(app, c["lead"], "memory_save", title="T", content="c", **args)      # a lesson is never saved, only bequeathed
        assert err and "`bequeath`" in text
    assert not [m for m in app.store.memory_list(LOCAL, status="all") if m["kind"] == "lesson" or m["scope"] == "family"]


def test_the_lead_cannot_change_locked_items_or_lessons(tmp_path):
    app, c = setup(tmp_path)
    locked = app.store.memory_create(kind="memory", scope="global", title="Locked", content="keep", locked=True)
    a_lesson = lesson(app, "lead", "A lesson for leads")
    plain = app.store.memory_create(kind="memory", scope="global", title="Plain", content="old")
    for target, why in ((locked, "locked"), (a_lesson, "Lessons are not edited here")):
        for tool, args in (("memory_update", {"content": "changed"}), ("memory_delete", {})):
            text, err = call(app, c["lead"], tool, id=target["id"], **args)
            assert err and why in text
        assert memory(app, target["id"])["content"] == target["content"]
    assert not call(app, c["lead"], "memory_update", id=plain["id"], content="new")[1]
    assert memory(app, plain["id"])["content"] == "new"
    events = app.store.memory_history(plain["id"])
    assert [e["op"] for e in events] == ["created", "edited"] and events[1]["agent_name"] == "Lead" and events[1]["before"] == "old"
    assert not call(app, c["lead"], "memory_delete", id=plain["id"])[1]
    assert call(app, c["lead"], "memory_update", id=plain["id"], content="x") == (f"memory {plain['id']} not found", True)
    assert app.db.val("SELECT COUNT(*) FROM memory_events WHERE memory_id=?", plain["id"]) == 0
    for tool, args in (("memory_update", {"content": "changed"}), ("memory_delete", {})):             # crews: only their own mission's notes
        assert "working notes" in call(app, c["worker"], tool, id=app.store.memory_create(
            kind="memory", scope="global", title="About the user", content="x")["id"], **args)[0]


def test_user_edits_are_recorded_and_a_retired_lesson_can_be_restored(tmp_path):
    app = make_app(tmp_path)
    m = lesson(app, "engineer", "Check the port", content="first wording")
    assert app.store.memory_update(m["id"], content="first wording")["updated_at"] == m["updated_at"]      # nothing changed
    assert history(app, m["id"]) == ["created"]
    app.store.memory_update(m["id"], content="second wording", locked=True)
    edited = app.store.memory_history(m["id"])[-1]
    assert (edited["op"], edited["before"], edited["agent_id"], edited["note"]) == ("edited", "first wording", None, "changed: content, locked")
    assert memory(app, m["id"])["locked"] is True

    retired = app.store.memory_update(m["id"], status="retired")
    assert (retired["status"], retired["retired_reason"]) == ("retired", "retired by the user")
    assert app.store.memory_list(LOCAL, role="engineer") == [] and app.store.memory_list(LOCAL, role="engineer", status="retired") == [retired]
    restored = app.store.memory_update(m["id"], status="active")
    assert (restored["status"], restored["retired_reason"]) == ("active", None)
    assert history(app, m["id"]) == ["created", "edited", "retired", "restored"]
    assert app.store.memory_list(LOCAL, role="engineer", status="all") == [restored]
    with pytest.raises(ValueError, match="status must be"):
        app.store.memory_list(LOCAL, status="deleted")


def test_search_shows_each_agent_its_own_levels(tmp_path):
    app, c = setup(tmp_path)
    other = crew(app, title="Other thread", role="writer")
    app.store.memory_create(kind="memory", scope="global", title="About the user", content="metric")
    app.store.memory_create(kind="note", scope="thread", thread_id=c["tid"], title="Project note", content="x")
    lesson(app, "engineer", "Engineers everywhere", kept=2)
    lesson(app, "engineer", "Engineers here", scope="thread", thread_id=c["tid"])
    lesson(app, "engineer", "Engineers elsewhere", scope="thread", thread_id=other["tid"])
    lesson(app, "writer", "Writers everywhere")
    lesson(app, "writer", "Writers here", scope="thread", thread_id=c["tid"])
    gone = lesson(app, "engineer", "Retired lesson")
    app.store.memory_update(gone["id"], status="retired")
    call(app, c["worker"], "memory_save", kind="memory", scope="mission", title="Our mission note", content="x")
    call(app, other["worker"], "memory_save", kind="memory", scope="mission", title="Their mission note", content="x")

    def titles(agent, **args):
        found, err = call(app, agent, "memory_search", **args)
        assert not err
        return {m["title"] for m in found} if isinstance(found, list) else set()

    assert titles(c["worker"]) == {"About the user", "Project note", "Engineers everywhere", "Engineers here", "Our mission note"}
    assert titles(c["worker"], scope="family") == {"Engineers everywhere"}
    assert titles(c["worker"], scope="mission") == {"Our mission note"}
    assert titles(c["worker"], kind="lesson") == {"Engineers everywhere", "Engineers here"}
    assert titles(c["worker"], query="everywhere") == {"Engineers everywhere"}
    assert titles(c["director"]) == {"About the user", "Project note", "Our mission note"}       # no lessons of other roles
    assert titles(c["lead"]) == {"About the user", "Project note", "Our mission note"}           # the lead reads its crews' notes
    assert titles(other["worker"]) == {"About the user", "Writers everywhere", "Their mission note"}
    found, _ = call(app, c["worker"], "memory_search", scope="family")
    assert found[0]["kind"] == "lesson" and found[0]["role"] == "engineer" and found[0]["record"] == "from the user; kept by 2 successors"


def test_leads_are_told_about_shared_memory_but_not_about_lessons_or_mission_notes(tmp_path):
    app, c = setup(tmp_path)
    app.store.memory_create(kind="memory", scope="global", title="Global fact", content="x")
    lesson(app, "engineer", "A family lesson")
    lesson(app, "engineer", "A thread lesson", scope="thread", thread_id=c["tid"])
    call(app, c["worker"], "memory_save", kind="memory", scope="mission", title="Mission note", content="x")
    _, changes = app.store.memory_changes_since(0, c["tid"], exclude_actor=c["lead"])
    assert [ch["title"] for ch in changes] == ["Global fact"]


def test_deleting_a_thread_takes_its_thread_and_mission_memory_with_it(tmp_path):
    app, c = setup(tmp_path)
    keep = crew(app, title="Keep")
    stays = [app.store.memory_create(kind="memory", scope="global", title="Global", content="x"),
             lesson(app, "engineer", "Family lesson"),
             lesson(app, "engineer", "Other thread's lesson", scope="thread", thread_id=keep["tid"])]
    goes = [app.store.memory_create(kind="note", scope="thread", thread_id=c["tid"], title="Thread note"),
            lesson(app, "engineer", "Thread lesson", scope="thread", thread_id=c["tid"]),
            memory(app, call(app, c["worker"], "memory_save", kind="memory", scope="mission", title="Mission note", content="x")[0]["id"])]
    out, _ = call(app, c["worker"], "bequeath", lessons=[{"action": "add", "scope": "family", "title": "Bequeathed here", "content": "x"},
                                                         {"action": "add", "scope": "thread", "title": "Bequeathed for here", "content": "x"}])
    stays.append(memory(app, out["recorded"][0]["id"]))
    goes.append(memory(app, out["recorded"][1]["id"]))
    asyncio.run(app.delete_thread(c["tid"]))
    assert {m["title"] for m in app.store.memory_list(LOCAL, status="all")} == {m["title"] for m in stays}
    # A family lesson outlives the thread its author worked in, and still says who wrote it.
    assert memory(app, stays[-1]["id"])["author"] == {"agent_id": c["worker"], "name": "Engineer 1", "generation": 1}
    assert app.db.val("SELECT COUNT(*) FROM agents WHERE id=?", c["worker"]) == 0
    for m in goes:
        assert app.db.val("SELECT COUNT(*) FROM memory_events WHERE memory_id=?", m["id"]) == 0
    for m in stays:
        assert history(app, m["id"]) == ["created"]
