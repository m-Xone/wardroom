"""Using what Claude Code already has: the `env` object of its settings file as the lowest of Wardroom's own
layers. Off unless the user turns it on; read in place and never stored; restored when it goes away.

No test here reads the settings file of the machine it runs on. Each one points Wardroom at a file it wrote itself,
with fake values, in a temporary folder (by `path`, by CLAUDE_CONFIG_DIR, or by a temporary home directory).
"""
from __future__ import annotations

import asyncio
import builtins
import io
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import endpoint_rules as rules  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.endpoint import Endpoint  # noqa: E402
from wardroom.llm import LLMError  # noqa: E402

from helpers_endpoint import (FAKE_FILE_TOKEN, FAKE_HEADER, FABLE, HAIKU, OPUS, SONNET, FakeAPI, claude_file,  # noqa: E402
                              clean, endpoint_of, env_row, files_holding, make_api, make_cfg, patch, req)
from test_live_provider import request_for  # noqa: E402

FILE_ENV = {"ANTHROPIC_BASE_URL": "https://gateway.example.com/claude/", "ANTHROPIC_DEFAULT_OPUS_MODEL": "opus-of-the-file",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "sonnet-of-the-file", "E_FROM_FILE": "file-value", "E_PLAIN": "file-plain",
            "E_FILE_TOKEN": FAKE_FILE_TOKEN, "ANTHROPIC_CUSTOM_HEADERS": f"X-From-File: {FAKE_HEADER}"}
FILE_NAMES = ["ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
              "E_FILE_TOKEN", "E_FROM_FILE", "E_PLAIN"]


