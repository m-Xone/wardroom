"""The cross-platform launcher, ops/wardroomctl.py: paths, command construction, the run lock, failure handling.

Run from the repo root:  python -m pytest core/tests -q
"""
from __future__ import annotations

import importlib.util
import json
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core"))
sys.path.append(str(REPO / "stoa"))

_spec = importlib.util.spec_from_file_location("wardroomctl", REPO / "ops" / "wardroomctl.py")
ctl = importlib.util.module_from_spec(_spec)
sys.modules["wardroomctl"] = ctl
_spec.loader.exec_module(ctl)


def context(tmp_path: Path, platform: str = sys.platform, **env: str):
    values = {"WARDROOM_HOME": str(tmp_path / "wardroom"), "STOA_HOME": str(tmp_path / "stoa"), **env}
    return ctl.make_context(values, platform=platform)


def done(code: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)


# ------------------------------------------------------------------ data directories

@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_default_directories_per_platform_and_agreement_with_the_services(tmp_path: Path, platform: str) -> None:
    from stoa import config as stoa_config
    from wardroom import config as core_config

    home, local = tmp_path / "u", tmp_path / "local"
    env = {"LOCALAPPDATA": str(local)} if platform == "win32" else {}
    expected = {
        "linux": (home / ".local" / "share" / "wardroom", home / ".local" / "share" / "stoa"),
        "darwin": (home / "Library" / "Application Support" / "Wardroom", home / "Library" / "Application Support" / "Stoa"),
        "win32": (local / "Wardroom", local / "Stoa"),
    }[platform]
    ctx = ctl.make_context(env, platform=platform, user_home=home)
    assert (ctx.home, ctx.stoa_home) == expected
    for name, path in zip(("wardroom", "stoa"), expected):      # launcher, core and Stoa must never disagree
        assert ctl.default_home(name, platform=platform, env=env, home=home) == path
        assert core_config.default_home(name, platform=platform, env=env, home=home) == path
        assert stoa_config.default_home(name, platform=platform, env=env, home=home) == path


def test_windows_without_localappdata_and_explicit_directories(tmp_path: Path) -> None:
    ctx = ctl.make_context({}, platform="win32", user_home=tmp_path)
    assert (ctx.home, ctx.stoa_home) == (tmp_path / "AppData" / "Local" / "Wardroom", tmp_path / "AppData" / "Local" / "Stoa")
    for platform in ("linux", "darwin", "win32"):
        ctx = context(tmp_path, platform)
        assert (ctx.home, ctx.stoa_home) == (tmp_path / "wardroom", tmp_path / "stoa")      # the variables always win


def test_context_paths_ports_and_command_name(tmp_path: Path) -> None:
    posix, windows = context(tmp_path, "linux"), context(tmp_path, "win32")
    assert posix.python == tmp_path / "wardroom" / "venv" / "bin" / "python"
    assert windows.python == tmp_path / "wardroom" / "venv" / "Scripts" / "python.exe"
    assert context(tmp_path, "darwin").python == posix.python
    assert context(tmp_path, "linux", WARDROOM_PYTHON="/opt/py/bin/python3").python == Path("/opt/py/bin/python3")
    assert (posix.port, posix.stoa_port, posix.url, posix.probe_url) == (7700, 7800, "http://localhost:7700", "http://127.0.0.1:7700")
    custom = context(tmp_path, "linux", WARDROOM_PORT="7721", STOA_PORT="7821")
    assert (custom.port, custom.stoa_port) == (7721, 7821)
    assert (posix.pid_path, posix.lock_path, posix.token_path) == (
        tmp_path / "wardroom" / "run.pid", tmp_path / "wardroom" / "run.lock", tmp_path / "stoa" / "token")
    assert posix.cli == "python3 ops/wardroomctl.py" and windows.cli == "python ops\\wardroomctl.py"
    assert context(tmp_path, "darwin", WARDROOM_CLI="./wardroom").cli == "./wardroom"
    for bad in ("http", "0", "65536", "-1", "77 00"):
        with pytest.raises(ctl.LauncherError, match="WARDROOM_PORT"):
            context(tmp_path, "linux", WARDROOM_PORT=bad)


