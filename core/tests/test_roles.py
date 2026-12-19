"""The roster: which roles a director or a solo order can ask for, what the retired roles still do for agents that
hold them, and what the settings API says about each."""
from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config, prompts, tools  # noqa: E402
from wardroom.api import create_app  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.llm import MockProvider  # noqa: E402
from wardroom.orch_common import OrchestrationError  # noqa: E402
from wardroom.db import LOCAL  # noqa: E402

from helpers_lineage import families, http, lesson, settled  # noqa: E402
from helpers_roles import agent, assignee, briefed_crew, call, plan, spec, task  # noqa: E402
from test_pipeline import assert_valid_transcript, make_app, run  # noqa: E402

WORKING = ["researcher", "analyst", "architect", "engineer", "designer", "writer", "tester"]
REVIEW = ["reviewer", "challenger", "fact_checker"]


def test_the_roster_offers_working_and_review_roles_and_nothing_else():
    assert prompts.WORKING_ROLE_IDS == WORKING and prompts.REVIEW_ROLE_IDS == REVIEW
    assert prompts.READ_ONLY_ROLE_IDS == [*REVIEW, "inspector"] and prompts.CREW_ROLE_IDS == WORKING + REVIEW
    assert list(prompts.ROLES) == ["director", *WORKING, *REVIEW, "inspector", "planner", "creator"]
    roster = prompts.roster_text()
    offered = [line.split("`")[1] for line in roster.splitlines() if line.startswith("- `")]
    assert offered == WORKING + REVIEW                             # no inspector, no director, no retired role
    assert roster.index("Working roles") < roster.index("- `researcher`") < roster.index("Review roles") < roster.index("- `reviewer`")
    for hidden in ("inspector", "planner", "creator", "director"):
        assert hidden not in roster.lower(), hidden
    # The tool schemas offer the same, and are the same text for every agent.
    plan_schema = tools.REGISTRY["plan_tasks"].properties["tasks"]["items"]["properties"]
    assert plan_schema["role"]["enum"] == WORKING + REVIEW and plan_schema["reviewers"]["items"]["enum"] == REVIEW
    assert "assign_to" in plan_schema and "abandon_open_tasks" in tools.REGISTRY["complete_mission"].properties
    order = tools.REGISTRY["submit_work_order"].properties
    assert order["mode"]["enum"] == ["crew", "solo"] and order["reviewers"]["items"]["enum"] == REVIEW and "done_when" in order
    assert all(role in order["role"]["description"] for role in WORKING) and "enum" not in order["role"]
    assert not any(word in str(tools.tool_list(kind)) for kind in ("crew", "lead") for word in ("planner", "creator"))
    # Every role has a prompt in two cached blocks, the retired ones included.
    for role, r in prompts.ROLES.items():
        blocks = prompts.system_blocks(role)
        assert blocks[0] == prompts.CREW_COMMON and blocks[1].startswith(f"# Your role: {r.label}\n") and len(blocks[1]) > 300, role
    assert prompts.system_blocks("wizard") == [prompts.CREW_COMMON, "# Your role: Wizard\n"]      # an unknown role does not crash


def test_the_prompts_say_what_each_role_owes_and_what_changed():
    text = {role: r.prompt for role, r in prompts.ROLES.items()}
    for role in ("researcher", "analyst", "architect", "engineer", "designer", "writer", "tester"):
        assert "Done is" in text[role] or "it is not done until" in text[role], role       # what done looks like
        assert "Do not" in text[role], role                                               # what it must not do
    assert "the plan of approach" in text["director"] and "risks with their mitigations" in text["architect"]     # the planner's work
    assert "copy" in text["writer"] and "names" in text["writer"]
    assert "from a clean start" in text["tester"] and "Do not fix what you find" in text["tester"]
    assert "the thing itself" in text["designer"]
    for role in ("reviewer", "challenger", "fact_checker"):
        assert "which closes the task as failed" in text[role] and "re-plan" in text[role], role      # what reject does now
        assert "cannot change the work" in text[role] and "only if the revision itself introduced it" in text[role], role
    assert "You took no part in the work" in text["inspector"] and "\"Done when\"" in text["inspector"] and "`reject`" not in text["inspector"]
    for expected in ("`assign_to`", "A tester is worth it when", "`abandon_open_tasks`", "`acceptance_feedback`", "After two inspections"):
        assert expected in text["director"], expected
    for expected in ("three ways", "Do it yourself", "`mode: \"solo\"`", "`mode: \"crew\"`", "`done_when`", "It is expected for a crew mission",
                     "anything tool-heavy that would otherwise fill your own context", "several specialists, parallel effort or independent review"):
        assert expected in prompts.LEAD_SYSTEM, expected
    assert "planners" not in prompts.LEAD_SYSTEM and "creators" not in prompts.LEAD_SYSTEM
    for expected in ("`review_request`", "`acceptance_feedback`", "read and run but cannot change the workspace", "with no director"):
        assert expected in prompts.CREW_COMMON, expected


