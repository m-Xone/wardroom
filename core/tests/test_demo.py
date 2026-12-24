"""The sample workspace (ops/demo.py): its three projects are played to the end by the real engine, and nothing in them is a placeholder."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def demo(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("wardroom_demo", REPO / "ops" / "demo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    for name in ("WARDROOM_HOME", "WARDROOM_PORT", "WARDROOM_LLM", "WARDROOM_DOCKER", "STOA_URL", "WARDROOM_SANDBOX_MODE"):
        monkeypatch.setenv(name, os.environ.get(name, ""))             # make() sets them, and they are put back
    monkeypatch.setenv("WARDROOM_ENCRYPTION", "off")
    return module


def test_every_project_is_played_to_the_end(demo, tmp_path):
    app, cfg, core = demo.make("7799", 0.0)
    assert tmp_path in cfg.home.parents

    async def go() -> None:
        await core.start()
        playing = asyncio.create_task(demo.play(core, 0.05))
        for _ in range(1200):
            await asyncio.sleep(0.1)
            if playing.done() and not core.db.val("SELECT COUNT(*) FROM missions WHERE status IN ('queued','running')") and not core.runtime.turns:
                break
        await playing
        await asyncio.sleep(0.3)
        await core.stop()
    asyncio.run(go())
    assert {m["title"]: m["status"] for m in core.db.all("SELECT title, status FROM missions")} == {title: "done" for title in demo.STORIES}
    said = [m["content"] for m in core.db.all("SELECT content FROM messages WHERE role='agent'")]
    for story in demo.STORIES.values():
        assert story["ack"] in said and story["last"] in said
        results = {t["key"]: t["result"] for t in core.db.all("SELECT key, result FROM tasks t WHERE kind='work' AND mission_id=(SELECT id FROM missions WHERE title=?)", story["title"])}
        assert set(results) == {t[0] for t in story["tasks"]} == set(story["work"]) and all(results[k].startswith(story["work"][k][1]) for k in results)
    everything = json.dumps([said, core.db.all("SELECT result FROM tasks"), core.db.all("SELECT body FROM bus"), core.db.all("SELECT title, content FROM memory")]).lower()
    assert "mock" not in everything and "(scripted)" not in everything
    assert core.db.val("SELECT COUNT(*) FROM tasks WHERE kind='review' AND key LIKE '%.r2.%'") >= 3          # some work was sent back, and came again


def test_the_launcher_starts_it_with_nothing_of_the_install(tmp_path, monkeypatch):
    from test_launcher import context, ctl
    ctx = context(tmp_path, WARDROOM_HOME=str(tmp_path / "mine"), ANTHROPIC_API_KEY="sk-ant-of-the-user", WARDROOM_DATABASE_URL="postgresql://w@localhost/w", LANG="en_US.UTF-8")
    with pytest.raises(ctl.LauncherError, match="install"):
        ctl.cmd_demo(ctx)
    ctx.python.parent.mkdir(parents=True)
    ctx.python.touch()
    seen = {}
    monkeypatch.setattr(ctl.subprocess, "call", lambda argv, cwd, env: seen.update(argv=argv, env=env) or 0)
    assert ctl.cmd_demo(ctx) == 0
    assert seen["argv"][1].endswith("demo.py") and seen["env"]["LANG"] == "en_US.UTF-8"
    assert not {k for k in seen["env"] if k.startswith(("WARDROOM_", "STOA_", "ANTHROPIC_"))} - {"WARDROOM_DEMO_OPEN"}
