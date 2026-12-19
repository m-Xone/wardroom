"""Shared helpers for the memory-hierarchy and lineage tests (not a test module)."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import tools  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.db import dumps, now  # noqa: E402
from wardroom.viewer import LOCAL_USER, Viewer  # noqa: E402

from test_pipeline import until  # noqa: E402


def call(app: App, agent_id: str, name: str, **args):
    """Run one tool call the way the runtime does. Returns (result, is_error); JSON results are parsed."""
    text, is_error = asyncio.run(tools.execute(app, app.store.agent_row(agent_id), name, args))
    try:
        return json.loads(text), is_error
    except ValueError:
        return text, is_error


def crew(app: App, role: str = "engineer", title: str = "Crew", tid: str | None = None, workers: int = 1) -> dict:
    """A running mission with a director and `workers` specialists of `role`, each on a running task. No runtime."""
    if tid is None:
        thread = app.store.create_thread(title)
        tid = thread["id"]
    lead = app.store.thread_row(tid)["lead_agent_id"]
    mission = app.orch.submit(tid, f"{title} mission", "brief", lead)
    director = app.store.create_agent(tid, "director", mission_id=mission["id"])
    app.db.update("missions", mission["id"], status="running", director_agent_id=director["id"], started_at=now())
    out = {"tid": tid, "lead": lead, "mid": mission["id"], "director": director["id"], "workers": [], "tasks": []}
    for i in range(workers):
        task = app.store.create_task(tid, f"Work {i}", mission_id=mission["id"], role=role, status="running", key=f"w{i}")
        worker = app.store.create_agent(tid, role, mission_id=mission["id"], task_id=task["id"])
        app.db.update("tasks", task["id"], assignee_agent_id=worker["id"])
        out["workers"].append(worker["id"])
        out["tasks"].append(task["id"])
    out["worker"], out["task"] = out["workers"][0], out["tasks"][0]
    return out


def close_mission(app: App, c: dict, report: str = "report") -> str:
    """The director hands its report in, abandoning whatever is still open, and the independent inspector accepts
    it, so that the mission is really over. Returns the inspector's id."""
    app.orch.complete_mission(app.store.agent_row(c["director"]), report, abandon_open_tasks=True)
    inspector = app.db.val("SELECT assignee_agent_id FROM tasks WHERE mission_id=? AND kind='acceptance' "
                           "ORDER BY created_at DESC, rowid DESC", c["mid"])
    app.orch.submit_review(app.store.agent_row(inspector), "approve", "Checked against the brief.")
    assert app.store.mission_row(c["mid"])["status"] == "done"
    return inspector


def lesson(app: App, role: str, title: str, scope: str = "family", thread_id: str | None = None, kept: int = 0,
           dropped: int = 0, last_generation: int | None = None, content: str = "content", **extra) -> dict:
    """A lesson written by the user, with a track record set directly."""
    obj = app.store.memory_create(kind="lesson", scope=scope, role=role, title=title, content=content,
                                  thread_id=thread_id, **extra)
    if kept or dropped or last_generation:
        app.db.update("memory", obj["id"], stats=dumps({"kept": kept, "dropped": dropped, "last_generation": last_generation}))
    return app.store.memory_obj(app.store.memory_row(obj["id"]))


def families(app: App):
    """The family views, as the API gives them to the user."""
    return Viewer(app, LOCAL_USER).lineage


def memory(app: App, memory_id: str) -> dict:
    return app.store.memory_obj(app.store.memory_row(memory_id))


def history(app: App, memory_id: str) -> list[str]:
    return [e["op"] for e in app.store.memory_history(memory_id)]


def state(app: App, agent_id: str) -> dict:
    return app.store.agent_state(agent_id)


def first_message(app: App, agent_id: str) -> str:
    """The session context an agent was given: the first text block of its transcript."""
    row = app.db.one("SELECT content FROM transcript WHERE agent_id=? ORDER BY seq LIMIT 1", agent_id)
    return json.loads(row["content"])[0]["text"]


def items(app: App, agent_id: str, kind: str | None = None) -> list[dict]:
    rows = app.db.all("SELECT * FROM inbox WHERE agent_id=? ORDER BY id", agent_id)
    return [r for r in rows if kind is None or r["kind"] == kind]


async def settled(app: App, timeout: float = 40.0) -> None:
    """Every turn has ended and no agent has work waiting: legacy reflections included."""
    def quiet() -> bool:
        return not app.runtime.turns and not app.store.wakeable_agents() and \
            not app.db.val("SELECT COUNT(*) FROM agents WHERE status IN ('running','queued')")
    await until(quiet, timeout=timeout, what="the system to settle")


async def http(api, method: str, path: str, body: dict | None = None, query: str = "") -> tuple[int, object]:
    """One request through the real ASGI app (middleware, routing, error handlers), without a server."""
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path,
             "raw_path": path.encode(), "query_string": query.encode(), "root_path": "", "scheme": "http",
             "headers": [(b"host", b"localhost:7700"), (b"content-type", b"application/json")],
             "server": ("localhost", 7700), "client": ("127.0.0.1", 50000)}
    inbound = [{"type": "http.request", "body": json.dumps(body).encode() if body is not None else b"", "more_body": False}]
    outbound: list[dict] = []

    async def receive():
        if inbound:
            return inbound.pop(0)
        await asyncio.sleep(3600)

    async def send(message):
        outbound.append(message)

    await api(scope, receive, send)
    status = next(m["status"] for m in outbound if m["type"] == "http.response.start")
    raw = b"".join(m.get("body", b"") for m in outbound if m["type"] == "http.response.body")
    return status, json.loads(raw) if raw else None
