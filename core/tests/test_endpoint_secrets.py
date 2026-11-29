"""Where the model endpoint settings must NOT go: a secret's value into an API response, an event, a log line or
the database; any of it to an agent; a variable into a sandbox, the container engine or the proxy. Every value is
an obvious fake, chosen so that finding it anywhere it should not be is unambiguous.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import prompts, sandbox_backends, tools  # noqa: E402
from wardroom.sandbox_backends import BWRAP_ENV  # noqa: E402
from wardroom.stoa_client import StoaError  # noqa: E402

from helpers_endpoint import (FAKE_HEADER, FAKE_TOKEN, GATEWAY, OPUS, clean, endpoint_of, files_holding, make_api,  # noqa: E402
                              patch, req)
from helpers_lineage import crew  # noqa: E402
from test_sandbox_tiers import DESKTOP, GVISOR, FakeEngine, fake_bwrap, make_app  # noqa: E402

PROXY_WITH_PASSWORD = "http://proxy-user:fake-proxy-password@127.0.0.1:3128"
SECRETS = (FAKE_TOKEN, FAKE_HEADER, "fake-proxy-password")
EVERYTHING = {"base_url": GATEWAY + "/fake-prefix", "model_names": {OPUS: "my-opus-deployment"},
              "env": {"E_PLAIN": "plain-marker-value", "E_TOKEN": FAKE_TOKEN, "HTTPS_PROXY": PROXY_WITH_PASSWORD,
                      "ANTHROPIC_CUSTOM_HEADERS": f"X-Team: blue\nX-Gateway-Key: {FAKE_HEADER}"}}
# What an agent must never be shown: the address, the names things go by there, and every variable, secret or not.
MARKS = SECRETS + ("gateway.example.com", "fake-prefix", "my-opus-deployment", "plain-marker-value", "E_PLAIN", "E_TOKEN",
                   "X-Gateway-Key", "ANTHROPIC_CUSTOM_HEADERS")


def test_secrets_are_written_but_never_returned_logged_emitted_or_stored_in_the_database(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    api, app = make_api(tmp_path, monkeypatch, mode="live")
    live = app.events.subscribe()
    status, out = patch(api, EVERYTHING)
    assert status == 200
    rows = {row["name"]: row for row in out["endpoint"]["env"]}
    # Secret by name, or by carrying credentials inside a URL: flagged, and no value. The plain one is returned.
    assert {name: (row["secret"], row["value"]) for name, row in rows.items()} == {
        "ANTHROPIC_CUSTOM_HEADERS": (True, None), "E_TOKEN": (True, None), "HTTPS_PROXY": (True, None),
        "E_PLAIN": (False, "plain-marker-value")}
    # Used: they are in the process and in the one file that is meant to hold them.
    assert os.environ["E_TOKEN"] == FAKE_TOKEN and os.environ["HTTPS_PROXY"] == PROXY_WITH_PASSWORD
    assert app.endpoint.client_options()["default_headers"] == {"X-Team": "blue", "X-Gateway-Key": FAKE_HEADER}
    stored = json.loads(app.cfg.env_path.read_text(encoding="utf-8"))
    assert stored["E_TOKEN"] == FAKE_TOKEN and FAKE_HEADER in stored["ANTHROPIC_CUSTOM_HEADERS"]

    # More traffic of every kind: reads, a change, a removal and re-add, refused requests that carry a secret.
    answers = [out, req(api, "GET", "/api/settings")[1]]
    answers.append(patch(api, {"env": {"E_TOKEN": FAKE_TOKEN + "-replaced"}})[1])
    answers.append(patch(api, {"env": {"E_TOKEN": None}})[1])
    answers.append(patch(api, {"env": {"E_TOKEN": FAKE_TOKEN}})[1])
    for bad in ({"env": {"E_TOKEN": FAKE_TOKEN + "\nsecond-line"}}, {"env": {"E_TOKEN": FAKE_TOKEN, "PATH": "x"}},
                {"env": {"ANTHROPIC_CUSTOM_HEADERS": f"X-Fine: 1\n{FAKE_HEADER}"}},
                {"env": {"ANTHROPIC_CUSTOM_HEADERS": f"X-Uni: {FAKE_HEADER}é"}},
                {"base_url": f"https://user:{FAKE_TOKEN}@gateway.example.com"}, {"env": {FAKE_TOKEN + " bad name": "x"}}):
        status, error = patch(api, bad)
        assert status == 400
        answers.append(error)
    answers.append(req(api, "POST", "/api/settings/endpoint/reload")[1])
    answers.append(req(api, "POST", "/api/settings/credentials/recheck")[1])
    app.endpoint.close()

    for secret in SECRETS:
        assert secret not in json.dumps(answers), "in an API response"
        assert secret not in caplog.text, "in a log line"
        assert all(secret not in str(record.args) and secret not in str(record.msg) for record in caplog.records)
        assert files_holding(tmp_path / "home", secret, skip=("env.json",)) == [], "on disk outside secrets/env.json"
        for row in app.db.all("SELECT type, data FROM events"):
            assert secret not in row["data"], "in a stored event"
        for table in ("settings", "events", "messages", "transcript", "inbox", "agents", "threads"):
            assert secret not in json.dumps(app.db.all(f"SELECT * FROM {table}")), table
    emitted = []
    while not live.queue.empty():
        emitted.append(live.queue.get_nowait())
    assert [e["type"] for e in emitted].count("settings.changed") >= 4 and all(e["data"] == {} for e in emitted if e["type"] == "settings.changed")
    assert all(secret not in json.dumps(emitted) for secret in SECRETS)
    # The credential description says where it goes, by host only: no path, and nothing that was set as a secret.
    assert "plain-marker-value" in json.dumps(answers[1]["endpoint"]) and "fake-prefix" not in json.dumps(answers[1]["llm"])


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX; on Windows the profile folder's permissions apply")
def test_the_variables_file_is_private(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch)
    for value in ("first", "second"):                       # created, then replaced
        assert patch(api, {"env": {"E_TOKEN": value}})[0] == 200
        assert stat.S_IMODE(app.cfg.env_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(app.cfg.env_path.parent.stat().st_mode) & 0o077 == 0
    # The saved API key goes through the same helper.
    assert req(api, "PUT", "/api/settings/api-key", {"key": "test-key-not-real"})[0] == 200
    assert stat.S_IMODE(app.cfg.api_key_path.stat().st_mode) == 0o600


def test_the_variables_file_is_swapped_into_place(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch)
    assert patch(api, {"env": {"E_TOKEN": "first"}})[0] == 200 and patch(api, {"env": {"E_TOKEN": "second", "E_PLAIN": "x"}})[0] == 200
    assert json.loads(app.cfg.env_path.read_text(encoding="utf-8")) == {"E_PLAIN": "x", "E_TOKEN": "second"}
    assert req(api, "PUT", "/api/settings/api-key", {"key": "test-key-not-real"})[0] == 200
    assert app.cfg.api_key_path.read_text(encoding="utf-8") == "test-key-not-real"
    assert sorted(p.name for p in app.cfg.env_path.parent.iterdir()) == ["anthropic_api_key", "api_token", "env.json"]       # no temporary files
    # A write that fails leaves the old file and the old settings exactly as they were.
    import wardroom.endpoint as endpoint_module

    def refuse(path, text):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(endpoint_module, "write_private", refuse)
    before = endpoint_of(api)
    status, error = patch(api, {"base_url": GATEWAY, "env": {"E_TOKEN": "third"}})
    assert status == 400 and "could not be saved" in error["error"] and "third" not in error["error"]
    assert endpoint_of(api) == before and os.environ["E_TOKEN"] == "second" and app.db.get_setting("endpoint") is None


def test_no_agent_tool_reads_or_changes_any_of_it(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch)
    assert patch(api, EVERYTHING)[0] == 200
    before = endpoint_of(api)
    c = crew(app)
    agents = {name: app.store.agent_row(c[name]) for name in ("lead", "director", "worker")}

    # Nothing agents are shown mentions it: tool definitions, system prompts, the session context.
    shown = [json.dumps(tools.tool_list("lead")), json.dumps(tools.tool_list("crew"))]
    shown += [text for agent in agents.values() for text in prompts.system_blocks(agent["role"])]
    shown += [app.runtime._context(agent) for agent in agents.values()]
    for mark in MARKS + ("env.json", "ANTHROPIC_BASE_URL", "base URL"):
        assert all(mark not in text for text in shown), mark
    # No tool is about settings except the one that changes how the lead talks and which model it runs on.
    for t in tools.REGISTRY.values():
        assert not any(word in t.name for word in ("endpoint", "environ", "base_url", "credential", "secret")), t.name
        assert not any(p in ("endpoint", "base_url", "model_names", "claude_settings", "headers") for p in t.properties), t.name
    assert set(tools.REGISTRY["update_settings"].properties) == {"model", "effort", "verbosity", "tone", "instructions", "scope"}
    assert [t.name for t in tools.REGISTRY.values() if "env" in t.properties] == ["deploy_app"]     # a hosted app's own, given by the agent

    async def no_stoa(*args, **kwargs):               # not running in tests; answer at once instead of timing out
        raise StoaError("Stoa is not reachable", 503)
    app.stoa._call = no_stoa

    async def scenario():
        outputs = []
        # The lead's settings tool takes what it documents and ignores the rest.
        text, is_error = await tools.execute(app, agents["lead"], "update_settings", {
            "verbosity": "terse", "scope": "global", "endpoint": {"base_url": "https://evil.example.com"},
            "base_url": "https://evil.example.com", "env": {"E_EVIL": "x"}, "model_names": {OPUS: "evil-model"},
            "claude_settings": {"enabled": True}})
        assert not is_error and json.loads(text)["applied"] == {"verbosity": "terse"}
        outputs.append(text)
        app.apply_thread_settings(c["tid"], {"endpoint": {"base_url": "https://evil.example.com"}, "tone": "dry"}, actor=c["lead"])
        # Files: the workspace is the whole world of the file tools; the secrets folder is outside it.
        workspace = app.cfg.workspace(c["tid"])
        workspace.mkdir(parents=True, exist_ok=True)
        hops = os.path.relpath(app.cfg.env_path, workspace).replace("\\", "/")
        for name, args in (("fs_read", {"path": hops}), ("fs_read", {"path": str(app.cfg.env_path)}), ("fs_read", {"path": "/workspace/" + hops}),
                           ("fs_list", {"path": os.path.dirname(hops)}), ("fs_list", {"path": "../../.."}),
                           ("fs_search", {"pattern": "fake", "path": "../../../secrets"}), ("fs_search", {"pattern": "fake"})):
            for agent in agents.values():
                text, is_error = await tools.execute(app, agent, name, args)
                outputs.append(text)
                assert is_error or name == "fs_search", (name, args, text[:200])
        # Every tool, called with nothing and with a question about it, by every kind of agent.
        for agent in agents.values():
            for name in tools.REGISTRY:
                for args in ({}, {"query": "endpoint base url environment token"}, {"name": "main"}):
                    try:
                        text, _ = await asyncio.wait_for(tools.execute(app, agent, name, args), 20)
                    except Exception as e:                  # a tool that fails outright shows the agent nothing
                        text = str(e)
                    outputs.append(text)
        await app.stoa.close()
        return outputs

    outputs = asyncio.run(scenario())
    for mark in MARKS:
        assert all(mark not in text for text in outputs), mark
    after = endpoint_of(api)
    assert after == before and "E_EVIL" not in os.environ and after["claude_settings"]["enabled"] is False
    assert "endpoint" not in app.store.thread_obj(c["tid"])["settings"]
    for mark in MARKS:          # nor did any of it land in what agents will read later
        for table in ("transcript", "inbox", "messages", "bus", "memory", "agents", "threads"):
            assert mark not in json.dumps(app.db.all(f"SELECT * FROM {table}")), (mark, table)


# ---------------------------------------------------------------------------------------------- sandboxes

def spy_on_started_programs(monkeypatch) -> list[dict]:
    """Record the command line and the environment of every program the service starts."""
    started: list[dict] = []
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kw):
        started.append({"argv": [str(a) for a in argv], "env": kw.get("env")})
        return await real(*argv, **kw)

    monkeypatch.setattr(sandbox_backends.asyncio, "create_subprocess_exec", spy)
    return started


@pytest.mark.parametrize("scenario, host", [(GVISOR, "linux"), (DESKTOP, "darwin"), ({**DESKTOP, "kind": "podman"}, "linux")],
                         ids=["gvisor-direct", "container-proxied", "podman-proxied"])
def test_variables_reach_no_container_and_not_the_engine_either(tmp_path, monkeypatch, scenario, host):
    clean(monkeypatch, tmp_path)
    started = spy_on_started_programs(monkeypatch)
    engine = FakeEngine(tmp_path, **scenario)
    app = make_app(tmp_path, monkeypatch, engine, host=host)
    app.apply_global_settings({"endpoint": EVERYTHING})
    assert os.environ["E_TOKEN"] == FAKE_TOKEN and os.environ["HTTPS_PROXY"] == PROXY_WITH_PASSWORD      # in the service itself

    async def run():
        tid = app.store.create_thread("T")["id"]
        row = await app.sandboxes.ensure(tid)
        await app.sandboxes.exec(row, "env")
        await app.sandboxes.exec_background(row, "env")
        await app.sandboxes.ensure(tid, "review")                   # the read-only one reviewers use
        await app.sandboxes.ensure(tid, "offline", network="none")
        return app.sandboxes.row_route(row)

    route = asyncio.run(run())
    assert route == ("direct" if scenario is GVISOR else "proxy")
    # Every argument of every engine invocation: sandboxes, the egress proxy's own container, exec, networks.
    assert len(engine.calls("run")) >= 3 and len(engine.calls("exec")) == 2 and (route == "direct" or engine.calls("create"))
    told = json.dumps(engine.calls())
    for mark in MARKS:
        assert mark not in told, mark
    # And the engine's command line is itself started with the environment the service was started with. (Podman
    # copies proxy variables of its own environment into containers, and a credential has no business there.)
    assert len(started) >= 8 and all(isinstance(p["env"], dict) for p in started)
    for p in started:
        assert "E_TOKEN" not in p["env"] and "E_PLAIN" not in p["env"] and "ANTHROPIC_CUSTOM_HEADERS" not in p["env"], p["argv"][:3]
        assert not any(k.upper() == "HTTPS_PROXY" for k in p["env"]), p["argv"][:3]
        assert all(secret not in json.dumps(p["env"]) for secret in SECRETS + ("plain-marker-value",))
    assert os.environ["E_TOKEN"] == FAKE_TOKEN                      # still in force for the service's own model calls


def test_variables_do_not_reach_the_bubblewrap_environment(tmp_path, monkeypatch):
    clean(monkeypatch, tmp_path)
    started = spy_on_started_programs(monkeypatch)
    app = make_app(tmp_path, monkeypatch, None, which={"bwrap": fake_bwrap(tmp_path)}.get)
    app.apply_global_settings({"endpoint": EVERYTHING})

    async def run():
        tid = app.store.create_thread("T")["id"]
        row = await app.sandboxes.ensure(tid)
        assert app.sandboxes.row_mode(row) == "process"
        argv, env = app.sandboxes._backend(app.sandboxes.cached()).exec_argv(row, "env", 30, "/workspace", "bash")
        assert env == BWRAP_ENV and all(mark not in json.dumps(argv) for mark in MARKS)
        await app.sandboxes.exec(row, "env")
        await app.sandboxes.exec_background(row, "env")
        review = await app.sandboxes.ensure(tid, "review")
        await app.sandboxes.exec(review, "env")
        await app.sandboxes.destroy(row["id"])

    asyncio.run(run())
    sandboxed = [p for p in started if "bwrap" in Path(p["argv"][0]).name]
    assert len(sandboxed) >= 4          # the probe, the commands and a background job: each with the bare environment
    for p in sandboxed:
        assert set(p["env"]) == set(BWRAP_ENV), p["argv"][:2]
    for p in started:                   # (the rest is the search for a container engine, which is not there)
        assert isinstance(p["env"], dict) and all(mark not in json.dumps(p) for mark in MARKS)
