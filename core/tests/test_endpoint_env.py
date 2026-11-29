"""Named environment variables set in Settings: they reach the wardroom-core process when set, the value the
process had before comes back when one is removed, a restart applies what is stored, and a stored file or row that
was damaged or edited by hand is never applied as it is. Every value is an obvious fake.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import procenv  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.endpoint import Endpoint  # noqa: E402

from helpers_endpoint import FAKE_TOKEN, GATEWAY, OPUS, clean, endpoint_of, env_row, make_api, make_cfg, patch  # noqa: E402


def test_a_variable_reaches_the_process_and_is_restored_when_removed(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch)
    monkeypatch.setenv("E_KEPT", "what-the-process-was-started-with")            # before Wardroom overrides it
    assert "E_PLAIN" not in os.environ

    # It was not set: now it is, and it says it overrides nothing.
    assert patch(api, {"env": {"E_PLAIN": "plain-value"}})[0] == 200
    assert os.environ["E_PLAIN"] == "plain-value" and env_row(api, "E_PLAIN")["overrides_process"] is False
    # It had a value: Wardroom's wins while it is set, and the row says a value of the service's own is overridden.
    assert patch(api, {"env": {"E_KEPT": "from-settings"}})[0] == 200
    assert os.environ["E_KEPT"] == "from-settings" and env_row(api, "E_KEPT")["overrides_process"] is True
    assert procenv.process_value("E_KEPT") == "what-the-process-was-started-with" and procenv.process_value("E_PLAIN") is None
    # Changing it again does not lose what was there first.
    assert patch(api, {"env": {"E_KEPT": "from-settings-again", "E_PLAIN": "plain-again"}})[0] == 200
    assert (os.environ["E_KEPT"], os.environ["E_PLAIN"]) == ("from-settings-again", "plain-again")
    assert procenv.process_value("E_KEPT") == "what-the-process-was-started-with"

    # Removed: "was not set" is restored as not set, and a value as that value.
    assert patch(api, {"env": {"E_PLAIN": None, "E_KEPT": None}})[0] == 200
    assert "E_PLAIN" not in os.environ and os.environ["E_KEPT"] == "what-the-process-was-started-with"
    assert endpoint_of(api)["env"] == [] and not procenv.overridden("E_KEPT") and not procenv.overridden("E_PLAIN")
    # Set once more and stop the service: nothing stays overridden.
    assert patch(api, {"env": {"E_PLAIN": "plain-value", "E_KEPT": "from-settings"}})[0] == 200
    app.endpoint.close()
    assert "E_PLAIN" not in os.environ and os.environ["E_KEPT"] == "what-the-process-was-started-with"


def test_the_original_is_remembered_in_memory_only(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch)
    monkeypatch.setenv("E_KEPT", "original-value-of-the-process")
    assert patch(api, {"env": {"E_KEPT": "from-settings"}})[0] == 200
    for path in (tmp_path / "home").rglob("*"):
        if path.is_file():
            assert b"original-value-of-the-process" not in path.read_bytes(), path


def test_what_programs_started_by_the_service_are_given(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch)
    monkeypatch.setenv("E_KEPT", "what-the-process-was-started-with")
    before = procenv.child_env()
    assert patch(api, {"env": {"E_PLAIN": "plain-value", "E_KEPT": "from-settings", "E_TOKEN": FAKE_TOKEN}})[0] == 200
    assert os.environ["E_TOKEN"] == FAKE_TOKEN
    child = procenv.child_env()
    # The environment the service was started with: an override is taken back out, to the value or to nothing.
    assert child == before and "E_PLAIN" not in child and "E_TOKEN" not in child
    assert child["E_KEPT"] == "what-the-process-was-started-with" and FAKE_TOKEN not in json.dumps(child)
    assert child is not os.environ and child.get("PATH", child.get("Path")) is not None


def test_a_change_that_cannot_be_put_in_force_is_undone(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch)
    assert patch(api, {"base_url": GATEWAY, "env": {"E_PLAIN": "plain-value"}})[0] == 200
    before, stored, version = endpoint_of(api), app.cfg.env_path.read_bytes(), app.endpoint.version
    real = procenv.set_overrides

    def refuse_one(desired):               # the operating system turning a variable down, half-way through
        real({k: v for k, v in desired.items() if k != "E_KEPT"})
        if "E_KEPT" in desired:
            raise OSError("refused")

    monkeypatch.setattr(procenv, "set_overrides", refuse_one)
    status, error = patch(api, {"base_url": "https://other.example.com", "model_names": {OPUS: "my-opus"},
                                "env": {"E_KEPT": "x", "E_TOKEN": FAKE_TOKEN, "E_PLAIN": "changed"}})
    assert status == 400 and "undone" in error["error"] and FAKE_TOKEN not in error["error"]
    # Not half of it: what is stored and what is in force are both exactly what they were.
    assert endpoint_of(api) == before and app.cfg.env_path.read_bytes() == stored and app.endpoint.version == version
    assert os.environ["E_PLAIN"] == "plain-value" and "E_KEPT" not in os.environ and "E_TOKEN" not in os.environ
    assert app.db.get_setting("endpoint")["base_url"] == GATEWAY and app.endpoint.wire_model(OPUS) == OPUS


def test_start_up_applies_what_is_stored(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch)
    assert patch(api, {"base_url": GATEWAY, "model_names": {OPUS: "my-opus"}, "env": {"E_PLAIN": "plain-value", "E_TOKEN": FAKE_TOKEN}})[0] == 200
    app.endpoint.close()                                  # the service stops ...
    assert "E_PLAIN" not in os.environ and "E_TOKEN" not in os.environ
    again = App(make_cfg(tmp_path))                       # ... and starts again on the same data folder
    assert os.environ["E_PLAIN"] == "plain-value" and os.environ["E_TOKEN"] == FAKE_TOKEN
    assert again.endpoint.base_url() == (GATEWAY, "settings") and again.endpoint.wire_model(OPUS) == "my-opus"
    assert again.endpoint.version >= 1 and again.endpoint.custom is True
    # The provider is built after the variables are in place: its first client already sees them.
    assert again.provider is not None and list(vars(again)).index("endpoint") < list(vars(again)).index("provider")


def test_a_stored_file_edited_by_hand_cannot_set_a_reserved_name(tmp_path, monkeypatch):
    clean(monkeypatch, tmp_path)
    cfg = make_cfg(tmp_path)
    cfg.env_path.parent.mkdir(parents=True)
    path_before, home_before = os.environ.get("PATH"), os.environ.get("WARDROOM_HOME")
    cfg.env_path.write_text(json.dumps({"E_PLAIN": "plain-value", "PATH": "/fake/bin", "WARDROOM_HOME": "/fake/home",
                                        "ANTHROPIC_BASE_URL": GATEWAY, "bad name": "x", "E_TWO_LINES": "a\nb", "E_NUMBER": 5,
                                        "ANTHROPIC_CUSTOM_HEADERS": "Authorization: Bearer fake"}), encoding="utf-8")
    app = App(cfg)
    assert os.environ["E_PLAIN"] == "plain-value"
    assert os.environ.get("PATH") == path_before and os.environ.get("WARDROOM_HOME") == home_before
    assert "ANTHROPIC_BASE_URL" not in os.environ and "E_TWO_LINES" not in os.environ and "ANTHROPIC_CUSTOM_HEADERS" not in os.environ
    assert [row["name"] for row in app.endpoint.describe()["env"]] == ["E_PLAIN"]
    assert app.endpoint.base_url()[1] == "default" and app.endpoint.client_options() == {}


def test_damaged_storage_falls_back_to_the_defaults(tmp_path, monkeypatch):
    clean(monkeypatch, tmp_path)
    cfg = make_cfg(tmp_path)
    cfg.env_path.parent.mkdir(parents=True)
    for text in ("{not json", "[1, 2]", '"a string"', ""):
        cfg.env_path.write_text(text, encoding="utf-8")
        assert App(cfg).endpoint.describe()["env"] == []
    cfg.env_path.unlink()
    app = App(cfg)
    for row in ("a string", ["list"], {"base_url": "http://gateway.example.com", "model_names": {OPUS: "not a name", "nope": "x"},
                                       "claude_settings": {"enabled": "yes", "path": "relative.json"}},
                {"base_url": 5, "model_names": [1], "claude_settings": "on"}):
        app.db.set_setting("endpoint", row)
        e = Endpoint(cfg, app.db)
        assert e.base_url() == ("https://api.anthropic.com", "default") and e.wire_model(OPUS) == OPUS
        assert e.describe()["claude_settings"]["enabled"] is False and e.custom is False
    app.db.run("UPDATE settings SET value='{broken' WHERE key='endpoint'")
    assert Endpoint(cfg, app.db).custom is False


def test_names_follow_the_host(tmp_path, monkeypatch):
    """On a Windows host one variable has one name whatever its case, so names are kept in upper case there and a
    second spelling replaces the first. Everywhere else the two are different variables."""
    clean(monkeypatch, tmp_path)
    app = App(make_cfg(tmp_path))
    windows = Endpoint(app.cfg, app.db, windows=True)
    plan = windows.check({"env": {"e_plain": "one", "E_Plain": "two"}})
    assert plan["env"] == {"E_PLAIN": "two"}
    for name in ("path", "Wardroom_Port", "anthropic_base_url"):
        try:
            windows.check({"env": {name: "x"}})
            raise AssertionError(f"{name} was accepted on a Windows host")
        except ValueError as e:
            assert "reserved" in str(e)
    posix = Endpoint(app.cfg, app.db, windows=False)
    assert posix.check({"env": {"e_plain": "one", "E_Plain": "two", "path": "x"}})["env"] == {"e_plain": "one", "E_Plain": "two", "path": "x"}
    for name in ("PATH", "WARDROOM_PORT", "ANTHROPIC_BASE_URL"):
        try:
            posix.check({"env": {name: "x"}})
            raise AssertionError(f"{name} was accepted")
        except ValueError as e:
            assert "reserved" in str(e)


def test_overrides_are_keyed_as_the_operating_system_keys_them(monkeypatch):
    monkeypatch.delenv("E_PLAIN", raising=False)
    monkeypatch.setenv("E_KEPT", "original")
    procenv.set_overrides({"E_PLAIN": "one", "E_KEPT": "two"})
    assert (os.environ["E_PLAIN"], os.environ["E_KEPT"]) == ("one", "two")
    assert procenv.overridden("E_PLAIN") and procenv.process_value("E_PLAIN") is None and procenv.process_value("E_KEPT") == "original"
    procenv.set_overrides({"E_PLAIN": "three"})                    # E_KEPT is no longer in the set: it is restored
    assert os.environ["E_PLAIN"] == "three" and os.environ["E_KEPT"] == "original" and not procenv.overridden("E_KEPT")
    assert "E_PLAIN" not in procenv.child_env() and procenv.child_env()["E_KEPT"] == "original"
    procenv.restore_all()
    assert "E_PLAIN" not in os.environ and os.environ["E_KEPT"] == "original" and procenv.child_env() == dict(os.environ)