def test_the_scripted_lead_says_what_its_order_actually_set_in_motion(tmp_path):
    app = make_app(tmp_path)
    lead = app.store.create_thread("Orders")["lead_agent_id"]

    def said(**order) -> str:
        """File an order through the real tool, then let the scripted lead speak on its result."""
        text, is_error = asyncio.run(tools.execute(app, agent(app, lead), "submit_work_order", {"title": "T", "brief": "B", **order}))
        reply, calls = MockProvider(delay=0)._lead({"tool_results": [{"name": "submit_work_order", "content": text, "is_error": is_error}], "inbox": []})
        assert calls == []
        return reply

    crew_reply, solo_reply = said(), said(mode="solo", role="engineer")
    assert crew_reply == "That's real work, so I've put it on the work queue as a mission. A director will staff a crew; I'll report back when it lands."
    assert "solo order" in solo_reply and "one specialist" in solo_reply and "no director" in solo_reply and "reports straight back to me" in solo_reply
    assert "staff a crew" not in solo_reply and "work queue" in solo_reply
    refused = said(mode="solo", role="planner")                    # nothing was filed, and it does not say otherwise
    assert refused.startswith("I could not put that on the work queue") and "`architect`" in refused
    assert [m["mode"] for m in app.db.all("SELECT data FROM missions ORDER BY created_at") for m in [json.loads(m["data"])]] == ["crew", "solo"]


def test_plans_refuse_the_retired_and_reserved_roles_and_name_the_replacement(tmp_path):
    app = make_app(tmp_path)
    c = briefed_crew(app)
    for bad, why in ((spec("x", "planner"), "'planner' is retired and no longer staffed. Use `architect` instead"),
                     (spec("x", "creator"), "Use `designer` (interfaces, visuals, interaction) or `writer` (copy and naming) instead"),
                     (spec("x", "inspector"), "staffed only by the system"), (spec("x", "director"), "unknown role 'director'"),
                     (spec("x", "wizard"), "unknown role 'wizard'. Valid roles: researcher, analyst"),
                     (spec("x", reviewers=["inspector"]), "staffed only by the system"),
                     (spec("x", reviewers=["planner"]), "is retired"), (spec("x", reviewers=["engineer"]), "'engineer' is not a review role"),
                     (spec("accept.1"), "reserved for the system"), (spec("solo"), "reserved for the system")):
        with pytest.raises(OrchestrationError) as refused:
            plan(app, c, spec("fine"), bad)
        assert why in str(refused.value), (bad, str(refused.value))
    text, err = call(app, c["director"], "plan_tasks", tasks=[spec("x", "planner")])              # and through the tool
    assert err and "Use `architect` instead" in text
    assert app.db.val("SELECT COUNT(*) FROM tasks WHERE mission_id=?", c["mid"]) == 1
    for role in WORKING + REVIEW:                                  # everything on the roster can be planned
        plan(app, c, spec(f"ok-{role}", role))
        assert assignee(app, c["mid"], f"ok-{role}")["role"] == role
    assert assignee(app, c["mid"], "ok-tester")["name"] == "Tester 1" and assignee(app, c["mid"], "ok-designer")["name"] == "Designer 1"


