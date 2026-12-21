"""One corrupt row must not break a listing. `tasks.data` and `missions.data` are written only by our own code, so
this is defensive: on the read paths the API and the event stream use, a value that is not a JSON object reads as an
empty one, with one warning. On write paths the error surfaces, and the bad value is never silently replaced."""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.store import DEFAULT_LIMITS  # noqa: E402
from wardroom import config  # noqa: E402
from wardroom.api import create_app  # noqa: E402
from wardroom.store import data_object  # noqa: E402

from helpers_lineage import crew, http  # noqa: E402

GARBAGE = ["not json at all {", "[1, 2, 3]", '"a string"', "42", "null", '{"unterminated": ']


def make_api(tmp_path: Path):
    api = create_app(replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="docker-not-installed-for-tests",
                             stoa_url="http://127.0.0.1:1"))
    return api, api.state.core


def warnings(caplog, what: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and what in r.getMessage()]


def test_the_reader_itself(caplog):
    with caplog.at_level(logging.WARNING, logger="wardroom"):
        assert data_object('{"a": 1}', "row one") == {"a": 1} and data_object("", "row one") == {} and data_object(None, "row one") == {}
        assert not caplog.records                                   # a proper object, or nothing at all, is not worth a word
        for n, bad in enumerate(GARBAGE):
            assert data_object(bad, f"row {n}") == {}
            assert data_object(bad, f"row {n}") == {}               # read again: the same answer, and no second warning
        assert [r.getMessage() for r in caplog.records] == [
            f"row {n} holds data that is not a JSON object; reading it as empty" for n in range(len(GARBAGE))]


@pytest.mark.parametrize("bad", GARBAGE)
def test_a_task_whose_data_is_garbage_still_reads(tmp_path, caplog, bad):
    api, app = make_api(tmp_path)
    c = crew(app, workers=2)
    broken, sound = c["tasks"]
    app.db.update("tasks", sound, data=json.dumps({"assign_to": c["workers"][1]}))
    app.db.update("tasks", broken, data=bad)                       # written straight into the row, behind the store's back

    async def read():
        with caplog.at_level(logging.WARNING, logger="wardroom"):
            obj = app.store.task_obj(app.store.task_row(broken))
            assert obj["assign_to"] is None and (obj["id"], obj["key"], obj["status"]) == (broken, "w0", "running")
            status, activity = await http(api, "GET", f"/api/threads/{c['tid']}/activity")
            assert status == 200
            listed = {t["id"]: t for t in activity["tasks"]}
            assert listed[broken]["assign_to"] is None and listed[sound]["assign_to"] == c["workers"][1]     # the row beside it is untouched
            status, _ = await http(api, "GET", f"/api/threads/{c['tid']}/activity")
            assert status == 200
            # The event stream: a change to the row is announced with the object as it reads.
            before = app.db.val("SELECT COALESCE(MAX(id), 0) FROM events")
            app.store.set_task(broken, title="Work 0, renamed")
            event = app.db.one("SELECT data FROM events WHERE id > ? AND type='task.updated' ORDER BY id", before)
            assert json.loads(event["data"])["task"]["title"] == "Work 0, renamed" and json.loads(event["data"])["task"]["assign_to"] is None
        assert len(warnings(caplog, f"task {broken}")) == 1 and not warnings(caplog, f"task {sound}")       # once, however often it is read

    asyncio.run(read())
    assert app.db.val("SELECT data FROM tasks WHERE id=?", broken) == bad      # reading it, and renaming it, did not "repair" it
    # A write that depends on the data does not paper over it: the hand-in to review reads the task's data to
    # write it back, and must fail with the row left as it is.
    app.db.update("tasks", broken, reviewers='["reviewer"]')
    with pytest.raises(Exception):
        app.orch.complete_task(app.store.agent_row(c["workers"][0]), "result")
    row = app.store.task_row(broken)
    assert (row["status"], row["data"], row["result"]) == ("running", bad, None)


@pytest.mark.parametrize("bad", GARBAGE)
def test_a_mission_whose_data_is_garbage_still_reads(tmp_path, caplog, bad):
    api, app = make_api(tmp_path)
    c = crew(app)
    other = crew(app, title="Sound")
    app.db.update("missions", c["mid"], data=bad)

    async def read():
        with caplog.at_level(logging.WARNING, logger="wardroom"):
            obj = app.store.mission_obj(c["mid"])
            assert (obj["mode"], obj["role"], obj["budget_usd"], obj["hold"], obj["acceptance"], obj["done_when"]) == \
                ("crew", None, 0, None, None, None)
            assert (obj["id"], obj["status"], obj["director_agent_id"], obj["counts"]["tasks"]) == (c["mid"], "running", c["director"], 1)
            status, one = await http(api, "GET", f"/api/missions/{c['mid']}")
            assert status == 200 and one["mode"] == "crew" and one["acceptance"] is None
            status, everything = await http(api, "GET", "/api/activity")
            assert status == 200 and {m["id"]: m["budget_usd"] for m in everything["missions"]} == {c["mid"]: 0, other["mid"]: DEFAULT_LIMITS["mission_budget_usd"]}
            status, activity = await http(api, "GET", f"/api/threads/{c['tid']}/activity")
            assert status == 200 and [m["id"] for m in activity["missions"]] == [c["mid"]]
            # The event stream: a task of the mission changing announces the mission too.
            before = app.db.val("SELECT COALESCE(MAX(id), 0) FROM events")
            app.store.set_task(c["task"], title="renamed")
            types = [e["type"] for e in app.db.all("SELECT type FROM events WHERE id > ? ORDER BY id", before)]
            assert types == ["task.updated", "mission.updated"]
        assert len(warnings(caplog, f"mission {c['mid']}")) == 1 and not warnings(caplog, f"mission {other['mid']}")

    asyncio.run(read())
    # Write paths do not swallow it. Changing the mission's data means reading it first, and that fails loudly,
    # leaving the row exactly as it was; so does anything that would act on the mission.
    for write in (lambda: app.store.patch_mission_data(c["mid"], hold=None), lambda: app.orch.set_budget(c["mid"], 50),
                  lambda: app.orch.schedule(c["mid"]),
                  lambda: app.orch.complete_mission(app.store.agent_row(c["director"]), "report", abandon_open_tasks=True)):
        with pytest.raises(Exception):
            write()
        assert app.db.val("SELECT data FROM missions WHERE id=?", c["mid"]) == bad
    assert app.store.mission_row(c["mid"])["status"] == "running" and app.store.task_row(c["task"])["status"] == "running"


def test_an_object_with_the_wrong_things_inside_reads_as_far_as_it_makes_sense(tmp_path):
    _, app = make_api(tmp_path)
    c = crew(app)
    app.db.update("missions", c["mid"], data=json.dumps({"acceptance": "pending", "mode": "solo", "budget_usd": 5}))
    obj = app.store.mission_obj(c["mid"])
    assert (obj["acceptance"], obj["mode"], obj["budget_usd"]) == (None, "solo", 5)
    app.db.update("tasks", c["task"], data=json.dumps({"assign_to": None, "nudges": "many"}))
    assert app.store.task_obj(app.store.task_row(c["task"]))["assign_to"] is None
