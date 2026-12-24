"""The web reaches the part that runs agents only through `engine.py` and the database, so that the two can be parted (docs/SCALE.md)."""
from __future__ import annotations

import ast
import asyncio

from wardroom.engine import Engine
from wardroom.own_keys import ORGANIZATION

from test_owners import ANN, BODIES, CORE, MEMBER, ROOT, STEWARD, fill, in_order, queries, world  # noqa: F401

# Runs in the same process as the agents, now and later. app.py makes, starts and stops it.
WORKER = {"runtime.py", "compaction.py", "watchdog.py", "engine.py"}
LIFE = {"run", "shutdown"}


def reaches(source: str) -> list[tuple[int, str]]:
    """Every place in a module that gets hold of the runtime: as `app.runtime` or `core.runtime` however it is reached, or by importing its class."""
    found = []
    tree = ast.parse(source)
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "runtime":
            of = node.value.attr if isinstance(node.value, ast.Attribute) else getattr(node.value, "id", "")
            if of in ("app", "core", "self"):
                after = parent[node]
                found.append((node.lineno, after.attr if isinstance(after, ast.Attribute) else ""))
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[-1] == "runtime":
            found.append((node.lineno, "import"))
    return found


def test_only_the_worker_touches_the_runtime():
    seen = {}
    for path in sorted(CORE.rglob("*.py")):
        name = path.relative_to(CORE).as_posix()
        found = reaches(path.read_text(encoding="utf-8"))
        if name == "app.py":
            made = [f for f in found if f[1] in ("", "import")]
            assert len(made) == 2, f"app.py imports the class and makes one, and hands it to nobody: {made}"
            found = [f for f in found if f not in made and f[1] not in LIFE]
        elif name.startswith("sandbox"):          # `self.runtime` there is the container runtime
            found = [f for f in found if f[1] == "import"]
        if name not in WORKER and found:
            seen[name] = found
    assert not seen, f"go through app.engine instead: {seen}"


def test_the_check_sees_what_it_is_for():
    assert reaches("def f(self):\n    self.app.runtime.poke()") == [(2, "poke")]
    assert reaches("r = core.runtime") == [(1, "")]
    assert reaches("from .runtime import Runtime") == [(1, "import")]
    assert reaches("self.app.engine.poke()") == []


class Elsewhere:
    """The runtime, if it were in another process."""
    def __getattr__(self, name):
        raise AssertionError(f"a route used runtime.{name}")


class Wire(Engine):
    """The calls as they would go to that process: ids and plain values, nothing else."""
    def __init__(self):
        self.sent: list[tuple] = []

    def _send(self, name, *args):
        assert all(a is None or isinstance(a, str) for a in args), (name, args)
        self.sent.append((name, *args))

    def poke(self):
        self._send("poke")

    def interrupt(self, agent_id):
        self._send("interrupt", agent_id)

    def user_stop(self, agent_id):
        self._send("user_stop", agent_id)

    def retry(self, credential=None):
        self._send("retry", credential)

    def credential_changed(self, user_id):
        self._send("credential_changed", user_id)

    def at_work(self, agent_ids):
        self._send("at_work", *agent_ids)
        return False

    async def end_turns(self, agent_ids):
        self._send("end_turns", *agent_ids)


def test_every_route_works_with_the_agents_elsewhere(world):  # noqa: F811
    assert {n for n in vars(Engine) if not n.startswith("_")} == {n for n in vars(Wire) if not n.startswith("_")}
    wire = world.app.engine = Wire()
    world.app.runtime = Elsewhere()
    ids, tried = world.ids["ann"], 0
    agents = {r["id"] for r in world.app.db.all("SELECT id FROM agents WHERE thread_id=?", ids["thread_id"])}
    for method, path in in_order(world.declared):
        if world.declared[(method, path)] not in (MEMBER, STEWARD) or path == "/api/threads/{thread_id}/files/raw":        # raw is not JSON
            continue
        body = BODIES.get(path) if method in ("POST", "PATCH", "PUT") else None
        status, answer = world.ask(ANN, method, fill(path, ids), body or ({} if method == "POST" else None), queries(path))
        assert status < 300 or status in (400, 409), (method, path, status, answer)
        tried += 1
    assert tried > 35
    assert ("user_stop", ids["agent_id"]) in wire.sent and ("poke",) in wire.sent
    ended = [set(call[1:]) for call in wire.sent if call[0] == "end_turns"]
    assert ended and agents <= ended[-1]          # the thread was deleted, last of all


def test_what_an_administrator_changes_reaches_the_agents(world):  # noqa: F811
    world.app.store.add_user("root", "Root")
    wire = world.app.engine = Wire()
    world.app.runtime = Elsewhere()
    status, answer = world.ask(ROOT, "PUT", "/api/settings/api-key", {"key": "sk-ant-realistic-0123456789"})
    assert status == 200, answer
    assert wire.sent[0] == ("retry", ORGANIZATION)
    status, answer = world.ask(ROOT, "PATCH", "/api/settings", {"limits": {"max_concurrent_agents": 6}})
    assert status == 200 and wire.sent[-1] == ("poke",), answer


def test_ending_turns_waits_until_they_have_unwound(world):  # noqa: F811
    app, unwound = world.app, []

    async def turn(name):
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(0)          # what a turn still writes when it is broken off
            unwound.append(name)

    async def go():
        app.runtime.turns = {n: asyncio.create_task(turn(n)) for n in ("ag_1", "ag_2", "ag_3")}
        await asyncio.sleep(0)
        await app.engine.end_turns(["ag_1", "ag_2", "ag_not_at_work"])
        assert sorted(unwound) == ["ag_1", "ag_2"] and not app.runtime.turns["ag_3"].done()
        assert app.engine.at_work(["ag_3"]) and not app.engine.at_work(["ag_4"])
        await app.engine.end_turns(["ag_3"])
    world.loop.run_until_complete(go())
    app.runtime.turns = {}