def test_an_agent_that_already_holds_a_retired_role_keeps_working(tmp_path):
    async def scenario(app: App):
        c = briefed_crew(app)
        lesson(app, "planner", "Plans rot", kept=1)
        olds = {}
        for role in ("planner", "creator"):                        # as a database from before the roles were retired has them
            row = app.store.create_task(c["tid"], f"Old {role} task", mission_id=c["mid"], role=role, status="ready", key=f"old-{role}")
            app.orch.schedule(c["mid"])
            olds[role] = assignee(app, c["mid"], f"old-{role}")
            assert olds[role]["role"] == role and row["id"] == olds[role]["task_id"]
        assert (olds["planner"]["name"], olds["creator"]["name"]) == ("Planner 1", "Creator 1")
        # They run on the scripted model like anyone: a turn, a hand-off, a legacy.
        await settled(app)
        for role, old in olds.items():
            assert task(app, c["mid"], f"old-{role}")["status"] == "done", role
            assert_valid_transcript(app, old["id"])
            assert app.store.agent_state(old["id"]).get("bequeathed_at") and agent(app, old["id"])["status"] == "idle"
        # The role's rights are its replacement's: an old planner may write files, like an architect, and no more.
        planner = agent(app, olds["planner"]["id"])
        text, is_error = await tools.execute(app, planner, "fs_write", {"path": "plan.md", "content": "# Plan"})
        assert not is_error and (app.cfg.workspace(c["tid"]) / "plan.md").is_file()
        text, is_error = await tools.execute(app, planner, "deploy_app", {"name": "demo-app", "source_dir": ".", "kind": "static"})
        assert is_error and "`deploy_app` is not for your role" in text and "The Planner role may not deploy apps" in text
        assert tools.refusal("creator", "deploy_app") is None and tools.refusal("planner", "sandbox_create") is not None
        # Its family is still readable, with its lessons, and a newborn would still be shown them.
        family = families(app).family("planner")
        assert (family["label"], [a["name"] for a in family["agents"]]) == ("Planner", ["Planner 1"])
        assert "Plans rot" in [m["title"] for m in family["lessons"]]
        listed = {f["role"]: f for f in families(app).families()["families"]}
        assert listed["planner"]["agents"] == 1 and listed["creator"]["agents"] == 1 and listed["tester"]["agents"] == 0
        assert app.store.memory_create(kind="lesson", scope="family", role="creator", title="Still valid", content="x")["role"] == "creator"
        assert app.store.agent_obj(olds["creator"]["id"])["role"] == "creator" and app.store.model_for_role("planner", LOCAL)[0]
        # It can still be reached by name, and wakes like any agent.
        turns = agent(app, olds["planner"]["id"])["turns"]
        assert app.orch.send(agent(app, c["director"]), "Planner 1", "One question about your plan.")["delivered_to"] == ["Planner 1"]
        await settled(app)
        after = agent(app, olds["planner"]["id"])
        assert (after["turns"], after["error"], after["status"]) == (turns + 1, None, "idle")
        assert_valid_transcript(app, after["id"])
    run(tmp_path, scenario)


def test_settings_list_every_role_with_its_kind_and_whether_it_is_retired(tmp_path):
    api = create_app(replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="docker-not-installed-for-tests",
                             stoa_url="http://127.0.0.1:1"))

    async def scenario():
        status, settings = await http(api, "GET", "/api/settings")
        assert status == 200
        roles = settings["roles"]
        assert all(set(r) == {"id", "label", "description", "kind", "legacy"} for r in roles)
        assert [r["id"] for r in roles] == ["lead", "director", *WORKING, *REVIEW, "inspector", "planner", "creator"]
        kinds = {r["id"]: r["kind"] for r in roles}
        assert {k for k, v in kinds.items() if v == "system"} == {"lead", "director"}
        assert {k for k, v in kinds.items() if v == "review"} == {*REVIEW, "inspector"}
        assert {k for k, v in kinds.items() if v == "working"} == {*WORKING, "planner", "creator"}
        assert {r["id"] for r in roles if r["legacy"]} == {"planner", "creator"}
        assert "Legacy role" in next(r["description"] for r in roles if r["id"] == "planner")
        assert settings["limits"]["acceptance"] == 1
        status, settings = await http(api, "PATCH", "/api/settings", {"limits": {"acceptance": 0}})
        assert status == 200 and settings["limits"]["acceptance"] == 0
        # A per-role model can still be set for every role, the retired and the system-staffed ones included.
        status, settings = await http(api, "PATCH", "/api/settings", {"defaults": {"role_models": {"inspector": "sonnet", "planner": "haiku"}}})
        assert status == 200 and set(settings["defaults"]["role_models"]) == {"inspector", "planner"}
    asyncio.run(scenario())