def spy_on_opens(monkeypatch) -> list[str]:
    """Record every time a file called settings.json is opened, by any route Python offers."""
    opened: list[str] = []
    real = builtins.open

    def spy(file, *args, **kwargs):
        if "settings.json" in str(file):
            opened.append(str(file))
        return real(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    monkeypatch.setattr(io, "open", spy)
    return opened


def claude(api) -> dict:
    return endpoint_of(api)["claude_settings"]


def switch(api, on: bool, **more):
    return patch(api, {"claude_settings": {"enabled": on, **more}})


def test_off_by_default_and_the_file_is_not_opened_at_all(tmp_path, monkeypatch):
    home = clean(monkeypatch, tmp_path)
    path = claude_file(home / ".claude", FILE_ENV)             # where Claude Code keeps it: under the (temporary) home
    opened = spy_on_opens(monkeypatch)
    reads: list = []
    real_read = rules.read_claude_file
    monkeypatch.setattr(rules, "read_claude_file", lambda p: reads.append(p) or real_read(p))

    api, app = make_api(tmp_path, monkeypatch, mode="live")
    info = claude(api)
    # It is found, and that is all: the default place, present, never read, nothing known about what is in it.
    assert (info["enabled"], info["exists"], info["path"], info["path_is_default"]) == (False, True, str(path), True)
    assert (info["read_at"], info["error"], info["base_url_host"], info["names"], info["skipped"]) == (None, None, None, [], [])
    assert info["path_shown"] == os.path.join("~", ".claude", "settings.json")

    async def a_model_call():
        async with FakeAPI() as fake:
            app.apply_global_settings({"endpoint": {"base_url": fake.url, "env": {"ANTHROPIC_API_KEY": "test-key", "E_KEPT": "x"},
                                                    "model_names": {OPUS: "my-opus"}}})
            await app.provider.complete(request_for(), lambda *a: None)
            assert fake.models == ["my-opus"]
    asyncio.run(a_model_call())
    assert patch(api, {"claude_settings": {"path": str(path)}})[0] == 200          # naming a file is not reading it
    assert patch(api, {"claude_settings": {"path": "", "enabled": False}})[0] == 200
    assert req(api, "POST", "/api/settings/credentials/recheck")[0] == 200 and claude(api)["read_at"] is None
    app.endpoint.close()
    api, app = make_api(tmp_path, monkeypatch, mode="live")                          # a restart, with it still off
    assert opened == [] and reads == []
    assert all(name not in os.environ for name in ("E_FROM_FILE", "E_FILE_TOKEN", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_BASE_URL"))

    # Turning it on is what opens it. (And only that file.)
    assert switch(api, True)[0] == 200
    assert opened == [str(path)] and len(reads) == 1 and os.environ["E_FROM_FILE"] == "file-value"


def test_looking_before_turning_it_on_applies_nothing_and_keeps_no_value(tmp_path, monkeypatch):
    home = clean(monkeypatch, tmp_path)
    claude_file(home / ".claude", {**FILE_ENV, "PATH": "/fake/bin", "E_NUMBER": 5})
    api, app = make_api(tmp_path, monkeypatch)
    before = app.endpoint.version
    status, out = req(api, "POST", "/api/settings/endpoint/reload")                # "Re-read", pressed while it is off
    info = out["endpoint"]["claude_settings"]
    assert status == 200 and info["enabled"] is False and info["read_at"] and info["error"] is None
    # What turning it on would do, by name only.
    assert info["names"] == FILE_NAMES and info["base_url_host"] == "gateway.example.com"
    assert [s["name"] for s in info["skipped"]] == ["PATH", "E_NUMBER"]
    # Nothing is in force, and no value from the file is held anywhere.
    e = out["endpoint"]
    assert e["env"] == [] and e["base_url_source"] == "default" and e["effective_model_names"][OPUS] == OPUS and e["custom"] is False
    assert all(name not in os.environ for name in ("E_FROM_FILE", "E_FILE_TOKEN", "E_PLAIN", "ANTHROPIC_CUSTOM_HEADERS"))
    assert app.endpoint._claude["env"] == {} and app.endpoint._claude["base_url"] is None and app.endpoint.version == before
    for value in (FAKE_FILE_TOKEN, FAKE_HEADER, "file-value", "opus-of-the-file", "gateway.example.com/claude"):
        assert value not in json.dumps(out) and value not in repr(vars(app.endpoint))
    # A second lock on the same door: even with values in hand, nothing is put in force while it is off.
    app.endpoint._claude = {**app.endpoint._claude, "env": {"E_FROM_FILE": "x"}, "base_url": "https://gateway.example.com"}
    app.endpoint._apply()
    assert "E_FROM_FILE" not in os.environ and app.endpoint.base_url()[1] == "default" and app.endpoint.client_options() == {}


def test_three_layers_for_a_variable_the_base_url_a_model_name_and_the_headers(tmp_path, monkeypatch):
    home = clean(monkeypatch, tmp_path)
    claude_file(home / ".claude", FILE_ENV)
    api, app = make_api(tmp_path, monkeypatch)
    monkeypatch.setenv("E_PLAIN", "process-plain")                                 # what the service was started with
    monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "sonnet-of-the-process")
    e = app.endpoint

    # Lowest layer only: the process.
    assert os.environ["E_PLAIN"] == "process-plain" and e.wire_model(SONNET) == "sonnet-of-the-process" and e.base_url()[1] == "default"
    # Claude Code's file, turned on: above the process.
    status, out = switch(api, True)
    assert status == 200 and out["endpoint"]["claude_settings"]["names"] == FILE_NAMES and out["endpoint"]["custom"] is True
    assert os.environ["E_PLAIN"] == "file-plain" and os.environ["E_FROM_FILE"] == "file-value" and os.environ["E_FILE_TOKEN"] == FAKE_FILE_TOKEN
    assert env_row(api, "E_PLAIN") == {"name": "E_PLAIN", "secret": False, "value": "file-plain", "source": "claude",
                                       "overrides_process": True, "overrides_claude": False}
    assert env_row(api, "E_FROM_FILE")["overrides_process"] is False and "ANTHROPIC_BASE_URL" not in [r["name"] for r in endpoint_of(api)["env"]]
    assert e.base_url() == ("https://gateway.example.com/claude", "claude") and "ANTHROPIC_BASE_URL" not in os.environ
    assert e.client_options() == {"base_url": "https://gateway.example.com/claude", "default_headers": {"X-From-File": FAKE_HEADER}}
    assert (e.wire_model(OPUS), e.wire_model(SONNET), e.wire_model(HAIKU)) == ("opus-of-the-file", "sonnet-of-the-file", HAIKU)
    assert endpoint_of(api)["model_name_sources"] == {OPUS: "variable", SONNET: "variable", HAIKU: "catalogue", FABLE: "catalogue"}

    # Wardroom's own Settings: above the file, name by name.
    assert patch(api, {"base_url": "https://settings.example.com", "model_names": {OPUS: "opus-of-the-field"},
                       "env": {"E_PLAIN": "settings-plain", "ANTHROPIC_DEFAULT_SONNET_MODEL": "sonnet-of-a-variable",
                               "ANTHROPIC_CUSTOM_HEADERS": "X-From-Settings: 1"}})[0] == 200
    assert os.environ["E_PLAIN"] == "settings-plain" and os.environ["E_FROM_FILE"] == "file-value"
    assert env_row(api, "E_PLAIN") == {"name": "E_PLAIN", "secret": False, "value": "settings-plain", "source": "settings",
                                       "overrides_process": True, "overrides_claude": True}
    assert env_row(api, "E_FROM_FILE")["source"] == "claude"
    assert e.base_url() == ("https://settings.example.com", "settings")
    now = endpoint_of(api)                                     # ... and it says what clearing the field would fall back to
    assert (now["fallback_base_url"], now["fallback_base_url_source"]) == ("https://gateway.example.com/claude", "claude")
    assert e.client_options()["default_headers"] == {"X-From-Settings": "1"}       # the variable as a whole, not a merge
    assert (e.wire_model(OPUS), e.wire_model(SONNET)) == ("opus-of-the-field", "sonnet-of-a-variable")
    assert claude(api)["overridden"] == ["ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_DEFAULT_SONNET_MODEL", "E_PLAIN"]

    # Taken out of Settings again: the file's values are back.
    assert patch(api, {"base_url": "", "model_names": {OPUS: ""}, "env": {"E_PLAIN": None, "ANTHROPIC_DEFAULT_SONNET_MODEL": None,
                                                                         "ANTHROPIC_CUSTOM_HEADERS": None}})[0] == 200
    assert os.environ["E_PLAIN"] == "file-plain" and e.base_url()[1] == "claude" and claude(api)["overridden"] == []
    assert e.client_options()["default_headers"] == {"X-From-File": FAKE_HEADER}
    assert (e.wire_model(OPUS), e.wire_model(SONNET)) == ("opus-of-the-file", "sonnet-of-the-file")

    # Turned off: every name is back to what the process had, set or not, and no value is kept.
    version = e.version
    status, out = switch(api, False)
    assert status == 200 and out["endpoint"]["env"] == [] and out["endpoint"]["custom"] is False
    assert os.environ["E_PLAIN"] == "process-plain" and e.wire_model(SONNET) == "sonnet-of-the-process" and e.wire_model(OPUS) == OPUS
    assert all(name not in os.environ for name in ("E_FROM_FILE", "E_FILE_TOKEN", "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_DEFAULT_OPUS_MODEL"))
    assert e.base_url() == ("https://api.anthropic.com", "default") and e.client_options() == {} and e.version == version + 1
    assert e._claude["env"] == {} and e._claude["base_url"] is None and FAKE_FILE_TOKEN not in repr(vars(e))
    assert claude(api)["names"] == FILE_NAMES                  # what it would do stays on show


def test_a_name_that_leaves_the_file_is_restored_at_the_next_read(tmp_path, monkeypatch):
    home = clean(monkeypatch, tmp_path)
    path = claude_file(home / ".claude", FILE_ENV)
    api, app = make_api(tmp_path, monkeypatch)
    monkeypatch.setenv("E_PLAIN", "process-plain")
    assert switch(api, True)[0] == 200 and os.environ["E_PLAIN"] == "file-plain"
    first_read, version = claude(api)["read_at"], app.endpoint.version

    # The file changes on disk. Nothing happens until it is read again: it is read at use, not watched.
    claude_file(home / ".claude", {"E_FROM_FILE": "file-value-two", "E_NEW": "new", "ANTHROPIC_DEFAULT_OPUS_MODEL": "opus-of-the-file"})
    assert os.environ["E_FROM_FILE"] == "file-value" and endpoint_of(api)["base_url_source"] == "claude"
    seen = app.db.val("SELECT COUNT(*) FROM events WHERE type='settings.changed'")
    status, out = req(api, "POST", "/api/settings/endpoint/reload")
    info = out["endpoint"]["claude_settings"]
    assert status == 200 and info["names"] == ["ANTHROPIC_DEFAULT_OPUS_MODEL", "E_FROM_FILE", "E_NEW"] and info["read_at"] >= first_read
    assert os.environ["E_FROM_FILE"] == "file-value-two" and os.environ["E_NEW"] == "new"           # changed, added
    assert os.environ["E_PLAIN"] == "process-plain" and "E_FILE_TOKEN" not in os.environ            # gone: the layer below
    assert out["endpoint"]["base_url_source"] == "default" and app.endpoint.client_options() == {}
    assert app.endpoint.version == version + 1 and app.db.val("SELECT COUNT(*) FROM events WHERE type='settings.changed'") == seen + 1
    # Read again with nothing different: nothing is rebuilt.
    assert req(api, "POST", "/api/settings/endpoint/reload")[0] == 200 and app.endpoint.version == version + 1
    # The file itself goes: reported, everything from it restored, and the service carries on.
    path.unlink()
    info = req(api, "POST", "/api/settings/endpoint/reload")[1]["endpoint"]["claude_settings"]
    assert (info["enabled"], info["exists"], info["error"], info["names"]) == (True, False, "The file was not found.", [])
    assert "E_FROM_FILE" not in os.environ and "E_NEW" not in os.environ and app.endpoint.wire_model(OPUS) == OPUS


def test_a_file_that_cannot_be_used_is_reported_and_stops_nothing(tmp_path, monkeypatch):
    home = clean(monkeypatch, tmp_path)
    folder = home / ".claude"
    claude_file(folder, {"E_FROM_FILE": "file-value"})
    api, app = make_api(tmp_path, monkeypatch)
    assert patch(api, {"env": {"E_KEPT": "from-settings"}, "claude_settings": {"enabled": True}})[0] == 200
    assert os.environ["E_FROM_FILE"] == "file-value"

    for text, error in (("{ this is not json", "The file is not valid JSON."), ("[1, 2, 3]", "The file is not a JSON object."),
                        ('{"env": ["E_FROM_FILE"]}', "Its `env` is not an object."), ('{"env": "E_FROM_FILE=1"}', "Its `env` is not an object."),
                        ("\xff\xfe not text", "The file is not valid JSON."), ("", "The file is not valid JSON.")):
        claude_file(folder, {"E_FROM_FILE": "file-value"})
        assert req(api, "POST", "/api/settings/endpoint/reload")[0] == 200 and os.environ["E_FROM_FILE"] == "file-value"
        (folder / "settings.json").write_bytes(text.encode("latin-1"))
        status, out = req(api, "POST", "/api/settings/endpoint/reload")
        info = out["endpoint"]["claude_settings"]
        assert status == 200 and (info["error"], info["names"], info["exists"], info["enabled"]) == (error, [], True, True), text
        # What it had contributed is taken back; the layer above it is untouched; the service carries on.
        assert "E_FROM_FILE" not in os.environ and os.environ["E_KEPT"] == "from-settings"
        assert [r["name"] for r in out["endpoint"]["env"]] == ["E_KEPT"]
    # No `env` at all is simply nothing to use, not an error.
    claude_file(folder, text='{"model": "opus", "permissions": {"allow": []}}')
    info = req(api, "POST", "/api/settings/endpoint/reload")[1]["endpoint"]["claude_settings"]
    assert (info["error"], info["names"], info["skipped"]) == (None, [], [])
    # Too large to be a settings file: not parsed.
    claude_file(folder, text=json.dumps({"env": {"E_FROM_FILE": "x" * 1_100_000}}))
    assert "larger than 1 MB" in req(api, "POST", "/api/settings/endpoint/reload")[1]["endpoint"]["claude_settings"]["error"]


def test_names_from_the_file_that_cannot_be_used_are_skipped_and_listed(tmp_path, monkeypatch):
    home = clean(monkeypatch, tmp_path)
    marker = tmp_path / "helper-was-run"
    path_before = os.environ.get("PATH")
    untouchable = ("WARDROOM_HOME", "CLAUDE_CODE_USE_BEDROCK", "ANTHROPIC_MODEL", "E_NUMBER", "ANTHROPIC_CUSTOM_HEADERS")
    env_before = {n: os.environ.get(n) for n in untouchable}        # whatever the machine running the tests has
    claude_file(home / ".claude", {
        "E_FROM_FILE": "file-value",
        "E_NUMBER": 5, "E_FLAG": True, "E_NULL": None, "E_LIST": ["a"], "E_OBJECT": {"a": 1},                 # not strings
        "PATH": "/fake/bin", "PYTHONPATH": "/fake/lib", "LD_PRELOAD": "/fake/x.so", "HOME": "/fake/home",    # reserved
        "WARDROOM_HOME": "/fake/wardroom", "STOA_URL": "http://127.0.0.1:1",
        "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_VERTEX": "1", "ANTHROPIC_VERTEX_PROJECT_ID": "fake-project",   # cannot be honoured
        "ANTHROPIC_MODEL": "opus", "ANTHROPIC_SMALL_FAST_MODEL": "haiku",
        "ANTHROPIC_BASE_URL": "http://gateway.example.com",                                                 # breaks the base URL rule
        "bad name": "x", "E_TWO_LINES": "a\nb", "E_EMPTY": "", "ANTHROPIC_DEFAULT_OPUS_MODEL": "not a model name",
        "ANTHROPIC_CUSTOM_HEADERS": f"Authorization: Bearer {FAKE_HEADER}",
    }, apiKeyHelper=f"touch {marker}", hooks={"SessionStart": [{"hooks": [{"type": "command", "command": f"touch {marker}"}]}]})
    api, app = make_api(tmp_path, monkeypatch)
    status, out = switch(api, True)
    info = out["endpoint"]["claude_settings"]
    assert status == 200 and info["error"] is None and info["names"] == ["E_FROM_FILE"] and info["base_url_host"] is None
    reasons = {s["name"]: s["reason"] for s in info["skipped"]}
    assert set(reasons) == {"E_NUMBER", "E_FLAG", "E_NULL", "E_LIST", "E_OBJECT", "PATH", "PYTHONPATH", "LD_PRELOAD", "HOME", "WARDROOM_HOME",
                            "STOA_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_VERTEX_PROJECT_ID", "ANTHROPIC_MODEL",
                            "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_BASE_URL", "bad?name", "E_TWO_LINES", "E_EMPTY",
                            "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_CUSTOM_HEADERS"}
    assert reasons["E_NUMBER"] == "Its value is not a string." and "reserved" in reasons["PATH"] and "reserved" in reasons["WARDROOM_HOME"]
    assert "gateway" in reasons["CLAUDE_CODE_USE_BEDROCK"] and "gateway" in reasons["ANTHROPIC_VERTEX_PROJECT_ID"]
    assert "each role" in reasons["ANTHROPIC_MODEL"] and "each role" in reasons["ANTHROPIC_SMALL_FAST_MODEL"]
    assert "unencrypted" in reasons["ANTHROPIC_BASE_URL"] and "single line" in reasons["E_TWO_LINES"] and "model name" in reasons["ANTHROPIC_DEFAULT_OPUS_MODEL"]
    assert "SDK" in reasons["ANTHROPIC_CUSTOM_HEADERS"] and all(r.endswith((".", "…")) for r in reasons.values())
    assert FAKE_HEADER not in json.dumps(out) and "fake-project" not in json.dumps(out)
    # Only the one good name is in force. Nothing reserved moved, the base URL is untouched, and nothing in the
    # file was run: it is read for its `env` and for nothing else.
    assert [r["name"] for r in out["endpoint"]["env"]] == ["E_FROM_FILE"] and os.environ.get("PATH") == path_before
    assert {n: os.environ.get(n) for n in untouchable} == env_before
    assert out["endpoint"]["base_url_source"] == "default" and app.endpoint.client_options() == {} and not marker.exists()
    assert app.endpoint.wire_model(OPUS) == OPUS


def test_secrets_from_the_file_are_never_returned_logged_emitted_or_stored(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    home = clean(monkeypatch, tmp_path)
    claude_file(home / ".claude", {**FILE_ENV, "HTTPS_PROXY": "http://proxy-user:fake-file-proxy-password@127.0.0.1:3128"})
    api, app = make_api(tmp_path, monkeypatch, mode="live")
    live = app.events.subscribe()
    answers = [switch(api, True)[1], req(api, "GET", "/api/settings")[1], req(api, "POST", "/api/settings/endpoint/reload")[1],
               patch(api, {"env": {"E_KEPT": "x"}})[1], patch(api, {"env": {"PATH": "x"}})[1]]
    rows = {r["name"]: (r["secret"], r["value"], r["source"]) for r in answers[1]["endpoint"]["env"]}
    assert rows["E_FILE_TOKEN"] == (True, None, "claude") and rows["ANTHROPIC_CUSTOM_HEADERS"] == (True, None, "claude")
    assert rows["HTTPS_PROXY"] == (True, None, "claude") and rows["E_FROM_FILE"] == (False, "file-value", "claude")
    assert os.environ["E_FILE_TOKEN"] == FAKE_FILE_TOKEN                           # in use
    in_the_file = (FAKE_FILE_TOKEN, FAKE_HEADER, "fake-file-proxy-password", "file-value", "file-plain", "opus-of-the-file", "gateway.example.com")
    for value in in_the_file:           # while it is in use, too
        assert files_holding(tmp_path / "home", value) == [], value
    answers.append(switch(api, False)[1])
    emitted = []
    while not live.queue.empty():
        emitted.append(live.queue.get_nowait())
    assert len(emitted) >= 4
    for secret in (FAKE_FILE_TOKEN, FAKE_HEADER, "fake-file-proxy-password"):
        assert secret not in json.dumps(answers) and secret not in caplog.text and secret not in json.dumps(emitted)
        assert all(secret not in str(record.args) for record in caplog.records)
    # Read in place, never copied: no value from the file, secret or not, is anywhere in Wardroom's data folder.
    for value in in_the_file:
        assert files_holding(tmp_path / "home", value) == [], value
    assert app.db.get_setting("endpoint") == {"base_url": "", "model_names": {}, "claude_settings": {"enabled": False, "path": ""}}
    assert json.loads(app.cfg.env_path.read_text(encoding="utf-8")) == {"E_KEPT": "x"}       # only what was set in Wardroom itself


def test_model_calls_use_the_file_in_place(tmp_path, monkeypatch):
    home = clean(monkeypatch, tmp_path)
    app = App(make_cfg(tmp_path, "live"))

    async def main():
        async with FakeAPI() as fake:
            claude_file(home / ".claude", {"ANTHROPIC_BASE_URL": fake.url, "ANTHROPIC_AUTH_TOKEN": FAKE_FILE_TOKEN,
                                           "ANTHROPIC_DEFAULT_OPUS_MODEL": "opus-of-the-file",
                                           "ANTHROPIC_CUSTOM_HEADERS": f"X-From-File: {FAKE_HEADER}"})
            app.apply_global_settings({"endpoint": {"claude_settings": {"enabled": True}}})
            assert app.provider.credentials()["detail"].startswith("ANTHROPIC_AUTH_TOKEN from Claude Code's settings.")
            assert fake.url.split("//")[1] in app.provider.credentials()["detail"]
            await app.provider.complete(request_for(), lambda *a: None)
            body, headers = fake.seen[-1]
            assert body["model"] == "opus-of-the-file" and headers["authorization"] == f"Bearer {FAKE_FILE_TOKEN}"
            assert headers["x-from-file"] == FAKE_HEADER
            # Turned off: its credential, its address and its model name are all gone from the next call.
            app.apply_global_settings({"endpoint": {"claude_settings": {"enabled": False}}})
            try:
                await app.provider.complete(request_for(), lambda *a: None)
                raise AssertionError("expected LLMError")
            except LLMError as e:
                assert e.kind == "auth" and len(fake.seen) == 1
    asyncio.run(main())


# ---------------------------------------------------------------------------------------------- where the file is

def test_the_default_place_and_the_rules_for_a_path(tmp_path, monkeypatch):
    home = clean(monkeypatch, tmp_path)
    api, app = make_api(tmp_path, monkeypatch)
    # Nothing there: said so, with no error (nothing was tried) and nothing in force.
    info = claude(api)
    assert (info["path"], info["exists"], info["error"], info["path_is_default"]) == (str(home / ".claude" / "settings.json"), False, None, True)
    # CLAUDE_CONFIG_DIR, as the service was started with it, moves the default.
    elsewhere = claude_file(tmp_path / "config-dir", {"E_FROM_FILE": "from-the-config-dir"})
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config-dir"))
    info = claude(api)
    assert (info["path"], info["exists"], info["path_is_default"]) == (str(elsewhere), True, True)
    assert switch(api, True)[0] == 200 and os.environ["E_FROM_FILE"] == "from-the-config-dir"
    # A variable set in Wardroom does not move where Wardroom itself looks: that would be a layer reading itself.
    assert patch(api, {"env": {"CLAUDE_CONFIG_DIR": str(tmp_path / "another")}})[0] == 200
    assert claude(api)["path"] == str(elsewhere) and patch(api, {"env": {"CLAUDE_CONFIG_DIR": None}})[0] == 200

    # A chosen path: absolute, ending in .json, at most 1,000 characters. It is read at once, because it is in use.
    chosen = claude_file(tmp_path / "chosen", {"E_FROM_FILE": "from-the-chosen-file"})
    status, out = switch(api, True, path=f"  {chosen}  ")
    info = out["endpoint"]["claude_settings"]
    assert status == 200 and (info["path"], info["path_is_default"], info["names"]) == (str(chosen), False, ["E_FROM_FILE"])
    assert os.environ["E_FROM_FILE"] == "from-the-chosen-file" and app.db.get_setting("endpoint")["claude_settings"]["path"] == str(chosen)
    for bad in ("settings.json", "./settings.json", "relative/settings.json", str(chosen)[:-5], str(chosen)[:-5] + ".txt", str(chosen) + "\x00",
                str(tmp_path / ("p" * 990) / "settings.json"), 5, ["x"]):
        status, error = patch(api, {"claude_settings": {"path": bad}})
        assert status == 400 and error["error"].startswith("endpoint.claude_settings.path:"), bad
        assert claude(api)["path"] == str(chosen) and os.environ["E_FROM_FILE"] == "from-the-chosen-file"
    # "" goes back to the default place, and what the other file gave is replaced by what this one gives.
    assert patch(api, {"claude_settings": {"path": ""}})[0] == 200
    assert claude(api)["path"] == str(elsewhere) and os.environ["E_FROM_FILE"] == "from-the-config-dir"
    # A path under the home directory may be written with ~.
    under_home = claude_file(home / "elsewhere", {"E_FROM_FILE": "from-under-home"})
    assert patch(api, {"claude_settings": {"path": "~/elsewhere/settings.json"}})[0] == 200
    assert Path(claude(api)["path"]) == under_home and os.environ["E_FROM_FILE"] == "from-under-home"
    assert rules.check_path(None) == "" and rules.check_path("  ") == ""


def test_inside_wsl_the_windows_side_is_offered_but_not_used(tmp_path, monkeypatch):
    clean(monkeypatch, tmp_path)
    mnt = tmp_path / "mnt"                                    # a stand-in for /mnt with the Windows drives under it
    found = [claude_file(mnt / "c" / "Users" / "alice" / ".claude", {"E_FROM_FILE": "alice"}),
             claude_file(mnt / "c" / "Users" / "bob" / ".claude", {"E_FROM_FILE": "bob"}),
             claude_file(mnt / "d" / "Users" / "carol" / ".claude", {"E_FROM_FILE": "carol"})]
    (mnt / "c" / "Users" / "Public").mkdir()                  # no .claude
    (mnt / "c" / "Users" / "dave" / ".claude").mkdir(parents=True)             # no settings.json
    claude_file(mnt / "wsl" / "Users" / "eve" / ".claude", {})                 # not a drive
    claude_file(mnt / "c" / "Windows" / ".claude", {})                         # not under Users
    opened = spy_on_opens(monkeypatch)
    app = App(make_cfg(tmp_path))

    def endpoint(**kw) -> Endpoint:
        return Endpoint(app.cfg, app.db, **kw)

    info = endpoint(wsl=True, mnt_root=mnt).describe()["claude_settings"]
    assert info["exists"] is False and info["candidates"] == [str(p) for p in found]
    assert (info["enabled"], info["names"], info["read_at"]) == (False, [], None) and opened == []     # offered, not opened
    assert "E_FROM_FILE" not in os.environ
    # Not WSL, or no such folder: nothing is offered and nothing fails.
    assert endpoint(wsl=False, mnt_root=mnt).describe()["claude_settings"]["candidates"] == []
    assert endpoint(wsl=True, mnt_root=tmp_path / "no-such-mnt").describe()["claude_settings"]["candidates"] == []
    # The app's own endpoint looks at the machine the tests run on. Outside WSL that offers nothing; inside WSL it may
    # offer real Windows-side files, by path only: whichever it is, nothing is opened.
    real = app.endpoint.describe()["claude_settings"]["candidates"]
    assert (real == [] or app.endpoint.wsl) and all(c.endswith("/.claude/settings.json") for c in real) and opened == []
    # At most five.
    for i in range(6):
        claude_file(mnt / "e" / "Users" / f"user{i}" / ".claude", {})
    opened.clear()
    assert len(endpoint(wsl=True, mnt_root=mnt).describe()["claude_settings"]["candidates"]) == 5 and opened == []

    # The user picks one by setting `path`. Then there is a file, so nothing more is offered.
    e = endpoint(wsl=True, mnt_root=mnt)
    e.commit(e.check({"claude_settings": {"path": str(found[1])}}))
    info = e.describe()["claude_settings"]
    assert (info["path"], info["exists"], info["candidates"], info["enabled"]) == (str(found[1]), True, [], False) and opened == []
    e.commit(e.check({"claude_settings": {"enabled": True}}))
    assert os.environ["E_FROM_FILE"] == "bob" and opened == [str(found[1])]
    # Once the default place has a file, it is the one found.
    home_file = claude_file(tmp_path / "empty-home" / ".claude", {})
    e.commit(e.check({"claude_settings": {"enabled": False, "path": ""}}))
    info = e.describe()["claude_settings"]
    assert (info["path"], info["exists"], info["candidates"]) == (str(home_file), True, [])