def test_services_always_get_both_directories_and_find_each_other(tmp_path: Path) -> None:
    env = ctl.service_env(context(tmp_path, "darwin", WARDROOM_PORT="7721", STOA_PORT="7821", PATH="/usr/bin"))
    assert env["WARDROOM_HOME"] == str(tmp_path / "wardroom") and env["STOA_HOME"] == str(tmp_path / "stoa")
    assert (env["WARDROOM_PORT"], env["STOA_PORT"]) == ("7721", "7821")
    assert (env["STOA_URL"], env["STOA_PUBLIC_URL"]) == ("http://127.0.0.1:7821", "http://localhost:7821")
    assert env["PATH"] == "/usr/bin" and "WARDROOM_LLM" not in env
    assert ctl.service_env(context(tmp_path), mock=True)["WARDROOM_LLM"] == "mock"
    kept = ctl.service_env(context(tmp_path, STOA_URL="http://127.0.0.1:9", STOA_PUBLIC_URL="http://apps.test", STOA_PUBLIC_PORT="80"))
    assert (kept["STOA_URL"], kept["STOA_PUBLIC_URL"]) == ("http://127.0.0.1:9", "http://apps.test")
    assert ctl.service_env(context(tmp_path, STOA_PUBLIC_PORT="8080"))["STOA_PUBLIC_URL"] == "http://localhost:8080"
    # With no variables set at all, the directories are still passed explicitly.
    bare = ctl.service_env(ctl.make_context({}, platform="linux", user_home=tmp_path))
    assert bare["WARDROOM_HOME"] == str(tmp_path / ".local" / "share" / "wardroom")
    assert bare["STOA_HOME"] == str(tmp_path / ".local" / "share" / "stoa")


# ------------------------------------------------------------------ command construction

def test_service_and_supervisor_commands(tmp_path: Path) -> None:
    ctx = context(tmp_path, "linux")
    stoa, core = ctl.services(ctx)
    python = str(tmp_path / "wardroom" / "venv" / "bin" / "python")
    assert (stoa.name, stoa.argv, stoa.cwd) == ("stoa", [python, "-m", "stoa"], REPO / "stoa")
    assert (core.name, core.argv, core.cwd) == ("core", [python, "-m", "wardroom"], REPO / "core")
    script = str(REPO / "ops" / "wardroomctl.py")
    assert ctl.supervise_command(mock=False) == [sys.executable, script, "supervise"]
    assert ctl.supervise_command(mock=True) == [sys.executable, script, "supervise", "--mock"]


def test_detaching_and_child_options_per_platform() -> None:
    assert ctl.detach_options("linux") == ctl.detach_options("darwin") == [{"start_new_session": True}]
    assert ctl.child_options("linux") == ctl.child_options("darwin") == {}
    no_window, new_group, breakaway = 0x08000000, 0x00000200, 0x01000000
    assert ctl.detach_options("win32") == [{"creationflags": no_window | new_group | breakaway},
                                           {"creationflags": no_window | new_group}]
    assert ctl.child_options("win32") == {"creationflags": new_group}


