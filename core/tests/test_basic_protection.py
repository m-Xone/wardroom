"""Basic protection (basic.py): that it is never chosen by itself, holds before it is used, and is gone when it is turned
off. What it is made of is tested on the system it is for; here a stand-in takes its place."""
from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import api as api_module, basic, sandbox_probe  # noqa: E402
from wardroom.sandbox_backends import SandboxError  # noqa: E402
from wardroom.sandbox_detect import detect  # noqa: E402

from helpers_lineage import http  # noqa: E402
from test_sandbox_tiers import SBX, FakeEngine, make_app, make_cfg  # noqa: E402


class StandIn:
    """A system whose sandbox runs commands with the Python that runs the tests."""

    def __init__(self):
        self.checks, self.removed, self.fails = 0, [], None

    async def check(self, cfg):
        self.checks += 1
        if self.fails:
            raise self.fails
        return basic.Ready("AppContainer", "powershell", {"python": "3.13"}, "There is no Git.")

    def backend(self, cfg, ready):
        return self

    async def state(self, row):
        return "running" if row["status"] == "running" else "stopped"

    async def start(self, row):
        return True

    def exec_argv(self, row, command, timeout, workdir, shell):
        return [sys.executable, "-c", command], None

    async def stop(self, row):
        pass

    async def remove(self, row):
        self.removed.append(row["id"])


@pytest.fixture
def windows(monkeypatch):
    system = StandIn()
    monkeypatch.setitem(basic.SYSTEMS, "win32", basic.System(system.check, system.backend))
    return system


def look(tmp_path, on, engine=None, host="win32", **over):
    return asyncio.run(detect(make_cfg(tmp_path, engine, **over), host=host, which=lambda name: None, basic_on=on))


def test_it_is_never_chosen_by_itself(tmp_path, windows):
    d = look(tmp_path, False)
    assert (d.mode, d.available, d.basic_on, windows.checks) == ("off", False, False, 0)
    assert "has not been turned on" in d.detail and "you can turn on basic protection" in d.improve
    d = look(tmp_path, False, sandbox_mode="basic")                    # naming it in the environment is not turning it on
    assert d.mode == "off" and "has not been turned on" in d.detail and windows.checks == 0


def test_turned_on_it_is_checked_and_used(tmp_path, windows):
    d = look(tmp_path, True)
    assert (d.mode, d.available, d.reduced, d.engine, d.network_modes, windows.checks) == ("basic", True, True, None, ["none"], 1)
    assert "weaker than a container" in d.isolation and "python 3.13" in d.detail and "Windows" in d.isolation


@pytest.mark.parametrize("wrong", [basic.NotSafe("a file outside the workspace could be read"), OSError("no such call"), RuntimeError()])
def test_whatever_goes_wrong_in_the_check_means_no(tmp_path, windows, wrong):
    windows.fails = wrong
    d = look(tmp_path, True)
    assert (d.mode, d.available, d.basic, d.basic_on) == ("off", False, None, True)
    assert (str(wrong) or "RuntimeError") in d.notes["basic"]


def test_a_container_engine_comes_first(tmp_path, windows):
    d = look(tmp_path, True, FakeEngine(tmp_path, runtimes=["runc"], networks=SBX))
    assert d.mode == "container" and windows.checks == 0


def test_a_system_it_is_not_built_for(tmp_path):
    d = look(tmp_path, True, host="linux")
    assert d.mode == "off" and "does not exist for this system" in d.notes["basic"] and "Basic protection" not in d.detail
    assert "basic protection" not in look(tmp_path, False, host="linux").improve


