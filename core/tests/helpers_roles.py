"""Shared helpers for the tests of how work is divided between agents: acceptance, continuity, review rounds, solo
orders, roles and capabilities (not a test module). They drive the orchestrator directly, without the runtime."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402

from helpers_lineage import call, crew, items  # noqa: E402,F401  (re-exported)

BRIEF = "BRIEF-7Q: build a tide calculator that prints a table for a given date."
REPORT = "REPORT-4K: the tide calculator is built and prints the table."


def agent(app: App, agent_id: str) -> dict:
    return app.store.agent_row(agent_id)


def task(app: App, mission_id: str, key: str) -> dict:
    row = app.db.one("SELECT * FROM tasks WHERE mission_id=? AND key=?", mission_id, key)
    assert row, f"no task {key}"
    return row


def assignee(app: App, mission_id: str, key: str) -> dict:
    """The agent that holds task `key` (fresh from the database)."""
    holder = task(app, mission_id, key)["assignee_agent_id"]
    assert holder, f"task {key} has no assignee"
    return agent(app, holder)


def mission(app: App, mission_id: str) -> dict:
    return app.store.mission_obj(mission_id)


def briefed_crew(app: App, **kw) -> dict:
    """A crew (helpers_lineage.crew) whose mission has a brief that can be recognised wherever it is quoted."""
    c = crew(app, **kw)
    app.db.update("missions", c["mid"], brief=BRIEF)
    return c


def spec(key: str, role: str = "engineer", **extra) -> dict:
    return {"key": key, "title": f"Task {key}", "description": f"DESCRIPTION-OF-{key}", "role": role, **extra}


def plan(app: App, c: dict, *specs: dict) -> list[dict]:
    return app.orch.plan_tasks(agent(app, c["director"]), list(specs))


def finish(app: App, c: dict, result: str = "RESULT") -> None:
    """Every specialist the crew helper created hands in its task."""
    for worker in c["workers"]:
        app.orch.complete_task(agent(app, worker), f"{result} of {agent(app, worker)['name']}")


def hand_in(app: App, c: dict, report: str = REPORT, **kw) -> dict:
    return app.orch.complete_mission(agent(app, c["director"]), report, **kw)


def inspect(app: App, c: dict, round_no: int, verdict: str, findings: str) -> str:
    """The inspector of check `round_no` delivers its verdict. Returns its agent id."""
    inspector = assignee(app, c["mid"], f"accept.{round_no}")
    app.orch.submit_review(inspector, verdict, findings)
    return inspector["id"]


def quiet(app: App, c: dict) -> None:
    """Everyone on the mission has read its queue and gone to sleep long ago (what the watchdog looks for)."""
    app.db.run("UPDATE inbox SET delivered_at='2020-01-01T00:00:00.000Z' WHERE delivered_at IS NULL AND agent_id IN "
               "(SELECT id FROM agents WHERE mission_id=?)", c["mid"])
    app.db.run("UPDATE agents SET last_active_at='2020-01-01T00:00:00.000Z' WHERE mission_id=?", c["mid"])
    app.db.run("UPDATE agents SET status='waiting' WHERE mission_id=? AND status NOT IN ('error','retired')", c["mid"])


def patrol(app: App, c: dict, rounds: int) -> None:
    for _ in range(rounds):
        app.orch.watchdog()
        quiet(app, c)


def last(app: App, agent_id: str, kind: str) -> dict:
    found = items(app, agent_id, kind)
    assert found, f"no {kind} item for {agent_id}"
    return found[-1]


def acceptance_states(app: App, mission_id: str) -> list[str | None]:
    """The acceptance state carried by each `mission.updated` event, with repeats collapsed."""
    out: list[str | None] = []
    for e in app.db.all("SELECT data FROM events WHERE type='mission.updated' ORDER BY id"):
        m = json.loads(e["data"])["mission"]
        if m["id"] != mission_id:
            continue
        state = (m["acceptance"] or {}).get("state")
        if not out or out[-1] != state:
            out.append(state)
    return out


def reviewed(app: App, c: dict, key: str = "doc", reviewers: tuple = ("reviewer",), role: str = "writer", **extra) -> tuple[str, str]:
    """Plan a task that has reviewers. Returns (task id, the id of the fresh agent it was given to)."""
    plan(app, c, spec(key, role, reviewers=list(reviewers), **extra))
    row = task(app, c["mid"], key)
    assert row["status"] == "running" and row["assignee_agent_id"]
    return row["id"], row["assignee_agent_id"]


def review(app: App, c: dict, key: str, verdict: str, findings: str = "") -> str:
    """The reviewer holding review task `key` (e.g. 'doc.r1.reviewer') delivers its verdict. Returns its agent id."""
    reviewer = assignee(app, c["mid"], key)
    app.orch.submit_review(reviewer, verdict, findings or f"FINDINGS-{key}-{verdict}")
    return reviewer["id"]


def solo(app: App, role: str = "engineer", title: str = "Solo order", start: bool = True, **kw) -> dict:
    """A solo order, dispatched. Returns {tid, lead, mid, task, worker}."""
    thread = app.store.create_thread(title)
    m = app.orch.submit(thread["id"], title, BRIEF, thread["lead_agent_id"], mode="solo", role=role, **kw)
    out = {"tid": thread["id"], "lead": thread["lead_agent_id"], "mid": m["id"], "director": None, "workers": []}
    if start:
        app.orch.tick()
        row = task(app, m["id"], "solo")
        out.update(task=row["id"], worker=row["assignee_agent_id"], workers=[row["assignee_agent_id"]])
    return out
