"""Continuity and what agents leave behind: an agent that holds several tasks over a mission is asked for its
lessons when its work is really settled, its additions to the estate are budgeted, and follow-up work meant for an
agent that can no longer take it goes to a fresh one. Driven without the runtime."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402
from wardroom.llm import LLMError  # noqa: E402
from wardroom.db import LOCAL  # noqa: E402

from helpers_lineage import lesson, state  # noqa: E402
from helpers_roles import BRIEF, agent, assignee, briefed_crew, call, hand_in, items, last, plan, spec, task  # noqa: E402
from test_pipeline import make_app  # noqa: E402


def done(app: App, agent_id: str, result: str = "result") -> None:
    app.orch.complete_task(agent(app, agent_id), result)


def asked(app: App, agent_id: str) -> int:
    return len(items(app, agent_id, "legacy"))


def test_an_agent_is_asked_for_lessons_when_no_more_work_is_queued_for_it(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app, workers=2)
    first, second = c["workers"]

    # Nothing queued when its task settles: asked. It is then given a follow-up, and asked again when that settles.
    done(app, first)
    assert asked(app, first) == 1 and state(app, first)["legacy_asked"] == c["tasks"][0]
    plan(app, c, spec("a2", assign_to="Engineer 1"))
    done(app, first)
    assert asked(app, first) == 2 and state(app, first)["legacy_requests"] == 2
    assert "task a2 is done" in last(app, first, "legacy")["body"] and "`bequeath` once" in last(app, first, "legacy")["body"]
    assert state(app, first)["legacy_subjects"] == [c["tasks"][0], task(app, c["mid"], "a2")["id"]]

    # A chain is already planned for it when its task settles: it is asked once, at the end of the chain.
    plan(app, c, spec("b2", assign_to="Engineer 2", depends_on=["w1"]), spec("b3", assign_to="Engineer 2", depends_on=["b2"]))
    done(app, second)
    assert asked(app, second) == 0 and state(app, second)["legacy_deferred"] == c["tasks"][1]
    assert agent(app, second)["task_id"] == task(app, c["mid"], "b2")["id"]
    done(app, second)
    assert asked(app, second) == 0 and agent(app, second)["task_id"] == task(app, c["mid"], "b3")["id"]
    done(app, second)
    assert asked(app, second) == 1 and "task b3 is done" in last(app, second, "legacy")["body"]
    assert state(app, second)["legacy_deferred"] is None and state(app, second)["legacy_requests"] == 1

    # The same task settling again (reopened by the director) is not a reason to ask again.
    app.orch.update_task(agent(app, c["director"]), "b3", status="reopen", note="once more")
    done(app, second)
    assert asked(app, second) == 1


def test_a_follow_up_that_never_comes_does_not_cost_the_agent_its_legacy(tmp_path):
    app = make_app(tmp_path)
    app.apply_global_settings({"limits": {"acceptance": 0}})       # the report is delivered when it is handed in
    c = briefed_crew(app, workers=2)
    cancelled, abandoned = c["workers"]
    plan(app, c, spec("gate"))                                     # something the follow-ups wait on
    plan(app, c, spec("c2", assign_to="Engineer 1", depends_on=["gate"]), spec("d2", assign_to="Engineer 2", depends_on=["gate"]))
    done(app, cancelled)
    done(app, abandoned)
    assert asked(app, cancelled) == 0 and asked(app, abandoned) == 0                # both have more work planned

    app.orch.update_task(agent(app, c["director"]), "c2", status="cancelled")        # the director calls one off
    assert asked(app, cancelled) == 1 and asked(app, abandoned) == 0
    body = last(app, cancelled, "legacy")["body"]
    assert "task w0 is done" in body and "follow-up work planned for you was called off" in body
    assert state(app, cancelled)["legacy_deferred"] is None

    out = hand_in(app, c, abandon_open_tasks=True)                 # the mission ends with the other still queued
    assert out["status"] == "done" and task(app, c["mid"], "d2")["status"] == "cancelled"
    assert asked(app, abandoned) == 1 and "task w1 is done" in last(app, abandoned, "legacy")["body"]
    assert asked(app, cancelled) == 1                              # and nobody is asked twice
    assert not items(app, assignee(app, c["mid"], "gate")["id"], "legacy")           # cancelled work earns no request


def test_additions_to_the_estate_are_budgeted_per_request(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    worker = c["worker"]
    kept = lesson(app, "engineer", "Inherited")
    add = lambda n: {"action": "add", "scope": "family", "title": f"Lesson {n}", "content": "What a successor would get wrong."}
    mine = lambda: sorted(m["title"] for m in app.store.memory_list(LOCAL, scope="family", role="engineer") if m["author"])

    # Never asked: three additions in all, however many calls they are spread over.
    out, err = call(app, worker, "bequeath", lessons=[add(1), add(2)])
    assert not err and len(out["recorded"]) == 2 and out["refused"] == []
    out, err = call(app, worker, "bequeath", lessons=[add(3), add(4), {"action": "keep", "id": kept["id"]}])
    assert not err and [(r["action"], r["title"]) for r in out["recorded"]] == [("add", "Lesson 3"), ("keep", "Inherited")]
    assert len(out["refused"]) == 1 and out["refused"][0]["title"] == "Lesson 4"       # refused entry by entry, the rest applied
    for expected in ("already added 3 lessons", "allowance is 3", "3 if you were never asked"):
        assert expected in out["refused"][0]["reason"], expected
    assert mine() == ["Lesson 1", "Lesson 2", "Lesson 3"] and state(app, worker)["bequest"] == {"added": 3, "kept": 1}

    # Asked once: the allowance is still three, so nothing more.
    done(app, worker)
    assert asked(app, worker) == 1 and state(app, worker)["legacy_requests"] == 1
    out, _ = call(app, worker, "bequeath", lessons=[add(5), {"action": "revise", "id": kept["id"], "content": "Sharper."}])
    assert [r["action"] for r in out["recorded"]] == ["revise"] and "allowance is 3" in out["refused"][0]["reason"]

    # Asked a second time (it settled another task): three more, six in all, and no further.
    plan(app, c, spec("more", assign_to="Engineer 1"))
    done(app, worker)
    assert asked(app, worker) == 2
    out, _ = call(app, worker, "bequeath", lessons=[add(5), add(6), add(7)])
    assert len(out["recorded"]) == 3 and out["refused"] == []
    out, _ = call(app, worker, "bequeath", lessons=[add(8)])
    assert out["recorded"] == [] and "allowance is 6" in out["refused"][0]["reason"] and "(2 so far)" in out["refused"][0]["reason"]
    assert mine() == [f"Lesson {n}" for n in (1, 2, 3, 5, 6, 7)] and state(app, worker)["bequest"]["added"] == 6
    assert "Inherited" in [m["title"] for m in app.store.memory_list(LOCAL, scope="family", role="engineer")]     # nothing was pushed out

    # A request to hand a seat over counts as a request too.
    director = c["director"]
    for n in range(3):
        assert not call(app, director, "bequeath", lessons=[{**add(n), "title": f"Director lesson {n}"}])[0]["refused"]
    assert "allowance is 3" in call(app, director, "bequeath", lessons=[{**add(9), "title": "One too many"}])[0]["refused"][0]["reason"]
    app.lineage.retire_by_user(director)
    assert state(app, director)["legacy_requests"] == 1            # the first request it ever received: still three
    assert call(app, director, "bequeath", lessons=[{**add(9), "title": "One too many"}], testament="t" * 240)[0]["refused"]
    assert agent(app, director)["status"] == "retired"            # the hand-over itself is not held up by a refused lesson


def test_a_follow_up_for_an_agent_that_cannot_take_it_goes_to_a_fresh_one(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    worker = c["worker"]
    plan(app, c, spec("f1", assign_to="Engineer 1"))               # queued behind w0
    # The agent stops on an error it cannot get past: its task fails, and the follow-up must not wait for it for ever.
    app.runtime._model_failed(agent(app, worker), LLMError("bad_request", "The API rejected the request: boom"))
    assert agent(app, worker)["status"] == "error" and task(app, c["mid"], "w0")["status"] == "failed"
    f1 = task(app, c["mid"], "f1")
    stand_in = assignee(app, c["mid"], "f1")
    assert f1["status"] == "running" and stand_in["id"] != worker and stand_in["name"] == "Engineer 2" and stand_in["turns"] == 0
    assert app.store.task_obj(f1)["assign_to"] is None and agent(app, worker)["task_id"] == c["task"]
    body = last(app, stand_in["id"], "task_assignment")["body"]
    assert BRIEF in body and "# Mission:" in body                  # a fresh agent needs the whole brief
    assert "follows on from earlier work by Engineer 1, who was meant to carry it on but is not available" in body
    assert not items(app, worker, "task_assignment") and not items(app, worker, "legacy")

    # The same when the agent is gone altogether by the time the task is ready.
    c2 = briefed_crew(app, title="Gone")
    plan(app, c2, spec("g1", assign_to=agent(app, c2["worker"])["name"]))
    app.db.run("DELETE FROM agents WHERE id=?", c2["worker"])
    app.db.update("tasks", c2["task"], status="done", assignee_agent_id=None)
    app.orch.schedule(c2["mid"])
    g1 = assignee(app, c2["mid"], "g1")
    assert g1["id"] != c2["worker"] and "an agent that no longer exists, who was meant to carry it on" in last(app, g1["id"], "task_assignment")["body"]
