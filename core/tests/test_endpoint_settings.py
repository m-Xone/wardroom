"""The model endpoint and environment settings (docs/API.md §1.6): the rules for each value, that an invalid
request changes nothing, and what is stored where. (Variables in the process: test_endpoint_env.py. Secrets and
boundaries: test_endpoint_secrets.py. Model calls: test_endpoint_live.py. Claude Code's settings file:
test_endpoint_claude.py.) Every value is an obvious fake.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import endpoint_rules as rules, models  # noqa: E402
from wardroom.db import LOCAL  # noqa: E402

from helpers_endpoint import FAKE_HEADER, FAKE_TOKEN, FABLE, GATEWAY, HAIKU, OPUS, SONNET, endpoint_of, make_api, patch, req  # noqa: E402

# ---------------------------------------------------------------------------------------------- the rules

def test_base_url_is_normalised():
    ok = {"": "", "   ": "", None: "",
          "https://gateway.example.com": "https://gateway.example.com",
          " HTTPS://Gateway.Example.COM/ ": "https://gateway.example.com",
          "https://gateway.example.com:8443/anthropic/v1/": "https://gateway.example.com:8443/anthropic/v1",
          "https://gateway.example.com.": "https://gateway.example.com",
          "http://localhost:4000": "http://localhost:4000", "http://127.0.0.1:8080/": "http://127.0.0.1:8080",
          "http://[::1]:8080": "http://[::1]:8080", "http://10.1.2.3": "http://10.1.2.3",
          "http://192.168.1.20:9000/gw": "http://192.168.1.20:9000/gw", "http://172.16.0.9": "http://172.16.0.9",
          "http://llm.internal": "http://llm.internal", "http://box.local:11434": "http://box.local:11434",
          "https://[2606:4700::1111]/v1": "https://[2606:4700::1111]/v1"}
    for given, expected in ok.items():
        assert rules.check_base_url(given) == expected, given
    assert rules.url_host("https://gateway.example.com:8443/anthropic/v1") == "gateway.example.com:8443"
    assert rules.url_host("http://[::1]:8080/x") == "[::1]:8080" and rules.url_host("https://gateway.example.com") == "gateway.example.com"


@pytest.mark.parametrize("bad", [
    "gateway.example.com", "ftp://gateway.example.com", "file:///etc/passwd", "https://", "https:///v1", "//gateway.example.com",
    "https://user:fake-password@gateway.example.com", "https://fake-token@gateway.example.com", "https://gateway.example.com?key=1",
    "https://gateway.example.com/v1?", "https://gateway.example.com/#frag", "https://gateway.example.com/v1#",
    "https://gate way.example.com", "https://gateway.example.com/a b", "https://gateway.example.com\n/v1", "https://gateway.example.com:99999",
    "https://gateway.example.com:abc", "https://gateway.example.com:0", "https://-bad.example.com", "https://exa_mple.com",
    "https://gateway.example.com\\@evil.example", "https://bücher.example", "https://" + "a" * 2000 + ".example.com", 7, ["https://x.example"],
    # plain http is for this machine and private networks only
    "http://gateway.example.com", "http://8.8.8.8", "http://example.com:8080/v1", "http://[2606:4700::1111]",
    "http://[::ffff:8.8.8.8]", "http://localhost.example.com"])
def test_invalid_base_urls_are_rejected(bad):
    with pytest.raises(ValueError):
        rules.check_base_url(bad)


def test_plain_http_is_refused_for_public_hosts_with_the_reason():
    with pytest.raises(ValueError) as e:
        rules.check_base_url("http://gateway.example.com")
    assert "unencrypted" in str(e.value) and "https://" in str(e.value)
    with pytest.raises(ValueError) as e:
        rules.check_base_url("https://user:fake-password@gateway.example.com")
    assert "user name or password" in str(e.value) and "fake-password" not in str(e.value)       # never repeats the value


def test_model_names():
    for good in ("my-opus", "anthropic/claude-opus@2026", "us.anthropic.claude-opus-5-5-v1:0", "a", "A" * 200, " padded "):
        assert rules.check_model_name(good) == good.strip()
    assert rules.check_model_name("") == "" and rules.check_model_name("   ") == ""
    for bad in ("-opus", ".opus", "my opus", "op\nus", "opus;rm", "a" * 201, "模型", 5, None, ["x"]):
        with pytest.raises(ValueError):
            rules.check_model_name(bad)
    assert not rules.MODEL_RE.match("opus\n") and not rules.NAME_RE.match("E_PLAIN\n")       # a trailing newline is not part of a name
    assert [rules.model_variable(m) for m in (OPUS, SONNET, HAIKU, FABLE)] == [
        "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL"]
    assert rules.model_variable("claude-opus-5") is None and rules.model_variable("my-opus") is None
    assert len({models.family(m) for m in models.CATALOG}) == len(models.CATALOG)      # one model per family


def test_variable_names_and_the_reserved_list():
    for good in ("HTTPS_PROXY", "no_proxy", "_X", "A1", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "SSL_CERT_FILE", "A" * 128):
        assert rules.check_name(good, False) == good
    for bad in ("", "1A", "A-B", "A B", "A.B", "A=B", "Ä", "A" * 129, "E_PLAIN\n", " E_PLAIN", None, 5):
        with pytest.raises(ValueError):
            rules.check_name(bad, False)
    reserved = ["PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES",
                "DYLD_LIBRARY_PATH", "HOME", "USERPROFILE", "ANTHROPIC_BASE_URL", "WARDROOM_HOME", "WARDROOM_ANYTHING",
                "STOA_URL", "STOA_X"]
    for name in reserved:
        for windows in (False, True):
            with pytest.raises(ValueError) as e:
                rules.check_name(name, windows)
            assert "reserved" in str(e.value) and ":" in str(e.value), name            # it says why
    assert "own field" in rules.why_refused("ANTHROPIC_BASE_URL", False)
    assert "read once when it starts" in rules.why_refused("WARDROOM_PORT", False)
    assert sorted(rules.RESERVED) == sorted(reserved[:11]) and rules.RESERVED_PREFIXES == ("WARDROOM_", "STOA_")
    # Names compare without regard to case on a Windows host, where `Path` IS `PATH`; exactly everywhere else.
    for name in ("Path", "path", "wardroom_home", "Stoa_Url", "anthropic_base_url", "UserProfile"):
        with pytest.raises(ValueError):
            rules.check_name(name, True)
        assert rules.check_name(name, False) == name
    assert rules.check_name("https_proxy", True) == "HTTPS_PROXY" and rules.check_name("https_proxy", False) == "https_proxy"
    # Names Wardroom cannot honour are refused with the way to get there, not stored as if they did something.
    for name in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "ANTHROPIC_VERTEX_PROJECT_ID",
                 "AWS_BEARER_TOKEN_BEDROCK", "VERTEX_REGION_CLAUDE_5_OPUS"):
        assert "gateway" in rules.why_refused(name, False)
    for name in ("ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL"):
        assert "each role" in rules.why_refused(name, False)


def test_values_are_single_lines_except_the_headers():
    assert rules.check_value("E_PLAIN", "  value with spaces  ") == "value with spaces"
    assert rules.check_value("E_PLAIN", "x" * 8192) == "x" * 8192
    for bad in ("", "   ", "a\nb", "a\rb", "a\x00b", "x" * 8193, "half-a-pair-\ud800", None, 5, True, ["a"], {"a": 1}):
        with pytest.raises(ValueError):
            rules.check_value("E_PLAIN", bad)
    assert rules.check_value("ANTHROPIC_DEFAULT_OPUS_MODEL", "my-opus") == "my-opus"
    with pytest.raises(ValueError) as e:
        rules.check_value("ANTHROPIC_DEFAULT_OPUS_MODEL", "not a model name")
    assert "model name" in str(e.value)
    # The one variable that may span lines, stored in a canonical form.
    assert rules.check_value("ANTHROPIC_CUSTOM_HEADERS", " X-Team:  blue \r\n\r\nX-Trace-Id: abc:def\n") == "X-Team: blue\nX-Trace-Id: abc:def"
    with pytest.raises(ValueError):
        rules.check_value("E_PLAIN", "X-Team: blue\nX-Trace-Id: abc")


def test_custom_headers():
    assert rules.parse_headers("X-Team: blue\nProxy-Authorization: Basic ZmFrZQ==") == {"X-Team": "blue", "Proxy-Authorization": "Basic ZmFrZQ=="}
    assert len(rules.parse_headers("\n".join(f"X-H{i}: v" for i in range(20)))) == 20
    for forbidden in ("Authorization", "authorization", "X-Api-Key", "x-api-key", "anthropic-version", "Anthropic-Beta", "Host",
                      "Content-Length", "content-type", "Transfer-Encoding", "Connection"):
        with pytest.raises(ValueError) as e:
            rules.parse_headers(f"X-Fine: 1\n{forbidden}: {FAKE_HEADER}")
        assert "SDK" in str(e.value) and FAKE_HEADER not in str(e.value)
    for bad in ("no colon here", "X Bad: 1", "X_Bad: 1", ": value", "X-Empty:", "X-Dup: 1\nx-dup: 2", "X-Ctl: a\x07b", "X-Uni: é",
                "A" * 65 + ": 1", "\n".join(f"X-H{i}: v" for i in range(21)), "", "\n\n", 5, None, "X-Long: " + "v" * 8192):
        with pytest.raises(ValueError) as e:
            rules.parse_headers(bad)
        assert FAKE_HEADER not in str(e.value)
    with pytest.raises(ValueError) as e:                  # an error names the line, never what is on it
        rules.parse_headers(f"X-Fine: 1\n{FAKE_HEADER}")
    assert "line 2" in str(e.value) and FAKE_HEADER not in str(e.value)


def test_which_variables_are_secrets():
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "MY_SECRET", "DB_PASSWORD", "db_passwd", "X_AUTH", "AWS_CREDENTIAL_FILE",
                 "SESSION_COOKIE", "ANTHROPIC_CUSTOM_HEADERS", "my_token", "ApiKey"):
        assert rules.is_secret(name), name
    for name in ("HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "ANTHROPIC_DEFAULT_OPUS_MODEL", "E_PLAIN", "LANG"):
        assert not rules.is_secret(name, "plain-value"), name
    # A value that carries credentials inside a URL is treated as a secret whatever the variable is called.
    assert rules.is_secret("HTTPS_PROXY", "http://user:fake-password@127.0.0.1:8080") and rules.is_secret("X", "https://fake-token@host.example")
    assert not rules.is_secret("HTTPS_PROXY", "http://127.0.0.1:8080")


# ---------------------------------------------------------------------------------------------- GET and PATCH

def test_defaults_and_the_shape_of_the_settings_object(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch)
    e = endpoint_of(api)
    assert (e["fallback_base_url"], e["fallback_base_url_source"]) == ("https://api.anthropic.com", "default")
    assert set(e) == {"base_url", "effective_base_url", "base_url_source", "fallback_base_url", "fallback_base_url_source",
                      "default_base_url", "model_names",
                      "effective_model_names", "model_name_sources", "model_name_variables", "env", "reserved",
                      "reserved_prefixes", "names_ignore_case", "max_variables", "claude_settings", "custom"}
    assert (e["base_url"], e["effective_base_url"], e["base_url_source"], e["default_base_url"]) == \
        ("", "https://api.anthropic.com", "default", "https://api.anthropic.com")
    assert e["model_names"] == {m: "" for m in models.CATALOG} and e["effective_model_names"] == {m: m for m in models.CATALOG}
    assert set(e["model_name_sources"].values()) == {"catalogue"} and e["model_name_variables"][OPUS] == "ANTHROPIC_DEFAULT_OPUS_MODEL"
    assert e["env"] == [] and e["custom"] is False and e["max_variables"] == 50
    assert "PATH" in e["reserved"] and "ANTHROPIC_BASE_URL" in e["reserved"] and e["reserved_prefixes"] == ["WARDROOM_", "STOA_"]
    assert e["names_ignore_case"] is (os.name == "nt")
    assert set(e["claude_settings"]) == {"enabled", "path", "path_shown", "path_is_default", "exists", "error", "read_at",
                                         "base_url_host", "names", "overridden", "skipped", "candidates"}
    assert e["claude_settings"]["enabled"] is False                               # off unless the user turns it on
    assert not app.cfg.env_path.exists() and app.db.get_setting("endpoint") is None


def test_patch_stores_each_part_where_it_belongs(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch)
    status, out = patch(api, {"base_url": GATEWAY + "/v1/", "model_names": {OPUS: "my-opus", SONNET: " my-sonnet "},
                              "env": {"E_PLAIN": "plain-value", "E_TOKEN": FAKE_TOKEN}})
    assert status == 200
    e = out["endpoint"]
    assert (e["base_url"], e["effective_base_url"], e["base_url_source"], e["custom"]) == (GATEWAY + "/v1", GATEWAY + "/v1", "settings", True)
    assert e["model_names"] == {OPUS: "my-opus", SONNET: "my-sonnet", HAIKU: "", FABLE: ""}
    assert e["effective_model_names"] == {OPUS: "my-opus", SONNET: "my-sonnet", HAIKU: HAIKU, FABLE: FABLE}
    assert e["model_name_sources"] == {OPUS: "settings", SONNET: "settings", HAIKU: "catalogue", FABLE: "catalogue"}
    assert e["env"] == [
        {"name": "E_PLAIN", "secret": False, "value": "plain-value", "source": "settings", "overrides_process": False, "overrides_claude": False},
        {"name": "E_TOKEN", "secret": True, "value": None, "source": "settings", "overrides_process": False, "overrides_claude": False}]
    # Base URL and model names in the settings table; variables in one file under secrets, and nowhere else.
    assert app.db.get_setting("endpoint") == {"base_url": GATEWAY + "/v1", "model_names": {OPUS: "my-opus", SONNET: "my-sonnet"},
                                              "claude_settings": {"enabled": False, "path": ""}}
    assert json.loads(app.cfg.env_path.read_text(encoding="utf-8")) == {"E_PLAIN": "plain-value", "E_TOKEN": FAKE_TOKEN}
    assert sorted(p.name for p in app.cfg.env_path.parent.iterdir()) == ["api_token", "env.json"]            # no temporary file left behind

    # Partial merges: "" clears one model name, null removes one variable, the rest stays.
    status, out = patch(api, {"model_names": {OPUS: ""}, "env": {"E_PLAIN": None, "E_KEPT": "kept"}})
    e = out["endpoint"]
    assert status == 200 and e["model_names"][OPUS] == "" and e["model_names"][SONNET] == "my-sonnet" and e["base_url"] == GATEWAY + "/v1"
    assert [row["name"] for row in e["env"]] == ["E_KEPT", "E_TOKEN"]
    # Clearing everything leaves nothing stored: the file is gone, and the object says "not custom".
    status, out = patch(api, {"base_url": "", "model_names": {SONNET: ""}, "env": {"E_KEPT": None, "E_TOKEN": None, "E_NEVER_SET": None}})
    assert status == 200 and out["endpoint"]["custom"] is False and out["endpoint"]["env"] == []
    assert not app.cfg.env_path.exists() and out["endpoint"]["base_url_source"] == "default"


BAD_PATCHES = [
    ("endpoint", "not an object"), ("endpoint", ["base_url"]),
    ("endpoint.base_url", {"base_url": "http://gateway.example.com"}), ("endpoint.base_url", {"base_url": "https://u:p@gateway.example.com"}),
    ("endpoint.base_url", {"base_url": 5}), ("endpoint.base_url", {"base_url": "https://gateway.example.com/?q=1"}),
    ("endpoint.base_url", {"base_url": "https://" + "a" * 2000 + ".example"}),
    ("endpoint.model_names", {"model_names": ["my-opus"]}), ("endpoint.model_names", {"model_names": {"claude-opus-9": "x"}}),
    ("endpoint.model_names", {"model_names": {"opus": "x"}}),                     # an alias is not a catalogue id
    (f"endpoint.model_names.{OPUS}", {"model_names": {OPUS: "not a name"}}), (f"endpoint.model_names.{OPUS}", {"model_names": {OPUS: None}}),
    ("endpoint.env", {"env": ["E_PLAIN"]}), ("endpoint.env", {"env": {"1BAD": "x"}}), ("endpoint.env", {"env": {"A-B": "x"}}),
    ("endpoint.env.PATH", {"env": {"PATH": "/tmp"}}), ("endpoint.env.WARDROOM_HOME", {"env": {"WARDROOM_HOME": "/tmp"}}),
    ("endpoint.env.STOA_URL", {"env": {"STOA_URL": "http://127.0.0.1:1"}}), ("endpoint.env.ANTHROPIC_BASE_URL", {"env": {"ANTHROPIC_BASE_URL": GATEWAY}}),
    ("endpoint.env.LD_PRELOAD", {"env": {"LD_PRELOAD": "/tmp/x.so"}}), ("endpoint.env.CLAUDE_CODE_USE_BEDROCK", {"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}}),
    ("endpoint.env.E_PLAIN", {"env": {"E_PLAIN": "two\nlines"}}), ("endpoint.env.E_PLAIN", {"env": {"E_PLAIN": ""}}),
    ("endpoint.env.E_PLAIN", {"env": {"E_PLAIN": 5}}), ("endpoint.env.E_PLAIN", {"env": {"E_PLAIN": "x" * 8193}}),
    ("endpoint.env.ANTHROPIC_CUSTOM_HEADERS", {"env": {"ANTHROPIC_CUSTOM_HEADERS": "Authorization: Bearer " + FAKE_HEADER}}),
    ("endpoint.env.ANTHROPIC_CUSTOM_HEADERS", {"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Fine: 1\nx-api-key: " + FAKE_HEADER}}),
    ("endpoint.env.ANTHROPIC_DEFAULT_OPUS_MODEL", {"env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "not a name"}}),
    ("endpoint.env", {"env": {f"E_MANY_{i}": "x" for i in range(50)}}),          # with the two already set: 52
    ("endpoint.claude_settings", {"claude_settings": True}), ("endpoint.claude_settings.enabled", {"claude_settings": {"enabled": "yes"}}),
    ("endpoint.claude_settings.path", {"claude_settings": {"path": "relative/settings.json"}}),
    ("endpoint.claude_settings.path", {"claude_settings": {"path": str(Path.cwd() / "settings.txt")}}),
    ("endpoint.claude_settings.path", {"claude_settings": {"path": str(Path.cwd() / ("p" * 1000) / "settings.json")}}),
]


def test_an_invalid_patch_changes_nothing(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch)
    assert patch(api, {"base_url": GATEWAY, "model_names": {OPUS: "my-opus"}, "env": {"E_PLAIN": "plain-value", "E_TOKEN": FAKE_TOKEN}})[0] == 200
    before, stored = endpoint_of(api), app.cfg.env_path.read_bytes()
    row, version, rounds = app.db.get_setting("endpoint"), app.endpoint.version, app.store.limits(LOCAL)["max_review_rounds"]
    good = {"base_url": "https://other.example.com", "model_names": {SONNET: "other-sonnet"}, "env": {"E_OTHER": "other"},
            "claude_settings": {"enabled": True}}
    for field, bad in BAD_PATCHES:
        # Each bad part arrives with good parts beside it, in the endpoint and in another slice of Settings.
        body = {**good, **bad} if isinstance(bad, dict) else bad
        if isinstance(bad, dict) and "env" in bad and isinstance(bad["env"], dict):
            body["env"] = {"E_OTHER": "other", **bad["env"]}
        status, out = patch(api, body, limits={"max_review_rounds": 9})
        assert status == 400, (field, bad)
        assert out["error"].startswith(field + ":"), (field, out["error"])            # names the field, then the rule
        assert FAKE_HEADER not in out["error"] and FAKE_TOKEN not in out["error"]
        assert endpoint_of(api) == before and app.cfg.env_path.read_bytes() == stored and app.db.get_setting("endpoint") == row
        assert app.endpoint.version == version and app.store.limits(LOCAL)["max_review_rounds"] == rounds
        assert os.environ.get("E_PLAIN") == "plain-value" and "E_OTHER" not in os.environ
    # An invalid part elsewhere in the same request leaves the endpoint alone too.
    status, _ = req(api, "PATCH", "/api/settings", {"endpoint": good, "profile": {"verbosity": "shouting"}})
    assert status == 400 and endpoint_of(api) == before and "E_OTHER" not in os.environ
    status, _ = req(api, "PATCH", "/api/settings", {"endpoint": good, "egress": {"mode": "private"}})
    assert status == 400 and endpoint_of(api) == before
    assert patch(api, {"unknown_key": 1})[0] == 200 and endpoint_of(api) == before       # ignored, like the rest of PATCH /settings


def test_at_most_fifty_variables(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch)
    assert patch(api, {"env": {f"E_MANY_{i}": "x" for i in range(50)}})[0] == 200
    status, out = patch(api, {"env": {"E_ONE_MORE": "x"}})
    assert status == 400 and "at most 50" in out["error"] and len(endpoint_of(api)["env"]) == 50
    assert patch(api, {"env": {"E_MANY_0": None, "E_ONE_MORE": "x"}})[0] == 200          # replacing one keeps it at fifty
    assert patch(api, {"env": {f"E_MANY_{i}": None for i in range(50)} | {"E_ONE_MORE": None}})[0] == 200
    assert all(not name.startswith(("E_MANY_", "E_ONE_MORE")) for name in os.environ)