def test_install_commands(tmp_path: Path) -> None:
    ctx = context(tmp_path, "linux")
    python, requirements = str(ctx.python), str(REPO / "ops" / "requirements.txt")
    pip = [python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check"]
    assert ctl.venv_commands(ctx) == [[sys.executable, "-m", "venv", str(tmp_path / "wardroom" / "venv")],
                                      [*pip, "--upgrade", "pip"], [*pip, "-r", requirements]]
    ctx.python.parent.mkdir(parents=True)
    ctx.python.write_text("")       # an environment that already exists is not created again
    assert ctl.venv_commands(ctx) == [[*pip, "--upgrade", "pip"], [*pip, "-r", requirements]]
    engine = ctl.Engine("docker", "/usr/bin/docker", True, ("runc",))
    sandbox = str(REPO / "ops" / "sandbox")
    assert ctl.image_build_command(engine, {}) == ["/usr/bin/docker", "build", "-t", "wardroom-sandbox:latest", sandbox]
    assert ctl.image_build_command(engine, {"WARDROOM_SANDBOX_UID": "1001"}) == [
        "/usr/bin/docker", "build", "-t", "wardroom-sandbox:latest", "--build-arg", "AGENT_UID=1001", sandbox]


@pytest.mark.skipif(os.name != "posix", reason="virtual environments link to their Python only on POSIX")
def test_an_environment_whose_python_was_removed_is_rebuilt(tmp_path: Path) -> None:
    ctx = context(tmp_path)
    (ctx.venv_dir / "bin").mkdir(parents=True)
    for name in ("python", "python3", f"python3.{sys.version_info[1]}"):
        (ctx.venv_dir / "bin" / name).symlink_to(tmp_path / "gone" / name)
    command = ctl.venv_commands(ctx)[0]
    assert "--clear" in command
    assert subprocess.run(command, capture_output=True, timeout=120).returncode == 0
    assert ctx.python.is_file()


def test_environment_build_tolerates_a_failed_pip_but_not_a_failed_venv(tmp_path: Path, capsys) -> None:
    ctx = context(tmp_path, "linux")
    ran: list[str] = []

    def run(failing: str):
        def call(command, **_options):
            ran.append(command[2] if command[2] == "venv" else command[-2])
            if command[2] == "venv":       # what `python -m venv` leaves even when it fails for lack of ensurepip
                ctx.python.parent.mkdir(parents=True, exist_ok=True)
                ctx.python.write_text("")
            return done(1 if ran[-1] == failing else 0)
        return call

    ctl.build_environment(ctx, run(failing="-r"))       # no network: a warning, and the caller checks the packages
    assert ran == ["venv", "--upgrade", "-r"] and "WARNING: this did not succeed" in capsys.readouterr().out
    ran.clear()
    ctl.build_environment(ctx, run(failing="nothing"))
    assert ran == ["--upgrade", "-r"]                   # the environment exists now: not created twice
    ran.clear()
    ctx.python.unlink()
    with pytest.raises(ctl.LauncherError, match="python3-venv"):
        ctl.build_environment(ctx, run(failing="venv"))
    assert ran == ["venv"] and not ctx.venv_dir.exists()        # the half-made environment is gone, so a retry starts clean
    with pytest.raises(ctl.LauncherError) as raised:
        ctl.build_environment(context(tmp_path, "darwin"), run(failing="venv"))
    assert "apt" not in str(raised.value)               # Debian advice only on Linux


def test_image_is_built_only_when_missing_and_a_failed_build_is_not_fatal(tmp_path: Path, capsys) -> None:
    engine = ctl.Engine("docker", "/usr/bin/docker", True)
    calls: list[list[str]] = []

    def runner(inspect: int, build: int = 0):
        def run(command, **_options):
            calls.append(command)
            return done(inspect if command[1] == "image" else build)
        return run

    ctl.ensure_image(context(tmp_path), engine, runner(0))
    assert calls == [["/usr/bin/docker", "image", "inspect", "wardroom-sandbox:latest"]]
    calls.clear()
    ctl.ensure_image(context(tmp_path), engine, runner(1, build=1))      # must not raise
    assert [call[1] for call in calls] == ["image", "build"]
    assert "WARNING: the sandbox image could not be built" in capsys.readouterr().out
    calls.clear()
    ctl.ensure_image(context(tmp_path, WARDROOM_SANDBOX_IMAGE="mine:1"), engine, runner(1))
    assert [call[1] for call in calls] == ["image"]     # somebody else's image is never built here
    calls.clear()
    ctl.ensure_image(context(tmp_path), ctl.Engine("docker", "/usr/bin/docker", False), runner(1))
    ctl.ensure_image(context(tmp_path), ctl.Engine(), runner(1))
    assert calls == []                                  # no engine, nothing to do


def test_login_never_downloads_outside_linux(tmp_path: Path) -> None:
    everything = lambda name: f"/usr/bin/{name}"  # noqa: E731
    nothing = lambda name: None  # noqa: E731
    for platform in ("linux", "darwin", "win32"):
        assert ctl.login_command(context(tmp_path, platform), "/x/ant", nothing) == ["/x/ant", "auth", "login"]
    assert ctl.login_command(context(tmp_path, "linux"), None, everything) == ["bash", str(REPO / "ops" / "ctl.sh"), "login"]
    assert ctl.login_command(context(tmp_path, "linux"), None, nothing) is None
    assert ctl.login_command(context(tmp_path, "darwin"), None, everything) is None
    assert ctl.login_command(context(tmp_path, "win32"), None, everything) is None
    text = ctl.ant_missing_text(context(tmp_path, "darwin", WARDROOM_CLI="./wardroom"))
    assert "https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart" in text
    assert "./wardroom login" in text and "paste an API key or an OAuth token" in text
    assert "https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart" in (REPO / "ops" / "ctl.sh").read_text(encoding="utf-8")


def test_apache_ant_is_not_mistaken_for_anthropics_cli(tmp_path: Path) -> None:
    assert ctl.is_anthropic_ant("ant", lambda *_a, **_k: done(0, "ant 2.9.0\n")) is True
    assert ctl.is_anthropic_ant("ant", lambda *_a, **_k: done(0, "Apache Ant(TM) version 1.10.14\n")) is False
    assert ctl.is_anthropic_ant("ant", lambda *_a, **_k: done(1, "", "Unknown argument: --version\n")) is False

    def missing(*_a, **_k):
        raise FileNotFoundError("ant")

    assert ctl.is_anthropic_ant("ant", missing) is False
    found = ctl.find_ant(context(tmp_path, "linux"), lambda name: None, lambda *_a, **_k: done(0, "ant 2.9.0"), user_home=tmp_path)
    assert found is None
    local = tmp_path / ".local" / "bin" / "ant"
    local.parent.mkdir(parents=True)
    local.write_text("")
    assert ctl.find_ant(context(tmp_path, "linux"), lambda name: None, lambda *_a, **_k: done(0, "ant 2.9.0"), user_home=tmp_path) == str(local)
    assert ctl.find_ant(context(tmp_path, "linux"), lambda name: "/usr/bin/ant", lambda *_a, **_k: done(0, "Apache Ant"), user_home=tmp_path / "none") is None


# ------------------------------------------------------------------ the sandbox probe, consumed defensively

TIERED = {"available": True, "mode": "container", "engine": "docker", "runtime": "runc", "image": "wardroom-sandbox:latest",
          "isolation": "an ordinary container", "reduced": True, "improve": ["install gVisor", "run ops/provision.sh"],
          "detail": "Docker 27"}


def test_probe_failures_never_fail_the_caller(tmp_path: Path) -> None:
    ctx = context(tmp_path)

    def raising(error: Exception):
        def run(*_a, **_k):
            raise error
        return run

    cases = [
        (lambda *_a, **_k: done(1, "", "C:\\py\\python.exe: No module named wardroom.sandbox_probe\n"), "no sandbox probe"),
        (lambda *_a, **_k: done(2, "", "Traceback...\nRuntimeError: boom\n"), "RuntimeError: boom"),
        (lambda *_a, **_k: done(3), "exit 3"),
        (lambda *_a, **_k: done(0, "not json at all"), "did not print JSON"),
        (lambda *_a, **_k: done(0, "[1, 2]"), "JSON object"),
        (lambda *_a, **_k: done(0, ""), "did not print JSON"),
        (raising(FileNotFoundError("python")), "could not be run"),
        (raising(subprocess.TimeoutExpired("probe", 120)), "did not finish"),
    ]
    for run, reason in cases:
        result, why = ctl.run_probe(ctx, run)
        assert result is None and reason in why
        assert ctl.isolation_lines(result, why) == [f"The isolation tier could not be determined ({why})."]
    seen: dict = {}

    def good(command, **options):
        seen.update(command=command, **options)
        return done(0, json.dumps(TIERED))

    assert ctl.run_probe(ctx, good) == (TIERED, "")
    assert seen["command"] == [str(ctx.python), "-m", "wardroom.sandbox_probe"] and seen["cwd"] == REPO / "core"
    assert seen["env"]["WARDROOM_HOME"] == str(ctx.home) and seen["env"]["STOA_HOME"] == str(ctx.stoa_home)


def test_isolation_report_for_every_shape_of_answer() -> None:
    lines = ctl.isolation_lines({**TIERED, "egress": {"mode": "allowlist", "enforced_by": "proxy", "detail": "Through the proxy."}})
    assert lines[0] == "tier container (reduced isolation): an ordinary container"
    assert "engine: docker, runtime: runc" in lines
    assert "network: allowlist (only listed sites), enforced by the proxy. Through the proxy." in lines
    # an unknown mode is shown as given, never as raw JSON; nothing is enforced when no sandbox can run
    assert "network: filtered" in ctl.isolation_lines({**TIERED, "egress": {"mode": "filtered", "enforced_by": "none"}})
    assert not any(line.startswith("network") for line in ctl.isolation_lines({**TIERED, "egress": {}}))
    assert "to improve: install gVisor; run ops/provision.sh" in lines
    assert ctl.isolation_lines({"mode": "gvisor", "isolation": "gVisor", "reduced": False, "improve": ""}) == ["tier gvisor: gVisor"]
    off = ctl.isolation_lines({"available": False, "mode": "off", "isolation": "none", "improve": "install Docker", "detail": "no engine"})
    assert off == ["tier off: none", "not ready: no engine", "to improve: install Docker"]
    # The core before the tiers existed: availability and a detail line only.
    old = ctl.isolation_lines({"available": False, "runtime": "runsc", "image": "x", "detail": "docker is not available"})
    assert old == ["The isolation tier could not be determined; sandboxes are not ready: docker is not available"]
    assert ctl.isolation_lines(None) == ["The isolation tier could not be determined (no answer)."]
    assert ctl.isolation_lines("nonsense") == ["The isolation tier could not be determined (no answer)."]
    assert ctl.isolation_lines({"mode": None, "available": True}) == ["The isolation tier could not be determined; sandboxes are ready."]


def test_engine_detection_prefers_one_that_answers() -> None:
    def which(*present: str):
        return lambda name: f"/usr/bin/{name}" if name in present else None

    def run(replies: dict[str, list]):
        def call(command, **_options):
            queue = replies[os.path.basename(command[0])]
            return queue.pop(0) if len(queue) > 1 else queue[0]
        return call

    runtimes = done(0, '{"runc": {}, "runsc": {}}\n')
    down = done(1, "", "Cannot connect to the Docker daemon. Is the docker daemon running?\n")
    engine = ctl.find_engine({}, which("docker", "podman"), run({"docker": [runtimes]}))
    assert (engine.name, engine.reachable, engine.runtimes) == ("docker", True, ("runc", "runsc"))
    assert engine.describe() == "docker, runtimes: runc, runsc"
    podman = {"podman": [done(125, "", "Error: can't evaluate field Runtimes\n"), done(0, "host:\n")]}
    engine = ctl.find_engine({}, which("podman"), run(podman))
    assert (engine.name, engine.reachable, engine.runtimes) == ("podman", True, ()) and "default only" in engine.describe()
    engine = ctl.find_engine({}, which("docker", "podman"), run({"docker": [down], **{"podman": [done(125), done(0)]}}))
    assert (engine.name, engine.reachable) == ("podman", True)      # Docker is installed but stopped; Podman answers
    engine = ctl.find_engine({}, which("docker"), run({"docker": [down]}))
    assert (engine.name, engine.reachable) == ("docker", False) and "Is the docker daemon running?" in engine.describe()
    assert ctl.find_engine({}, which(), run({})) == ctl.Engine() and "none found" in ctl.Engine().describe()
    engine = ctl.find_engine({"WARDROOM_DOCKER": "nerdctl"}, which("docker", "nerdctl"), run({"nerdctl": [runtimes]}))
    assert engine.name == "nerdctl"                                 # an explicit choice is the only candidate
    assert ctl.find_engine({"WARDROOM_DOCKER": "nerdctl"}, which("docker"), run({})) == ctl.Engine()


# ------------------------------------------------------------------ ports

def test_port_states_and_what_to_do_about_them() -> None:
    def state(health, connects: bool, bindable: bool = True) -> str:
        return ctl.port_state(7799, fetch=lambda url, **_k: health, connects=lambda port: connects, bindable=lambda port: bindable)

    assert state(None, False) == "free"
    assert state(None, False, bindable=False) == "blocked"
    assert state({"ok": True, "version": "0.1.0", "uptime_s": 3}, True) == "wardroom"
    assert state({"ok": True, "docker": False, "runtime": None}, True) == "stoa"
    assert state({"ok": True}, True) == state(None, True) == state(["x"], True) == "other"
    assert state({"ok": True, "version": "0.1.0"}, False) == "free"     # nothing accepts connections: nothing is asked
    assert ctl.port_problem(7700, "WARDROOM_PORT", "free") is None
    for found, words in (("other", "in use by another program"), ("blocked", "cannot be used"),
                         ("wardroom", "did not start"), ("stoa", "did not start")):
        problem = ctl.port_problem(7700, "WARDROOM_PORT", found)
        assert words in problem and "7700" in problem and "WARDROOM_PORT" in problem
    # Messages must be true on every OS: only Windows can have a second install inside WSL.
    assert "WSL" in ctl.another_install("win32")
    assert "WSL" not in ctl.another_install("darwin") and "WSL" not in ctl.another_install("linux")


def test_a_real_listener_makes_its_port_other_and_a_closed_one_free() -> None:
    import socket

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        port = listener.getsockname()[1]
        assert ctl.tcp_connects(port) is True
        assert ctl.port_state(port, fetch=lambda url, **_k: None) == "other"
    assert ctl.tcp_connects(port) is False and ctl.can_bind(port) is True and ctl.port_state(port) == "free"
    assert ctl.http_json(f"http://127.0.0.1:{port}/api/health", timeout=2) is None      # refused: None, not an exception


# ------------------------------------------------------------------ the run lock, the pid file, stopping

def test_lock_is_exclusive_and_released_with_its_holder(tmp_path: Path) -> None:
    ctx = context(tmp_path)
    assert ctl.supervisor_running(ctx) is False and not ctx.home.exists()   # asking must not create anything
    ctx.home.mkdir(parents=True)
    held = ctl.acquire_lock(ctx.lock_path)
    assert held is not None
    assert ctl.acquire_lock(ctx.lock_path) is None and ctl.supervisor_running(ctx) is True
    assert ctl.Supervisor(ctx, run=[]).run() == 0       # a second supervisor refuses to start...
    assert not ctx.pid_path.exists()                    # ...and leaves no trace
    held.close()
    assert ctl.supervisor_running(ctx) is False


def test_another_process_holding_the_lock_is_seen_and_its_death_releases_it(tmp_path: Path) -> None:
    ctx = context(tmp_path)
    ctx.home.mkdir(parents=True)
    script = ("import sys, time; sys.path.insert(0, sys.argv[1]); import wardroomctl; "
              "from pathlib import Path; lock = wardroomctl.acquire_lock(Path(sys.argv[2])); "
              "print('locked' if lock else 'refused', flush=True); time.sleep(120)")
    holder = subprocess.Popen([sys.executable, "-c", script, str(REPO / "ops"), str(ctx.lock_path)],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        assert ctl.supervisor_running(ctx) is True
    finally:
        holder.kill()       # no clean-up at all: the operating system must drop the lock
        holder.wait(timeout=30)
        holder.stdout.close()
    assert ctl.wait_until(lambda: not ctl.supervisor_running(ctx), 10)


def test_stale_pid_file_is_never_trusted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    ctx = context(tmp_path, WARDROOM_PORT="1", STOA_PORT="2")
    ctx.home.mkdir(parents=True)
    ctx.pid_path.write_text(f"{os.getpid()}\n")     # a live process that is NOT a supervisor: this test itself
    ctx.stop_path.write_text("")
    monkeypatch.setattr(ctl, "port_state", lambda port: "free")

    def must_not_run(*_a, **_k):
        raise AssertionError("a stale pid file must never lead to a process being signalled")

    monkeypatch.setattr(ctl, "stop_posix", must_not_run)
    monkeypatch.setattr(ctl, "stop_windows", must_not_run)
    assert ctl.supervisor_running(ctx) is False
    assert ctl.cmd_stop(ctx) == 0 and "not running" in capsys.readouterr().out
    assert not ctx.pid_path.exists() and not ctx.stop_path.exists()
    assert ctl.cmd_status(ctx) == 3
    for text, expected in (("123\n", 123), ("", None), ("abc", None), ("0", None), ("1", None), ("-5", None), ("12 34", None)):
        ctx.pid_path.write_text(text)
        assert ctl.read_pid(ctx.pid_path) == expected
    assert ctl.read_pid(tmp_path / "missing") is None
    # No supervisor here, yet the ports answer as Wardroom: somebody else's install, which is reported, not touched.
    monkeypatch.setattr(ctl, "port_state", lambda port: "wardroom")
    with pytest.raises(ctl.LauncherError, match="Stop it where it was started"):
        ctl.cmd_stop(ctx)


def test_posix_stop_signals_the_group_then_kills_it() -> None:
    sent: list[tuple] = []
    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    options = dict(timeout=0.05, patience=0.05, kill=lambda pid, sig: sent.append(("kill", pid, sig)),
                   killpg=lambda pid, sig: sent.append(("killpg", pid, sig)))
    ctl.stop_posix(4242, lambda: False, getpgid=lambda pid: pid, **options)     # leads its group, never stops
    assert sent[0] == ("killpg", 4242, signal.SIGTERM) and sent[-1] == ("killpg", 4242, sigkill) and len(sent) == 2
    sent.clear()
    ctl.stop_posix(4242, lambda: True, getpgid=lambda pid: pid, **options)      # stops on SIGTERM: no SIGKILL
    assert sent == [("killpg", 4242, signal.SIGTERM)]
    sent.clear()
    ctl.stop_posix(4242, lambda: True, getpgid=lambda pid: 17, **options)       # in somebody else's group: only itself
    assert sent == [("kill", 4242, signal.SIGTERM)]
    sent.clear()

    def gone(pid):
        raise ProcessLookupError(pid)

    ctl.stop_posix(4242, lambda: True, getpgid=gone, **options)
    assert sent == []


def test_windows_stop_asks_first_then_taskkill_tree_then_force(tmp_path: Path) -> None:
    ctx = context(tmp_path, "win32")
    ctx.home.mkdir(parents=True)
    commands: list[list[str]] = []
    ctl.stop_windows(ctx, 4242, lambda: False, timeout=0.05, patience=0.05, run=lambda command, **_k: commands.append(command))
    assert ctx.stop_path.exists()       # the request the supervisor watches for
    assert [command[1:] for command in commands] == [["/PID", "4242", "/T"], ["/PID", "4242", "/T", "/F"]]
    assert all(Path(command[0]).name.lower().startswith("taskkill") for command in commands)
    commands.clear()
    ctl.stop_windows(ctx, 4242, lambda: True, timeout=0.05, run=lambda command, **_k: commands.append(command))
    assert commands == []               # it stopped when asked: nothing is killed


SLEEPER = ("import subprocess, sys, time; child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)']); "
           "print(child.pid, flush=True); time.sleep(300)")


@pytest.mark.skipif(sys.platform != "win32", reason="taskkill is Windows-only")
def test_windows_force_stop_really_ends_a_process_tree(tmp_path: Path) -> None:
    ctx = context(tmp_path)
    ctx.home.mkdir(parents=True)
    parent = subprocess.Popen([sys.executable, "-c", SLEEPER], stdout=subprocess.PIPE, text=True,
                              creationflags=subprocess.CREATE_NO_WINDOW)

    def alive(pid: int) -> bool:
        listing = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True)
        return f'"{pid}"' in listing.stdout

    try:
        child = int(parent.stdout.readline())
        assert alive(child) and alive(parent.pid)
        # Nothing here listens for run.stop, so the request times out and taskkill has to do it: /T, then /T /F.
        ctl.stop_windows(ctx, parent.pid, lambda: parent.poll() is not None, timeout=0.5)
        assert parent.poll() is not None, "taskkill /T /F did not end the process"
        assert ctl.wait_until(lambda: not alive(child), 10), "the child of the killed process survived"
    finally:
        parent.stdout.close()
        if parent.poll() is None:
            parent.kill()


@pytest.mark.skipif(os.name != "posix", reason="process groups and signals are POSIX-only")
def test_posix_stop_really_ends_a_process_group_that_ignores_sigterm(tmp_path: Path) -> None:
    script = ("import signal, subprocess, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
              "subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)']); "
              "print('ready', flush=True); time.sleep(300)")
    leader = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True, start_new_session=True)
    try:
        assert leader.stdout.readline().strip() == "ready"

        def group_gone() -> bool:
            leader.poll()       # reap it, or its zombie keeps the group alive
            try:
                os.killpg(leader.pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False        # macOS, while only a zombie is left for launchd to reap: gone in a moment
            return False

        ctl.stop_posix(leader.pid, group_gone, timeout=1.0)
        assert ctl.wait_until(group_gone, 10), "SIGKILL to the group did not end it"
    finally:
        leader.stdout.close()
        if leader.poll() is None:
            leader.kill()


def test_token_is_private_created_once_and_an_empty_one_is_replaced(tmp_path: Path) -> None:
    path = tmp_path / "stoa" / "token"
    assert ctl.ensure_token(path) is True
    token = path.read_text(encoding="utf-8")
    assert len(token) >= 43 and token == token.strip()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert ctl.ensure_token(path) is False and path.read_text(encoding="utf-8") == token
    path.write_text("")
    assert ctl.ensure_token(path) is True and len(path.read_text(encoding="utf-8")) >= 43
    from stoa.config import Config, load_or_create_token
    assert load_or_create_token(Config(home=tmp_path / "stoa")) == path.read_text(encoding="utf-8")     # Stoa accepts it


def test_python_requirements_and_tail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert ctl.python_problem() is None         # the interpreter running the tests qualifies
    monkeypatch.setattr(ctl, "MIN_PYTHON", (99, 0))
    assert "too old" in ctl.python_problem()
    log = tmp_path / "x.log"
    log.write_bytes(b"".join(f"line {n}\n".encode() for n in range(100)) + b"caf\xc3\xa9 \xff\n")
    assert ctl.tail(log, 3) == ["line 98", "line 99", "café �"] and ctl.tail(log, 0) == []
    assert ctl.cmd_logs(context(tmp_path)) == 0  # no log directory yet: says so, does not fail


# ------------------------------------------------------------------ the supervisor, with real child processes

def supervised(tmp_path: Path, *programs: str, **options):
    """A supervisor in a thread over throwaway `python -c` services; returns (context, supervisor, thread)."""
    import threading

    ctx = context(tmp_path)
    ctx.home.mkdir(parents=True)
    run = [ctl.Service(f"svc{n}", tmp_path, [sys.executable, "-c", program]) for n, program in enumerate(programs)]
    supervisor = ctl.Supervisor(ctx, run=run, backoff=0.2, poll=0.05, **options)
    thread = threading.Thread(target=supervisor.run, daemon=True)
    thread.start()
    assert ctl.wait_until(ctx.pid_path.exists, 20, 0.05), "the supervisor did not write run.pid"
    return ctx, supervisor, thread


def test_supervisor_restarts_a_service_that_exits_and_stops_on_request(tmp_path: Path) -> None:
    ctx, supervisor, thread = supervised(tmp_path, "print('short-lived', flush=True)", "import time; time.sleep(300)")
    try:
        assert ctl.read_pid(ctx.pid_path) == os.getpid() and ctl.supervisor_running(ctx) is True
        log = ctx.logs_dir / "supervisor.log"

        def restarts() -> int:
            return log.read_text(encoding="utf-8").count("svc0 exited with status 0; restarting in 0.2s") if log.exists() else 0

        assert ctl.wait_until(lambda: restarts() >= 2, 30, 0.1), "the exiting service was not restarted"
        assert (ctx.logs_dir / "svc0.log").read_text().count("short-lived") >= 2     # output is appended, run after run
        assert "svc1 exited" not in log.read_text(encoding="utf-8")
        sleeper = supervisor.services[1].process
        assert sleeper is not None and sleeper.poll() is None
    finally:
        ctx.stop_path.touch()           # what `stop` does on Windows; honoured everywhere
        thread.join(timeout=60)
    assert not thread.is_alive()
    assert sleeper.poll() is not None                                   # the long-running service was ended
    assert not ctx.pid_path.exists() and not ctx.stop_path.exists()     # nothing stale is left behind
    assert ctl.supervisor_running(ctx) is False                         # and the lock is free again
    assert "supervisor stopped" in log.read_text(encoding="utf-8")


def test_supervisor_kills_a_service_that_will_not_stop(tmp_path: Path) -> None:
    stubborn = ("import signal, time\n"
                "for name in ('SIGTERM', 'SIGBREAK', 'SIGINT'):\n"
                "    if hasattr(signal, name): signal.signal(getattr(signal, name), signal.SIG_IGN)\n"
                "print('deaf', flush=True)\n"
                "time.sleep(300)\n")
    ctx, supervisor, thread = supervised(tmp_path, stubborn, grace=1.0)
    try:
        output = ctx.logs_dir / "svc0.log"
        assert ctl.wait_until(lambda: output.exists() and "deaf" in output.read_text(), 30, 0.1)
        process = supervisor.services[0].process
    finally:
        ctx.stop_path.touch()
        thread.join(timeout=60)
    assert not thread.is_alive() and process.poll() is not None
    assert "did not stop within 1s; killing it" in (ctx.logs_dir / "supervisor.log").read_text(encoding="utf-8")


def test_supervisor_keeps_trying_when_a_service_cannot_be_started(tmp_path: Path) -> None:
    import threading

    ctx = context(tmp_path)
    ctx.home.mkdir(parents=True)
    missing = ctl.Service("ghost", tmp_path, [str(tmp_path / "no-such-interpreter"), "-m", "wardroom"])
    supervisor = ctl.Supervisor(ctx, run=[missing], backoff=0.1, poll=0.05)
    thread = threading.Thread(target=supervisor.run, daemon=True)
    thread.start()
    try:
        log = ctx.logs_dir / "supervisor.log"
        assert ctl.wait_until(lambda: log.exists() and log.read_text(encoding="utf-8").count("could not start ghost") >= 2, 30, 0.1)
    finally:
        ctx.stop_path.touch()
        thread.join(timeout=60)
    assert not thread.is_alive()


# ------------------------------------------------------------------ the whole thing, for real, on throwaway ports

def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_start_status_doctor_stop_end_to_end(tmp_path: Path) -> None:
    """The launcher's real commands, as separate processes, running the real services with the scripted model.

    Uses the interpreter running the tests (WARDROOM_PYTHON) instead of building a virtualenv, a fresh data
    directory, and two free ports; nothing here can touch an installed Wardroom.
    """
    port, stoa_port = free_port(), free_port()
    env = {**os.environ, "WARDROOM_HOME": str(tmp_path / "wardroom"), "STOA_HOME": str(tmp_path / "stoa"),
           "WARDROOM_PORT": str(port), "STOA_PORT": str(stoa_port), "WARDROOM_PYTHON": sys.executable,
           "WARDROOM_CLI": "wardroom", "WARDROOM_DOCKER": "no-such-engine-for-tests", "STOA_DOCKER": "no-such-engine-for-tests",
           "WARDROOM_MOCK_DELAY": "0"}
    for inherited in ("STOA_URL", "STOA_PUBLIC_URL", "STOA_PUBLIC_PORT", "WARDROOM_LLM"):
        env.pop(inherited, None)

    def launcher(*arguments: str, timeout: float = 180) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(REPO / "ops" / "wardroomctl.py"), *arguments], env=env,
                              capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)

    ctx = ctl.make_context(env)
    assert launcher("status").returncode == 3
    installed = launcher("install")
    assert installed.returncode == 0, installed.stdout + installed.stderr
    assert "Python environment ok" in installed.stdout and "Start it with:  wardroom start" in installed.stdout
    assert ctx.token_path.is_file() and (ctx.home / "threads").is_dir() and not ctx.venv_dir.exists()
    try:
        started = launcher("start", "--mock", "--no-browser")
        assert started.returncode == 0, started.stdout + started.stderr + "\n".join(
            path.read_text(errors="replace")[-2000:] for path in ctx.logs_dir.glob("*.log"))
        assert f"Wardroom is up: http://localhost:{port}" in started.stdout
        health = ctl.http_json(f"http://127.0.0.1:{port}/api/health")
        assert health["ok"] is True and "version" in health
        assert ctl.http_json(f"http://127.0.0.1:{port}/api/settings") is None                # not without the token
        token = next(tmp_path.rglob("secrets/api_token")).read_text(encoding="utf-8")
        settings = ctl.http_json(f"http://127.0.0.1:{port}/api/settings", timeout=60, token=token)
        assert settings["llm"]["mode"] == "mock"
        assert settings["stoa"] == {"available": True, "base_url": f"http://localhost:{stoa_port}"}     # they found each other
        stoa_health = ctl.http_json(f"http://127.0.0.1:{stoa_port}/api/health")
        assert stoa_health["docker"] is False and stoa_health["runtime"] is None and "isolation" in stoa_health
        assert ctl.port_state(port) == "wardroom" and ctl.port_state(stoa_port) == "stoa"
        supervisor_pid = ctl.read_pid(ctx.pid_path)
        assert supervisor_pid and supervisor_pid != os.getpid() and ctl.supervisor_running(ctx)

        status = launcher("status")
        assert status.returncode == 0 and f"is running at http://localhost:{port}" in status.stdout
        assert "scripted model" in status.stdout and f"app hosting  : ready at http://localhost:{stoa_port}" in status.stdout
        doctor = launcher("doctor")
        assert doctor.returncode == 0, doctor.stdout + doctor.stderr
        assert "Wardroom can run on this machine." in doctor.stdout and doctor.stdout.count("in use by Wardroom") == 2
        again = launcher("start", "--mock", "--no-browser")
        assert again.returncode == 0 and "already running" in again.stdout
        assert ctl.read_pid(ctx.pid_path) == supervisor_pid                                 # no second supervisor
        direct = launcher("supervise", "--mock")
        assert direct.returncode == 0 and "already running" in direct.stdout                # refused by the lock
        logs = launcher("logs", "5")
        assert logs.returncode == 0 and "supervisor started" in logs.stdout and "core.log" in logs.stdout
    finally:
        stopped = launcher("stop")
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    assert "Wardroom stopped." in stopped.stdout
    assert not ctl.supervisor_running(ctx) and not ctx.pid_path.exists()
    assert ctl.port_state(port) == "free" and ctl.port_state(stoa_port) == "free"           # nothing is left listening
    supervisor_log = (ctx.logs_dir / "supervisor.log").read_text(encoding="utf-8")
    assert "supervisor stopped" in supervisor_log and "killing it" not in supervisor_log    # both services stopped cleanly
    assert launcher("status").returncode == 3 and launcher("stop").returncode == 0          # stopping twice is fine
