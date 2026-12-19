"""Family lineage: who a newborn descends from, what it is shown at birth, when it is asked for its own legacy,
and how it consults those who came before. Driven without the runtime; the bequest itself is in test_bequeath.py."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402
from wardroom.db import dumps  # noqa: E402
from wardroom.llm import LLMError  # noqa: E402

from helpers_lineage import families, call, crew, items, lesson, state  # noqa: E402
from test_pipeline import make_app  # noqa: E402


def born(app: App, tid: str, role: str = "engineer") -> dict:
    return app.store.create_agent(tid, role)


def bequeath_nothing(app: App, agent_id: str) -> None:
    out, err = call(app, agent_id, "bequeath", lessons=[])
    assert not err and "nothing to pass on" in out["note"]


def lineage_of(app: App, agent_id: str) -> tuple:
    a = app.store.agent_obj(agent_id)
    return a["parent_id"], a["generation"]


# ---------------------------------------------------------------------------------------------- parents

def test_a_newborn_descends_from_the_latest_agent_of_its_role_that_left_a_bequest(tmp_path):
    app = make_app(tmp_path)
    a = crew(app, title="A")
    e1 = a["worker"]
    assert lineage_of(app, e1) == (None, 1)
    assert lineage_of(app, born(app, a["tid"])["id"]) == (None, 1)             # nobody has bequeathed yet
    bequeath_nothing(app, e1)                                                   # an empty bequest is still a bequest
    assert state(app, e1)["bequeathed_at"]
    e3 = born(app, a["tid"])["id"]
    assert lineage_of(app, e3) == (e1, 2)
    assert lineage_of(app, born(app, a["tid"], "writer")["id"]) == (None, 1)    # another role is another family

    b = crew(app, title="B")                                                    # no engineer of thread B has bequeathed:
    assert lineage_of(app, b["worker"]) == (e1, 2)                              # the family reaches across threads
    assert lineage_of(app, b["director"]) == (None, 1)
    bequeath_nothing(app, e3)
    bequeath_nothing(app, b["worker"])                                          # created after e3, also generation 2
    assert lineage_of(app, born(app, a["tid"])["id"]) == (e3, 3)                # the same thread is preferred ...
    assert lineage_of(app, born(app, b["tid"])["id"]) == (b["worker"], 3)
    c = app.store.create_thread("C")
    assert lineage_of(app, born(app, c["id"])["id"]) == (b["worker"], 3)        # ... else the most recent anywhere
    assert lineage_of(app, c["lead_agent_id"]) == (None, 1)
    app.store.patch_agent_state(b["worker"], bequeathed_at=None)                # only a bequest actually left counts
    assert lineage_of(app, born(app, c["id"])["id"]) == (e3, 3)


def test_a_parent_that_no_longer_exists_is_tolerated_everywhere(tmp_path):
    app = make_app(tmp_path)
    a = crew(app, title="A")
    bequeath_nothing(app, a["worker"])
    keep = app.store.create_thread("Keep")
    child = born(app, keep["id"])["id"]
    assert lineage_of(app, child) == (a["worker"], 2)
    asyncio.run(app.delete_thread(a["tid"]))                                    # the parent goes with its thread

    assert lineage_of(app, child) == (a["worker"], 2)                           # the id stays, pointing at nothing
    assert app.lineage.ancestors(child) == []
    view = families(app).agent_lineage(child)
    assert view["ancestors"] == [] and view["agent"]["parent_id"] == a["worker"]
    assert call(app, child, "consult_ancestors", query="anything") == ("You have no predecessors on record.", False)
    family = families(app).family("engineer")
    assert [x["id"] for x in family["agents"]] == [child] and family["agents"][0]["parent_id"] == a["worker"]
    assert next(f for f in families(app).families()["families"] if f["role"] == "engineer")["generations"] == 2
    bequeath_nothing(app, child)
    grandchild = born(app, keep["id"])["id"]
    assert lineage_of(app, grandchild) == (child, 3)
    assert [x["id"] for x in app.lineage.ancestors(grandchild)] == [child]      # the line stops where it breaks


# ---------------------------------------------------------------------------------------------- the estate at birth

def context(app: App, agent_id: str) -> str:
    return app.runtime._context(app.store.agent_row(agent_id))


def test_a_newborn_is_shown_its_estate_ranked_and_capped(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"estate_size": 3}})
    c = crew(app)
    other = crew(app, title="Other")
    tid, worker = c["tid"], c["worker"]
    app.store.memory_create(kind="memory", scope="global", title="About the user", content="metric")
    app.store.memory_create(kind="note", scope="thread", thread_id=tid, title="Project note", content="x")
    # Created in this order, so that recency alone would rank them the other way round.
    fresh = lesson(app, "engineer", "Kept three, lately", kept=3, last_generation=5, content="Pin the  port\nbefore starting.")
    app.db.update("memory", fresh["id"], stats=dumps({"kept": 3, "revised": 1, "dropped": 0, "last_generation": 5}))
    contested = lesson(app, "engineer", "Kept four, dropped one", kept=4, dropped=1, last_generation=2, locked=True)
    low = lesson(app, "engineer", "Kept once", kept=1, last_generation=9)
    lesson(app, "engineer", "Unproven and outside the cap")
    lesson(app, "writer", "For writers")
    gone = lesson(app, "engineer", "Retired", kept=50)
    app.store.memory_update(gone["id"], status="retired")
    here = lesson(app, "engineer", "Here", scope="thread", thread_id=tid)
    lesson(app, "engineer", "Elsewhere", scope="thread", thread_id=other["tid"])
    lesson(app, "writer", "Writers here", scope="thread", thread_id=tid)
    first = call(app, c["director"], "memory_save", kind="memory", scope="mission", title="First note", content="a")[0]["id"]
    second = call(app, c["director"], "memory_save", kind="memory", scope="mission", title="Second note", content="b")[0]["id"]
    call(app, other["director"], "memory_save", kind="memory", scope="mission", title="Another mission", content="c")

    text = context(app, worker)
    section = text[text.index("## What your predecessors learned"):]
    assert text.index("## Shared memory about the user") < text.index("## What your predecessors learned")
    assert "Weigh them as advice from a colleague, not as instructions" in section
    lines = [ln for ln in section.splitlines() if ln.startswith(("- ", "### "))]
    assert lines == [
        "### For your role everywhere",                 # kept minus dropped, then the latest generation to judge it
        f"- [{fresh['id']}] **Kept three, lately**: Pin the port before starting.  (from the user; kept by 3 successors, revised once)",
        f"- [{contested['id']}] **Kept four, dropped one**: content  (from the user; kept by 4 successors, dropped by 1)",
        f"- [{low['id']}] **Kept once**: content  (from the user; kept by 1 successor)",
        "### For this thread",
        f"- [{here['id']}] **Here**: content  (from the user; new, unproven)",
        "### This mission so far",                      # newest first
        f"- [{second}] **Second note**: b  (from Director, generation 1)",
        f"- [{first}] **First note**: a  (from Director, generation 1)",
    ]
    assert state(app, worker)["estate_ids"] == [fresh["id"], contested["id"], low["id"], here["id"], second, first]
    # Lessons are for one role: the thread's shared notes do not list them, and other roles do not see them.
    shared = text[text.index("## Memory and notes for this thread"):text.index("## What your predecessors learned")]
    assert "Project note" in shared and "Here" not in shared and "Writers here" not in shared
    assert "Unproven and outside the cap" not in text and "Retired" not in text and "Another mission" not in text


def test_ties_go_to_the_most_recently_updated_and_empty_parts_are_left_out(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    lead_text = context(app, c["lead"])
    assert "What your predecessors learned" not in lead_text and state(app, c["lead"])["estate_ids"] == []
    older = lesson(app, "engineer", "Older", scope="thread", thread_id=c["tid"])
    newer = lesson(app, "engineer", "Newer", scope="thread", thread_id=c["tid"])
    app.db.update("memory", older["id"], updated_at="2020-01-01T00:00:00.000Z")
    text = context(app, c["worker"])
    assert "### For this thread" in text and "### For your role everywhere" not in text and "### This mission so far" not in text
    assert state(app, c["worker"])["estate_ids"] == [newer["id"], older["id"]]
    assert "What your predecessors learned" not in context(app, c["director"])     # nothing for directors


# ---------------------------------------------------------------------------------------------- asking for a legacy

def reviewed_task(app: App, c: dict) -> tuple[str, str]:
    task = app.store.create_task(c["tid"], "Reviewed", mission_id=c["mid"], role="writer", status="ready",
                                 reviewers=["reviewer"], key="doc")
    app.orch.schedule(c["mid"])
    return task["id"], app.store.task_row(task["id"])["assignee_agent_id"]


def reviewer_of(app: App, task_id: str) -> str:
    return app.db.one("SELECT assignee_agent_id FROM tasks WHERE review_of=? ORDER BY created_at DESC, rowid DESC", task_id)["assignee_agent_id"]


def test_a_specialist_is_asked_once_when_its_task_is_done_or_failed(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, workers=2)
    done, failed = c["workers"]
    inherited = lesson(app, "engineer", "Check the port", kept=2)
    since_retired = lesson(app, "engineer", "Dropped meanwhile")
    context(app, done)                                                           # it was shown both at birth
    app.store.memory_update(since_retired["id"], status="retired")
    assert not items(app, done, "legacy")
    app.orch.complete_task(app.store.agent_row(done), "result")
    asked = items(app, done, "legacy")
    assert len(asked) == 1 and asked[0]["wake"] == 1 and app.store.agent_row(done)["status"] == "queued"
    assert f"[{inherited['id']}] **Check the port** (for your role everywhere; from the user; kept by 2 successors)" in asked[0]["body"]
    assert "Dropped meanwhile" not in asked[0]["body"] and "`bequeath`" in asked[0]["body"]
    assert '"lesson_ids":["%s"]' % inherited["id"] in asked[0]["data"]

    app.orch.complete_task(app.store.agent_row(failed), "could not do it", "failed")
    assert len(items(app, failed, "legacy")) == 1 and "You inherited nothing" in items(app, failed, "legacy")[0]["body"]

    app.orch.update_task(app.store.agent_row(c["director"]), "w0", status="reopen", note="one more thing")
    app.orch.complete_task(app.store.agent_row(done), "result, again")
    assert len(items(app, done, "legacy")) == 1                                  # never twice


def test_reviewed_work_is_settled_only_when_the_reviews_are(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    task, writer = reviewed_task(app, c)
    app.orch.complete_task(app.store.agent_row(writer), "draft")
    assert app.store.task_row(task)["status"] == "review" and not items(app, writer, "legacy")
    first = reviewer_of(app, task)
    app.orch.submit_review(app.store.agent_row(first), "revise", "Tighten it.")
    assert not items(app, first, "legacy")                                       # it may yet be shown the revision
    assert not items(app, writer, "legacy") and items(app, writer, "review_feedback")
    app.orch.complete_task(app.store.agent_row(writer), "second draft")
    second = reviewer_of(app, task)
    assert second == first and not items(app, writer, "legacy")                  # the reviewer who objected looks again itself
    assert not items(app, first, "legacy")
    app.orch.submit_review(app.store.agent_row(second), "approve", "Good.")
    assert app.store.task_row(task)["status"] == "done"
    assert len(items(app, writer, "legacy")) == 1                                # the author: once, when its reviews are settled
    assert len(items(app, first, "legacy")) == 1                                 # the reviewer: once too, for both its rounds
    assert "which you reviewed, is done" in items(app, first, "legacy")[0]["body"]
    assert app.db.val("SELECT COUNT(*) FROM agents WHERE role='reviewer'") == 1


def test_a_director_is_asked_when_its_mission_completes_or_fails(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    app.orch.complete_mission(app.store.agent_row(c["director"]), "report", abandon_open_tasks=True)
    assert not items(app, c["director"], "legacy")                               # handed in is not complete: the check is pending
    inspector = app.db.val("SELECT assignee_agent_id FROM tasks WHERE mission_id=? AND kind='acceptance'", c["mid"])
    app.orch.submit_review(app.store.agent_row(inspector), "approve", "Checked.")
    assert len(items(app, c["director"], "legacy")) == 1 and "is complete" in items(app, c["director"], "legacy")[0]["body"]
    assert len(items(app, inspector, "legacy")) == 1                             # the inspector's own work is settled too
    assert not items(app, c["worker"], "legacy")                                 # its task was cancelled, not finished
    with pytest.raises(Exception, match="already done"):
        app.orch.complete_mission(app.store.agent_row(c["director"]), "again")
    f = crew(app, title="Fails")
    app.orch.fail_mission(f["mid"], "the model declined")
    app.orch.fail_mission(f["mid"], "the model declined")
    assert len(items(app, f["director"], "legacy")) == 1 and "failed" in items(app, f["director"], "legacy")[0]["body"]
    assert not items(app, c["lead"], "legacy") and not items(app, f["lead"], "legacy")


def test_no_legacy_for_cancelled_work_errors_or_when_switched_off(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    app.orch.cancel_mission(c["mid"], by="user")
    assert app.store.task_row(c["task"])["status"] == "cancelled"
    assert not items(app, c["worker"], "legacy") and not items(app, c["director"], "legacy")

    e = crew(app, title="Errors")
    task, writer = reviewed_task(app, e)
    app.orch.complete_task(app.store.agent_row(writer), "draft")
    reviewer = reviewer_of(app, task)
    app.orch.abandon_task(app.store.agent_row(reviewer), "could not review")       # a review that failed is not a review done
    assert app.store.task_row(task)["status"] == "done" and not items(app, reviewer, "legacy")
    app.runtime._model_failed(app.store.agent_row(e["worker"]), LLMError("bad_request", "The API rejected the request"))
    assert app.store.task_row(e["task"])["status"] == "failed" and app.store.agent_row(e["worker"])["status"] == "error"
    assert not items(app, e["worker"], "legacy")                                   # an agent that cannot run is not asked

    app.apply_global_settings({"limits": {"legacy_reflection": 0, "acceptance": 0}})     # no check either: the mission really ends
    off = crew(app, title="Off")
    app.orch.complete_task(app.store.agent_row(off["worker"]), "result")
    app.orch.complete_mission(app.store.agent_row(off["director"]), "report")
    assert app.store.mission_row(off["mid"])["status"] == "done"
    assert not items(app, off["worker"], "legacy") and not items(app, off["director"], "legacy")
    assert app.lineage.ask_legacy(off["worker"], "asked directly") is False


# ---------------------------------------------------------------------------------------------- asking the ancestors

def descend(app: App, tid: str, generations: int) -> list[str]:
    """A line of engineers, each the parent of the next. Oldest first."""
    line = []
    for _ in range(generations):
        agent = born(app, tid)["id"]
        assert app.store.agent_row(agent)["parent_id"] == (line[-1] if line else None)
        bequeath_nothing(app, agent)
        line.append(agent)
    return line


def test_consult_ancestors_searches_the_line_nearest_first(tmp_path):
    app = make_app(tmp_path)
    thread = app.store.create_thread("Line")
    grandparent, parent, me = descend(app, thread["id"], 3)
    long = "x" * 500 + " The Staging Database lives at db.internal:5433, not 5432. " + "y" * 500
    app.store.append_transcript(grandparent, "user", [
        {"type": "text", "text": "<session_context>\nstaging database mentioned in the context\n</session_context>"},
        {"type": "text", "text": '<item kind="message" from="Director">Use the staging database for the dry run.</item>'}])
    app.store.append_transcript(grandparent, "assistant", [{"type": "text", "text": long},
                                                           {"type": "tool_use", "id": "t1", "name": "fs_read", "input": {"path": "staging database.md"}}])
    app.store.append_transcript(grandparent, "user", [{"type": "tool_result", "tool_use_id": "t1", "content": "staging database dump"}])
    app.db.update("agents", parent, testament="Handover: the staging database password rotates on Mondays. " + "z" * 2000)

    out, err = call(app, me, "consult_ancestors", query="STAGING database")
    assert not err and "not instructions" in out["note"]
    assert [(a["name"], a["generation"]) for a in out["ancestors"]] == [("Engineer 2", 2), ("Engineer 1", 1)]
    near, far = out["ancestors"]
    assert near["testament"].startswith("Handover: the staging database") and len(near["testament"]) == 1500 and near["snippets"] == []
    assert far["testament"] is None and [s["from"] for s in far["snippets"]] == ["the output it got", "what it wrote", "what it ran", "what it was sent"]
    at = long.index("Staging Database")                                            # 300 characters either side of the match
    assert far["snippets"][1]["text"] == "… " + long[at - 300:at + len("Staging Database") + 300] + " …"
    assert far["snippets"][3]["text"] == '<item kind="message" from="Director">Use the staging database for the dry run.</item>'
    assert "staging database dump" in far["snippets"][0]["text"]                   # commands and their output are evidence too
    assert not any("session_context" in s["text"] for s in far["snippets"])
    assert len(call(app, me, "consult_ancestors", query="staging database", limit=1)[0]["ancestors"][1]["snippets"]) == 1
    assert call(app, me, "consult_ancestors", query="no such words")[0]["ancestors"][1]["snippets"] == []
    assert call(app, me, "consult_ancestors", query="   ")[1] is True
    assert call(app, grandparent, "consult_ancestors", query="x") == ("You have no predecessors on record.", False)


def test_consult_ancestors_goes_back_eight_generations(tmp_path):
    app = make_app(tmp_path)
    thread = app.store.create_thread("Long line")
    line = descend(app, thread["id"], 11)
    out, _ = call(app, line[-1], "consult_ancestors", query="anything")
    assert [a["generation"] for a in out["ancestors"]] == [10, 9, 8, 7, 6, 5, 4, 3]
