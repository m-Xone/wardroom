"""Least privilege by role, enforced where the tool runs: one tool list for the whole crew, one capability table,
and a review sandbox in which the workspace really is read-only. The container engine is `fake_engine.py`."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import prompts, tools  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.checks import run_checks  # noqa: E402
from wardroom.db import now  # noqa: E402
from wardroom.sandbox import review_sandbox  # noqa: E402
from wardroom.sandbox_backends import BWRAP_ENV, SCRATCH_TMPFS, RunSpec, background_script, bwrap_args, run_args  # noqa: E402

from test_sandbox_tiers import BASE, GVISOR, HARDENING, IMAGE, FakeEngine, base_run, fake_bwrap, make_app  # noqa: E402

WORKING = ["researcher", "analyst", "architect", "engineer", "designer", "writer", "tester"]
REVIEW = ["reviewer", "challenger", "fact_checker", "inspector"]
# The table of the brief, row by row: capability -> its tools, and who has it on a crew.
TABLE = {
    "write": (("fs_write", "fs_edit", "workspace_restore"), {"director", *WORKING}),
    "exec": (("sandbox_exec", "sandbox_list"), {"director", *WORKING, *REVIEW}),
    "manage_sandboxes": (("sandbox_create", "sandbox_destroy", "sandbox_expose"), {"director", "engineer", "designer", "tester", "analyst"}),
    "deploy": (("deploy_app",), {"director", "engineer", "designer"}),
}
CALLS = {"fs_write": {"path": "notes/a.txt", "content": "hello"}, "fs_edit": {"path": "seed.txt", "old_text": "seed", "new_text": "SEED"},
         "sandbox_exec": {"command": "echo hi"}, "sandbox_list": {}, "sandbox_create": {"name": "extra"},
         "sandbox_destroy": {"name": "extra"}, "sandbox_expose": {"port": 8000},
         "deploy_app": {"name": "demo-app", "source_dir": "site", "kind": "static"}}


def crew_agent(app: App, role: str, tid: str | None = None) -> dict:
    """An agent of `role` on a running mission (with a director, so that it is a crew like any other)."""
    if tid is None:
        tid = app.store.create_thread(f"Thread for {role}")["id"]
    mission = app.db.one("SELECT * FROM missions WHERE thread_id=?", tid)
    if not mission:
        mission = app.orch.submit(tid, "M", "brief", app.store.thread_row(tid)["lead_agent_id"])
        app.orch.tick()
    director = app.db.one("SELECT * FROM agents WHERE mission_id=? AND role='director'", mission["id"])
    return director if role == "director" else app.store.create_agent(tid, role, mission_id=mission["id"])


def run_tool(app: App, agent: dict, tool: str, /, **args):
    text, is_error = asyncio.run(tools.execute(app, agent, tool, args))
    try:
        return json.loads(text), is_error
    except ValueError:
        return text, is_error


def test_the_table_is_the_brief_and_every_crew_agent_sees_the_same_tools():
    assert {c: (spec["tools"], set(spec["roles"]) if spec["roles"] is not None else {"director", *WORKING, *REVIEW})
            for c, spec in tools.CAPABILITIES.items()} == TABLE
    every_role = ["director", *WORKING, *REVIEW]
    assert set(every_role) | {"planner", "creator"} == set(prompts.ROLES)
    for capability, (names, allowed) in TABLE.items():
        for name in names:
            assert tools.TOOL_CAPABILITY[name] == capability
            for role in every_role:
                assert (tools.refusal(role, name) is None) == (role in allowed), (role, name)
                assert tools.may(role, capability) == (role in allowed)
            assert tools.refusal("lead", name) is None                         # the lead keeps everything on its own list
    # Retired roles have their replacement's rights; a role this version does not know has only what everyone has.
    for name in tools.TOOL_CAPABILITY:
        assert (tools.refusal("planner", name) is None) == (tools.refusal("architect", name) is None), name
        assert (tools.refusal("creator", name) is None) == (tools.refusal("designer", name) is None), name
        assert (tools.refusal("wizard", name) is None) == (tools.TOOL_CAPABILITY[name] == "exec"), name
    assert tools.rights_role("planner") == "architect" and tools.rights_role("creator") == "designer" and tools.rights_role("tester") == "tester"
    # Tools outside the table are for everyone: reading, the bus, the task queue, memory.
    for name in ("fs_read", "fs_list", "fs_search", "send_message", "get_task", "memory_search", "memory_save", "bequeath", "app_status"):
        assert all(tools.refusal(role, name) is None for role in every_role), name
    # One list for the whole crew, whoever asks; permission never changes what an agent is shown.
    crew_tools = [t["name"] for t in tools.tool_list("crew")]
    assert all(name in crew_tools for name in tools.TOOL_CAPABILITY) and tools.tool_list("crew") == tools.tool_list("crew")
    assert all(name in [t["name"] for t in tools.tool_list("lead")] for name in tools.TOOL_CAPABILITY)


def test_a_refusal_names_who_may_and_what_to_do_instead():
    text = tools.refusal("reviewer", "fs_write")
    for expected in ("`fs_write` is not for your role", "The Reviewer role reads and runs", "put what should change in your findings",
                     "/workspace is read-only and /scratch is yours", "`director`, `researcher`, `analyst`, `architect`, `engineer`, `designer`, `writer`, `tester`"):
        assert expected in text, expected
    text = tools.refusal("inspector", "deploy_app")
    assert "The Inspector role reads and runs" in text and "Roles that may deploy apps: `director`, `engineer`, `designer`." in text
    text = tools.refusal("writer", "sandbox_create")
    for expected in ("The Writer role may not create, destroy or expose sandboxes", "`director`, `analyst`, `engineer`, `designer`, `tester`",
                     "ask the director with `send_message`", "say in your result what is outstanding"):
        assert expected in text, expected
    assert "`researcher`" not in text and "findings" not in text
    assert "`director`, `engineer`, `designer`." in tools.refusal("tester", "deploy_app")


@pytest.mark.parametrize("role", ["director", *WORKING, *REVIEW, "planner", "creator"])
def test_each_role_can_do_exactly_what_the_table_says_through_the_tools(tmp_path, monkeypatch, role):
    engine = FakeEngine(tmp_path, **GVISOR)
    app = make_app(tmp_path, monkeypatch, engine)
    monkeypatch.setattr(app.stoa, "deploy", lambda name, source, manifest: _deployed(name))
    monkeypatch.setattr(app.stoa, "create_preview", lambda container, port, label: _preview())
    agent = crew_agent(app, role)
    workspace = app.cfg.workspace(agent["thread_id"])
    (workspace / "site").mkdir(parents=True)
    (workspace / "seed.txt").write_text("seed", encoding="utf-8")
    rights = tools.rights_role(role)
    version = app.workspaces._version(agent["thread_id"], app.workspaces.scan(agent["thread_id"]), "v", None)
    calls = {**CALLS, "workspace_restore": {"version": version, "path": "seed.txt", "to": "old.txt"}}
    for capability, (names, allowed) in TABLE.items():
        for name in names:
            out, is_error = run_tool(app, agent, name, **calls[name])
            if rights in allowed:
                assert not is_error, (role, name, out)
            else:
                assert is_error and f"`{name}` is not for your role" in out, (role, name, out)
    wrote = (workspace / "notes" / "a.txt").is_file() and (workspace / "seed.txt").read_text(encoding="utf-8") == "SEED"
    assert wrote == (rights in TABLE["write"][1])                  # a refused write wrote nothing
    names = {r["name"] for r in app.db.all("SELECT name FROM sandboxes WHERE thread_id=?", agent["thread_id"])}
    assert names == ({review_sandbox(agent["id"])} if rights in REVIEW else {"main", "extra"} if rights in TABLE["manage_sandboxes"][1] else {"main"})


async def _deployed(name: str) -> dict:
    return {"name": name, "url": f"http://{name}.localhost:7800/", "status": "running", "release": 1}


async def _preview() -> dict:
    return {"id": "pv1", "url": "http://p-pv1.localhost:7800/"}


def test_the_read_only_sandbox_arguments_container_and_process():
    spec = RunSpec(**BASE, route="none", read_only=True)
    assert run_args(spec) == ["run", "-d", "--name", "wardroom-sbx-abc123", "--hostname", "sbx-main", "--runtime", "runsc",
                              *HARDENING, "-v", "/data/threads/th_1/workspace:/workspace:ro", "-w", "/workspace",
                              "--tmpfs", "/scratch:rw,exec,nosuid,nodev,size=2g,mode=1777",
                              "--label", "wardroom.thread=th_1", "--label", "wardroom.sandbox=sb_abc123",
                              "--network", "none", IMAGE, "sleep", "infinity"]
    assert SCRATCH_TMPFS == "/scratch:rw,exec,nosuid,nodev,size=2g,mode=1777"
    writable = run_args(RunSpec(**BASE, route="none"))
    assert "-v" in writable and "/data/threads/th_1/workspace:/workspace" in writable and "--tmpfs" not in writable
    assert not any(a.endswith(":/workspace:ro") for a in writable)
    other = run_args(RunSpec(**{**BASE, "image": "python:3.12"}, route="none", read_only=True))
    assert other[-5:] == ["-e", "HOME=/scratch", "python:3.12", "sleep", "infinity"]       # never a home inside the read-only mount

    present = {"/usr", "/bin", "/lib", "/etc"}
    args = bwrap_args("/usr/bin/bwrap", "/data/threads/th_1/workspace", "/workspace/src", exists=present.__contains__,
                      scratch="/data/threads/th_1/scratch/sb_1")
    assert args == ["/usr/bin/bwrap", "--die-with-parent", "--unshare-all", "--new-session",
                    "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin", "--ro-bind", "/lib", "/lib",
                    "--ro-bind", "/etc", "/etc", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/home",
                    "--ro-bind", "/data/threads/th_1/workspace", "/workspace", "--bind", "/data/threads/th_1/scratch/sb_1", "/scratch",
                    "--chdir", "/workspace/src", "--setenv", "HOME", "/scratch"]
    assert args.count("--bind") == 1 and args[args.index("--bind") + 2] == "/scratch"      # the one writable path is not the workspace
    assert background_script("/workspace", "npm start", ".wardroom/jobs/ab.log", detach=True, base="/scratch") == \
        '''mkdir -p /scratch/.wardroom/jobs && cd /workspace && nohup sh -c 'sh -c "$1" & p=$!; trap "kill $p" TERM INT; wait $p; c=$?; echo $c > "$2"; exit $c' job 'npm start' /scratch/.wardroom/jobs/ab.log.exit > /scratch/.wardroom/jobs/ab.log 2>&1 & echo $!'''


def test_review_roles_always_run_in_the_read_only_review_sandbox(tmp_path, monkeypatch):
    engine = FakeEngine(tmp_path, **GVISOR)
    app = make_app(tmp_path, monkeypatch, engine)
    engineer = crew_agent(app, "engineer")
    tid = engineer["thread_id"]
    workspace = app.cfg.workspace(tid)
    reviewer, inspector, researcher = (crew_agent(app, r, tid) for r in ("reviewer", "inspector", "researcher"))
    assert not run_tool(app, engineer, "sandbox_exec", command="make build")[1]
    assert not run_tool(app, engineer, "sandbox_create", name="clean")[1]
    engine.clear()

    out, is_error = run_tool(app, reviewer, "sandbox_exec", command="pytest -q")
    assert not is_error and out.startswith("exit_code: 0")
    row = app.db.one("SELECT * FROM sandboxes WHERE thread_id=? AND name=?", tid, review_sandbox(reviewer["id"]))
    assert app.sandboxes.obj(row)["read_only"] is True and row["created_by"] == reviewer["id"]
    resolv = app.cfg.home / "resolv.conf"
    expected = base_run(row, workspace, "runsc")
    at = expected.index(f"{workspace}:/workspace")
    expected[at:at + 3] = [f"{workspace}:/workspace:ro", "-w", "/workspace", "--tmpfs", SCRATCH_TMPFS]
    assert engine.calls("run") == [expected + ["--network", "wardroom-sbx", "-v", f"{resolv}:/etc/resolv.conf:ro", IMAGE, "sleep", "infinity"]]
    assert engine.calls("exec")[-1][:4] == ["exec", "-w", "/workspace", row["container"]]

    # They cannot choose another sandbox, that of another reviewer included: the command runs in their own, and says so.
    own, theirs = review_sandbox(inspector["id"]), row["name"]
    for asked in ("main", "clean", theirs, own, "review", None):
        out, is_error = run_tool(app, inspector, "sandbox_exec", command="ls", **({"sandbox": asked} if asked else {}))
        mine = app.db.one("SELECT * FROM sandboxes WHERE thread_id=? AND name=?", tid, own)
        assert not is_error and mine["container"] != row["container"] and engine.calls("exec")[-1][3] == mine["container"], asked
        assert out.startswith(f"[Ran in '{own}', your own sandbox, not '{asked}'") == (asked in ("main", "clean", theirs)), asked
    assert len(engine.calls("run")) == 2                           # one for each reviewer
    listed, _ = run_tool(app, reviewer, "sandbox_list")
    assert {s["name"]: s["read_only"] for s in listed} == {"main": False, "clean": False, theirs: True, own: True}
    # They are told so before they start, in the session context; the working roles are not told it.
    assert "/workspace is mounted read-only and /scratch is yours" in app.runtime._context(inspector)
    assert "mounted read-only" not in app.runtime._context(engineer)
    job, is_error = run_tool(app, reviewer, "sandbox_exec", command="python -m http.server", background=True)
    assert not is_error and job["log_path"] == f"/scratch/.wardroom/jobs/{job['job']}.log" and "not fs_read" in job["note"]
    assert "> /scratch/.wardroom/jobs/" in engine.calls("exec")[-1][-1] and "/workspace/.wardroom" not in engine.calls("exec")[-1][-1]

    # The working roles are kept out of it, so that nothing they do can reach what the reviewers run in.
    for name, args in (("sandbox_exec", {"command": "ls", "sandbox": theirs}), ("sandbox_create", {"name": "review-mine"}), ("sandbox_create", {"name": "review"}),
                       ("sandbox_destroy", {"name": theirs}), ("sandbox_expose", {"port": 80, "sandbox": theirs})):
        out, is_error = run_tool(app, engineer, name, **args)
        assert is_error and "read-only sandboxes the review roles run in" in out, name
    assert app.sandboxes.row(row["id"])["status"] == "running"
    # A role that may not create sandboxes runs in `main` or in one that exists, and cannot conjure a new one.
    assert not run_tool(app, researcher, "sandbox_exec", command="ls")[1]
    assert not run_tool(app, researcher, "sandbox_exec", command="ls", sandbox="clean")[1]
    out, is_error = run_tool(app, researcher, "sandbox_exec", command="ls", sandbox="mine")
    assert is_error and "no sandbox named 'mine'" in out and "may not create one" in out
    assert {r["name"] for r in app.sandboxes.list(tid)} == {"main", "clean", theirs, own}

    # Whatever is found under the reserved name, a reviewer gets a read-only one: a writable impostor is replaced.
    app.db.update("sandboxes", row["id"], ro=0)
    assert not run_tool(app, reviewer, "sandbox_exec", command="ls")[1]
    fresh = app.db.one("SELECT * FROM sandboxes WHERE thread_id=? AND name=? AND status='running'", tid, theirs)
    assert fresh["id"] != row["id"] and fresh["ro"] == 1 and app.sandboxes.row(row["id"])["status"] == "destroyed"
    assert f"{workspace}:/workspace:ro" in engine.calls("run")[-1] and "--tmpfs" in engine.calls("run")[-1]


def test_each_run_of_the_checks_has_a_sandbox_of_its_own_that_goes_after_it(tmp_path, monkeypatch):
    engine = FakeEngine(tmp_path, **GVISOR)
    app = make_app(tmp_path, monkeypatch, engine)
    reviewer = crew_agent(app, "reviewer")
    tid = reviewer["thread_id"]
    assert not run_tool(app, reviewer, "sandbox_exec", command="ls")[1]
    engine.clear()

    async def two_at_once():
        return await asyncio.gather(run_checks(app, tid, ["pytest -q", "ruff check ."]), run_checks(app, tid, ["npm test"]))

    first, second = asyncio.run(two_at_once())
    assert first[0] and second[0] and "`ruff check .`" in first[1] and "`npm test`" in second[1]
    rows = app.db.all("SELECT * FROM sandboxes WHERE name LIKE 'review-check-%'")
    assert len(rows) == 2 and all(r["ro"] == 1 and r["status"] == "destroyed" for r in rows)
    used = {next(a for a in call if "wardroom-sbx-" in a): 0 for call in engine.calls("exec")}
    assert set(used) == {r["container"] for r in rows}                                     # and none ran where the reviewer works
    assert {call[-1] for call in engine.calls("rm")} == set(used)
    assert [r["name"] for r in app.sandboxes.list(tid)] == [review_sandbox(reviewer["id"])]

    async def broken(*a, **k):
        raise RuntimeError("the engine went away")

    monkeypatch.setattr(app.sandboxes, "exec", broken)
    with pytest.raises(RuntimeError):
        asyncio.run(run_checks(app, tid, ["pytest -q"]))
    assert len(app.sandboxes.list(tid)) == 1                                               # removed then as well


def test_the_sandbox_of_a_reviewer_that_is_not_at_work_is_removed(tmp_path, monkeypatch):
    engine = FakeEngine(tmp_path, **GVISOR)
    app = make_app(tmp_path, monkeypatch, engine)
    engineer = crew_agent(app, "engineer")
    tid = engineer["thread_id"]
    crew = {k: crew_agent(app, "reviewer", tid) for k in ("done", "working", "recent", "job", "busy")}
    for agent in (engineer, *crew.values()):
        assert not run_tool(app, agent, "sandbox_exec", command="ls")[1]
        app.db.update("agents", agent["id"], status="idle")
    row = {k: app.db.one("SELECT * FROM sandboxes WHERE created_by=?", a["id"]) for k, a in {**crew, "engineer": engineer}.items()}
    for k, r in row.items():
        if k != "recent":
            app.db.update("sandboxes", r["id"], last_used_at=now(-3600))
    app.db.update("agents", crew["working"]["id"], status="running")
    app.sandboxes._busy[row["busy"]["id"]] = 1
    monkeypatch.setattr(app.jobs, "keeps_alive", lambda sandbox_id: sandbox_id == row["job"]["id"])
    asyncio.run(app.sandboxes.reap_idle())
    assert {k: app.sandboxes.row(r["id"])["status"] for k, r in row.items()} == {
        "done": "destroyed", "working": "running", "recent": "running", "job": "running", "busy": "running", "engineer": "running"}
    assert row["done"]["container"] in engine.calls("rm")[-1]
    assert not run_tool(app, crew["done"], "sandbox_exec", command="ls")[1]                 # woken again, it gets a new one
    assert app.db.val("SELECT COUNT(*) FROM sandboxes WHERE created_by=? AND status='running'", crew["done"]["id"]) == 1


def test_the_review_sandbox_in_the_process_tier(tmp_path, monkeypatch):
    bwrap = fake_bwrap(tmp_path)
    app = make_app(tmp_path, monkeypatch, None, which={"bwrap": bwrap}.get)
    reviewer = crew_agent(app, "challenger")
    tid = reviewer["thread_id"]
    asyncio.run(app.sandboxes.detection())
    row = asyncio.run(app.sandboxes.ensure(tid, review_sandbox(reviewer["id"]), reviewer["id"]))          # read-only by its name alone
    assert (row["mode"], row["ro"], row["network"]) == ("process", 1, "none")
    workspace, scratch = app.cfg.workspace(tid), app.cfg.threads_dir / tid / "scratch" / row["id"]
    argv, env = app.sandboxes._backend(app.sandboxes.cached()).exec_argv(row, "pytest -q", 60, "/workspace", "bash")
    assert argv[argv.index(str(workspace)) - 1] == "--ro-bind" and argv[argv.index(str(workspace)) + 1] == "/workspace"
    assert argv[argv.index("--bind"):argv.index("--bind") + 3] == ["--bind", str(scratch), "/scratch"] and argv.count("--bind") == 1
    assert env == {**BWRAP_ENV, "HOME": "/scratch"} and scratch.is_dir() and workspace not in scratch.parents
    assert not (workspace / ".home").exists()                      # nothing is created in the workspace on a reviewer's behalf
    main = asyncio.run(app.sandboxes.ensure(tid))
    argv, env = app.sandboxes._backend(app.sandboxes.cached()).exec_argv(main, "ls", 60, "/workspace", "bash")
    assert argv[argv.index("--bind"):argv.index("--bind") + 3] == ["--bind", str(workspace), "/workspace"] and env == BWRAP_ENV
    asyncio.run(app.sandboxes.destroy(row["id"]))
    assert not scratch.exists() and workspace.is_dir()
