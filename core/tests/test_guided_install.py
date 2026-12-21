"""Installing with questions (ops/wardroomctl.py): just for me, or for others; what happens when no container program is there;
and that each part of a shared install is tried before it is relied on (setup_check.py)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import setup_check, shared  # noqa: E402

from helpers_oidc import provider  # noqa: E402
from test_launcher import context, ctl, done  # noqa: E402


@pytest.fixture
def talk(monkeypatch):
    """A person at a terminal: `talk.answers` are typed one after another, `talk.said` is what they read."""
    class Talk:
        answers: list[str] = []
        said: list[str] = []

        def read(self, prompt=""):
            self.said.append(prompt)
            if not self.answers:
                raise EOFError
            return self.answers.pop(0)

        @property
        def text(self):
            return "\n".join(self.said)
    t = Talk()
    t.answers, t.said = [], []
    monkeypatch.setattr("builtins.input", t.read)
    monkeypatch.setattr(ctl, "say", lambda m="": t.said.append(m))
    monkeypatch.setattr(ctl, "interactive", lambda: True)
    return t


@pytest.fixture
def machine(monkeypatch):
    """Everything an install does to a computer, left out."""
    state = {"sandbox": {"available": True, "mode": "container"}, "engine": ctl.Engine()}
    monkeypatch.setattr(ctl, "build_environment", lambda ctx: None)
    monkeypatch.setattr(ctl, "modules_report", lambda ctx: (True, "all there"))
    monkeypatch.setattr(ctl, "find_engine", lambda env: state["engine"])
    monkeypatch.setattr(ctl, "ensure_image", lambda ctx, engine: None)
    monkeypatch.setattr(ctl, "provision_hint", lambda ctx, sandbox: None)
    monkeypatch.setattr(ctl, "run_probe", lambda ctx: (state["sandbox"], ""))
    return state


NOTHING = {"available": False, "mode": "off", "basic": {"possible": True, "on": False, "problem": "", "warning": ""}}


# ------------------------------------------------------------------ just for me
def test_enter_is_the_answer_for_one_person(tmp_path, talk, machine):
    ctx = context(tmp_path)
    talk.answers = ["", "n"]
    assert ctl.cmd_install(ctx) == 0
    assert "Who is this for?" in talk.text and "Just me  (recommended)" in talk.text and not ctx.shared_path.exists() and talk.said[-1].startswith("Start it with:")
    for word in ("Vault", "recovery", "OpenID"):                       # which are nobody's concern here
        assert word not in talk.text


def test_it_can_be_started_right_away(tmp_path, talk, machine, monkeypatch):
    monkeypatch.setattr(ctl, "cmd_start", lambda ctx: 7)
    talk.answers = ["", ""]
    assert ctl.cmd_install(context(tmp_path, WARDROOM_PYTHON=sys.executable)) == 7 and "Who is this for?" in talk.text


def test_it_is_asked_once_and_never_where_nobody_answers(tmp_path, talk, machine, monkeypatch):
    ctx = context(tmp_path)
    ctx.home.mkdir(parents=True)
    (ctx.home / "wardroom.db").touch()
    talk.answers = ["n"]
    assert ctl.cmd_install(ctx) == 0 and "Who is this for?" not in talk.text
    monkeypatch.setattr(ctl, "interactive", lambda: False)
    machine["sandbox"] = NOTHING
    assert ctl.cmd_install(context(tmp_path / "b")) == 0 and "Your choice" not in talk.text and "basic protection in Settings" in talk.text
    with pytest.raises(ctl.LauncherError, match="in a terminal"):
        ctl.cmd_install(context(tmp_path / "c"), "others")


@pytest.mark.parametrize("answer, wished", [("1", True), ("", True), ("2", False)])
def test_without_a_container_program_basic_protection_is_offered(tmp_path, talk, machine, answer, wished):
    machine["sandbox"] = {**NOTHING, "basic": {**NOTHING["basic"], "warning": "Not guaranteed."}}
    ctx = context(tmp_path)
    talk.answers = ["7", answer, "n"]
    assert ctl.cmd_install(ctx, "me") == 0
    assert "cannot run code on this computer yet" in talk.text and "Weaker than a container. Not guaranteed." in talk.text and "number from 1 to 2" in talk.text
    assert ctx.wishes_path.exists() is wished


def test_where_it_does_not_exist_it_is_not_offered(tmp_path, talk, machine):
    machine["sandbox"], machine["engine"] = {**NOTHING, "basic": {"possible": False}}, ctl.Engine(name="docker", path="/d")
    talk.answers = ["n"]
    assert ctl.cmd_install(context(tmp_path), "me") == 0
    assert "docker is installed but not running" in talk.text and "Your choice" not in talk.text


@pytest.mark.parametrize("answer, expected", [({"sandbox": {"mode": "basic"}}, "agents can run code"), (None, "could not be turned on (see Settings"),
                                              ({"sandbox": {"mode": "off", "basic": {"problem": "a file could be read"}}}, "(a file could be read)")])
def test_the_first_start_does_what_was_chosen_once(tmp_path, talk, monkeypatch, answer, expected):
    ctx, asked = context(tmp_path), []
    ctl.write_atomic(ctx.wishes_path, json.dumps({"basic": True})) if ctx.home.mkdir(parents=True) is None else None
    monkeypatch.setattr(ctl, "core_json", lambda c, path, **k: asked.append((path, k["method"], k["body"])) or answer)
    ctl.fulfil_wishes(ctx)
    ctl.fulfil_wishes(ctx)
    assert asked == [("/api/settings", "PATCH", {"sandbox": {"basic": True}})] and expected in talk.text


# ------------------------------------------------------------------ for others
def answers(secret):
    return ["https://w.example.org", "https://idp.example.org", "wardroom", str(secret), "admins", "https://vault.example.org", "wardroom", "token"]


def test_each_part_is_tried_before_the_next(tmp_path, talk, machine, monkeypatch):
    ctx, tried = context(tmp_path), []

    def check(c, values, what):
        tried.append(what)
        return len(tried) != 1, "no answer" if len(tried) == 1 else "works"
    monkeypatch.setattr(ctl, "check_setup", check)
    given = answers(tmp_path / "secret")
    talk.answers = ["2", *given[:5], "1", "https://right.example.org", "", "", "", *given[5:]]
    assert ctl.cmd_install(ctx) == 0
    kept = json.loads(ctx.shared_path.read_text(encoding="utf-8"))
    assert tried == ["sign-in", "sign-in", "keys"] and "NOT WORKING: no answer" in talk.text
    assert kept["WARDROOM_OIDC_ISSUER"] == "https://right.example.org" and kept["WARDROOM_OIDC_ADMIN_GROUP"] == "admins"       # Enter keeps what was there
    assert "https://w.example.org/auth/callback" in talk.text and "recovery create" in talk.text and "Start Wardroom now" not in talk.text
    if os.name != "nt":
        assert ctx.shared_path.stat().st_mode & 0o077 == 0
    again = context(tmp_path)
    assert again.env["WARDROOM_OIDC_ISSUER"] == "https://right.example.org" and ctl.service_env(again)["WARDROOM_ENCRYPTION"] == "vault"
    assert context(tmp_path, WARDROOM_OIDC_ISSUER="https://x.example").env["WARDROOM_OIDC_ISSUER"] == "https://x.example"
    with pytest.raises(ctl.LauncherError, match="set up for others"):
        ctl.cmd_install(again, "me")


def test_it_can_be_stopped_and_taken_up(tmp_path, talk, machine, monkeypatch):
    monkeypatch.setattr(ctl, "check_setup", lambda *a: (True, "works"))
    given = answers("")
    talk.answers = ["2", *given[:2]]
    with pytest.raises(ctl.LauncherError, match="nobody to answer"):
        ctl.cmd_install(context(tmp_path))
    ctx = context(tmp_path)
    assert json.loads(ctx.shared_path.read_text())["WARDROOM_PUBLIC_URL"] == given[0]
    talk.answers = ["", *given[1:]]
    assert ctl.cmd_install(ctx) == 0                                   # it knows what it is, and does not ask again


@pytest.mark.parametrize("text", ["{", "[]", '{"PATH": "x"}', '{"WARDROOM_PORT": 1}'])
def test_settings_that_cannot_be_read_do_not_make_it_a_local_install(tmp_path, text):
    ctx = context(tmp_path)
    ctx.home.mkdir(parents=True)
    ctx.shared_path.write_text(text)
    with pytest.raises(ctl.LauncherError, match="shared.json"):
        context(tmp_path)


def test_damaged_settings_can_be_entered_again(tmp_path, talk, machine, monkeypatch):
    ctx = context(tmp_path)
    ctx.home.mkdir(parents=True)
    ctx.shared_path.write_text("{ damaged")
    for name, value in (("WARDROOM_HOME", ctx.home), ("STOA_HOME", ctx.stoa_home)):
        monkeypatch.setenv(name, str(value))
    monkeypatch.setattr(ctl, "check_setup", lambda *a: (True, "works"))
    assert ctl.main(["install", "--for", "me"]) == 1 and ctl.main(["start"]) == 1 and ctx.shared_path.read_text() == "{ damaged"
    assert ctl.main(["install", "--for", "others"]) == 1               # stopped at the first question: it is still no local install
    assert ctx.shared_path.read_text() == "{ damaged"
    talk.answers = answers("")
    assert ctl.main(["install", "--for", "others"]) == 0 and "start from the beginning" in talk.text
    assert json.loads(ctx.shared_path.read_text())["WARDROOM_VAULT_KEY"] == "wardroom"
    kept = list(ctx.home.glob("shared.json.damaged-*"))
    assert kept and all(p.read_text() == "{ damaged" and (os.name == "nt" or p.stat().st_mode & 0o077 == 0) for p in kept)


def test_the_environment_and_the_file(tmp_path, talk, machine, monkeypatch):
    """Set to nothing is not set; what is set comes first, is said, and is what gets tried."""
    ctl.write_private(context(tmp_path).shared_path, json.dumps({"WARDROOM_ENCRYPTION": "vault", "WARDROOM_OIDC_ISSUER": "https://saved.example"}))
    empty = context(tmp_path, WARDROOM_ENCRYPTION="", WARDROOM_OIDC_ISSUER="")
    assert ctl.service_env(empty)["WARDROOM_ENCRYPTION"] == "vault" and empty.env["WARDROOM_OIDC_ISSUER"] == "https://saved.example"
    ctx, seen = context(tmp_path, WARDROOM_OIDC_ISSUER="https://set.example"), []

    def run(command, **k):
        seen.append(k["env"]["WARDROOM_OIDC_ISSUER"])
        return done(stdout="works")
    real = ctl.check_setup
    monkeypatch.setattr(ctl, "check_setup", lambda c, values, what: real(c, values, what, run))
    given = answers("")
    talk.answers = [given[0], *given[2:]]                              # the issuer is not asked for
    ctl.set_up_shared(ctx)
    assert set(seen) == {"https://set.example"} and "WARDROOM_OIDC_ISSUER is set in this environment" in talk.text
    ctl.check_setup(ctx, {"WARDROOM_OIDC_ISSUER": "https://other.example"}, "sign-in")
    assert seen[-1] == "https://set.example"


@pytest.mark.skipif(sys.platform == "win32", reason="a script for Linux")
def test_the_linux_script_does_not_start_a_shared_install_as_a_local_one(tmp_path):
    import subprocess
    home = tmp_path / "w"
    (home / "venv" / "bin").mkdir(parents=True)
    (home / "venv" / "bin" / "python").symlink_to(sys.executable)
    (home / "shared.json").write_text("{}")
    r = subprocess.run(["bash", str(ctl.REPO / "ops" / "run.sh")], env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "WARDROOM_HOME": str(home), "WARDROOM_SG": "1"},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "./wardroom start" in r.stderr and not (home / "run.pid").exists()


def test_the_kit_puts_its_setting_in_place(tmp_path, talk, monkeypatch):
    ctx = context(tmp_path)
    ctl.write_private(ctx.shared_path, json.dumps({"WARDROOM_ENCRYPTION": "vault"}))
    monkeypatch.setattr(ctl, "not_installed", lambda c: None)

    def run(command, cwd, env):
        assert command[-2:] == ["wardroom.recovery_kit", "create"]
        Path(env["WARDROOM_RECOVERY_KEY_OUT"]).write_text("PUBLIC\n")
        return done()
    monkeypatch.setattr(ctl.subprocess, "run", run)
    assert ctl.cmd_recovery(ctx, "create") == 0
    assert json.loads(ctx.shared_path.read_text()) == {"WARDROOM_ENCRYPTION": "vault", "WARDROOM_RECOVERY_KEY": "PUBLIC"}
    assert sorted(p.name for p in ctx.home.iterdir()) == ["shared.json"]


# ------------------------------------------------------------------ the checks themselves
def test_the_checks(tmp_path, capsys):
    import time

    async def with_provider():
        async with provider(tmp_path, time.time) as (fake, settings):
            env = {"WARDROOM_PUBLIC_URL": "https://w.example.org", "WARDROOM_OIDC_ISSUER": settings.issuer, "WARDROOM_OIDC_CLIENT_ID": settings.client_id}
            assert await asyncio.to_thread(setup_check.main, ["sign-in"], env) == 0
            assert shared.from_environment(env)
            return env
    env = asyncio.run(with_provider())
    assert "answers" in capsys.readouterr().out
    assert setup_check.main(["sign-in"], env) == 1                     # it is gone now
    assert setup_check.main(["sign-in"], {**env, "WARDROOM_OIDC_CLIENT_SECRET_FILE": str(tmp_path / "none")}) == 1 and "cannot be read" in capsys.readouterr().out
    assert setup_check.main(["sign-in"], {}) == 1 and setup_check.main(["keys"], {}) == 1 and setup_check.main([], {}) == 2
    assert setup_check.main(["keys"], {"WARDROOM_ENCRYPTION": "file"}) == 0
    (tmp_path / "token").write_text("t")
    assert setup_check.main(["keys"], {"WARDROOM_ENCRYPTION": "vault", "WARDROOM_VAULT_URL": "http://127.0.0.1:1", "WARDROOM_VAULT_KEY": "w",
                                       "WARDROOM_VAULT_TOKEN_FILE": str(tmp_path / "token")}) == 1
    assert capsys.readouterr().out.count("\n") >= 5