def test_from_the_settings_page_to_a_command_and_back(tmp_path, monkeypatch, windows):
    app = make_app(tmp_path, monkeypatch, host="win32")
    monkeypatch.setattr(api_module, "App", lambda cfg: app)
    api = api_module.create_app(app.cfg)
    thread = app.store.create_thread("t")["id"]

    async def go():
        say = (await http(api, "GET", "/api/settings"))[1]["sandbox"]
        assert say["mode"] == "off" and say["basic"] == {"possible": True, "on": False, "problem": ""}
        with pytest.raises(SandboxError, match="cannot run code"):
            await app.sandboxes.ensure(thread)
        assert (await http(api, "PATCH", "/api/settings", {"sandbox": {"basic": "yes"}}))[0] == 400
        status, say = await http(api, "PATCH", "/api/settings", {"sandbox": {"basic": True}})
        assert status == 200 and say["sandbox"]["mode"] == "basic" and say["sandbox"]["basic"]["on"] and say["egress"]["enforced_by"] == "none"
        line = app.sandboxes.context_line(thread)
        assert "PowerShell, not bash" in line and "python 3.13" in line and "There is no Git." in line and "Network: none" in line
        row = await app.sandboxes.ensure(thread)
        assert (row["mode"], row["network"], row["status"]) == ("basic", "none", "running")
        assert "42" in (await app.sandboxes.exec(row, "print(6 * 7)"))["output"]
        with pytest.raises(SandboxError, match="previews"):
            await app.sandboxes.expose(row, 80)
        await http(api, "PATCH", "/api/settings", {"sandbox": {"basic": False}})
        for _ in range(50):
            if windows.removed:
                break
            await asyncio.sleep(0.02)
        assert windows.removed == [row["id"]] and app.sandboxes.row(row["id"])["status"] == "stopped"
        with pytest.raises(SandboxError, match="cannot run code"):
            await app.sandboxes.ensure(thread)
    asyncio.run(go())


def test_turning_it_off_during_a_check_counts(tmp_path, monkeypatch, windows):
    app = make_app(tmp_path, monkeypatch, host="win32")
    entered, go_on = asyncio.Event(), asyncio.Event()
    quick = windows.check

    async def slow(cfg):
        entered.set()
        await go_on.wait()
        return await quick(cfg)

    async def go():
        app.sandboxes.turn_basic(True)
        looking = asyncio.create_task(app.sandboxes.detection())
        await entered.wait()
        app.sandboxes.turn_basic(False)
        go_on.set()
        assert (await looking).mode == "off" and app.sandboxes.cached().mode == "off"
    monkeypatch.setitem(basic.SYSTEMS, "win32", basic.System(slow, windows.backend))
    asyncio.run(go())


def test_it_stops_being_used_when_it_no_longer_holds(tmp_path, monkeypatch, windows):
    app = make_app(tmp_path, monkeypatch, host="win32")
    thread = app.store.create_thread("t")["id"]

    async def go():
        app.sandboxes.turn_basic(True)
        row = await app.sandboxes.ensure(thread)
        windows.fails = basic.NotSafe("the network can be reached")
        say = await app.sandboxes.probe(force=True)
        assert say["mode"] == "off" and say["basic"] == {"possible": True, "on": True, "problem": "the network can be reached"}
        with pytest.raises(SandboxError, match="the network can be reached"):
            await app.sandboxes.ensure(thread)
        await app.sandboxes.reconcile()
        assert app.sandboxes.row(row["id"])["status"] == "stopped" and windows.removed
    asyncio.run(go())


def test_an_install_that_several_people_share_never_has_it(tmp_path, monkeypatch, windows):
    app = make_app(tmp_path, monkeypatch, host="win32")
    app.db.set_setting(basic.SETTING, True)                            # from when it was a local one
    app.store.shared = True

    async def go():
        assert (await app.sandboxes.detection(True)).mode == "off" and windows.checks == 0
        with pytest.raises(ValueError, match="containers only"):
            app.sandboxes.turn_basic(True)
    asyncio.run(go())
    assert app.shared_part({"sandbox": {"basic": True}}) == ["sandbox"]


def test_the_launcher_sees_what_the_service_does(tmp_path, monkeypatch, windows):
    real = sandbox_probe.detect
    monkeypatch.setattr(sandbox_probe, "detect", lambda cfg, **k: real(cfg, host="win32", which=lambda name: None, **k))
    app = make_app(tmp_path, monkeypatch, host="win32")
    cfg = replace(app.cfg, database_url=app.db.server.url) if app.db.server else app.cfg
    assert asyncio.run(sandbox_probe.probe(cfg))["mode"] == "off"
    app.db.set_setting(basic.SETTING, True)
    assert asyncio.run(sandbox_probe.probe(cfg))["mode"] == "basic"
    assert json.dumps(asyncio.run(sandbox_probe.probe(cfg)))
