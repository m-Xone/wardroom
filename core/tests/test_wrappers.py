"""The thin wrappers around the launcher: ./wardroom (POSIX sh) and wardroom.ps1 (Windows, WSL or native mode).

wardroom.ps1 is exercised against a stand-in for wsl.exe that records what it was asked and answers from a
scenario file, so its WSL mode is tested without a WSL distro (and without ever touching a real one).

Run from the repo root:  python -m pytest core/tests -q
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from test_launcher import ctl

REPO = Path(__file__).resolve().parents[2]
PS1 = REPO / "wardroom.ps1"
DISTRO = "Ubuntu-24.04"
COMMANDS = {"install", "start", "stop", "restart", "status", "logs", "open", "demo", "login", "auth", "doctor", "recovery", "autostart", "unautostart"}

FAKE_WSL = r'''
import json, sys
from pathlib import Path

here = Path(__file__).resolve().parent
scenario = json.loads((here / "scenario.json").read_text(encoding="utf-8"))
args = sys.argv[1:]
with open(here / "record.jsonl", "a", encoding="utf-8") as record:
    record.write(json.dumps(args) + "\n")
if args == ["-l", "-q"]:
    if not scenario["distros"]:
        sys.exit(1)
    listing = "".join(name + "\r\n" for name in scenario["distros"])
    sys.stdout.buffer.write(listing.encode("utf-16-le" if scenario["utf16"] else "utf-8"))     # the real one prints UTF-16
    sys.exit(0)
assert args[:2] == ["-d", scenario["distro"]], args
rest = args[2:]
if rest[:2] == ["-u", "root"]:
    rest = rest[2:]
assert rest[0] == "--", args
rest = rest[1:]
if rest[0] == "wslpath":
    print("/mnt/x/repo")
elif rest == ["id", "-un"]:
    print("tester")
elif rest[0] == "bash" and rest[1].endswith("/ops/ctl.sh") and rest[2] == "installed":
    sys.exit(0 if scenario["installed"] else 1)
elif rest[0] == "bash":
    print("RAN " + " ".join(rest[1:]))
else:
    sys.exit(64)
'''


def powershells() -> list[str]:
    if sys.platform != "win32":
        return []
    return [path for path in (shutil.which("powershell"), shutil.which("pwsh")) if path]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Harness:
    def __init__(self, tmp_path: Path, shell: str, *, distros: list[str], installed: bool, utf16: bool = True) -> None:
        self.dir, self.shell = tmp_path / "fake-wsl", shell
        self.dir.mkdir()
        (self.dir / "fake_wsl.py").write_text(FAKE_WSL, encoding="utf-8")
        (self.dir / "scenario.json").write_text(json.dumps(
            {"distro": DISTRO, "distros": distros, "installed": installed, "utf16": utf16}), encoding="utf-8")
        python = Path(sys.base_prefix) / "python.exe"       # the real interpreter, not a virtualenv's launcher
        self.shim = self.dir / "wsl.cmd"
        self.shim.write_text(f'@echo off\r\n"{python}" "{self.dir / "fake_wsl.py"}" %*\r\nexit /b %ERRORLEVEL%\r\n', encoding="ascii")
        # Native mode must find a Python on PATH, and must never look at an installed Wardroom or its ports.
        self.env = {**os.environ, "PATH": f"{python.parent}{os.pathsep}{os.environ['PATH']}",
                    "WARDROOM_HOME": str(tmp_path / "wardroom"), "STOA_HOME": str(tmp_path / "stoa"),
                    "WARDROOM_PORT": str(free_port()), "STOA_PORT": str(free_port())}
        self.env.pop("WARDROOM_PYTHON", None)

    def run(self, *arguments: str) -> subprocess.CompletedProcess:
        command = [self.shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PS1), *arguments, "-WslExe", str(self.shim)]
        return subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)

    def calls(self) -> list[list[str]]:
        record = self.dir / "record.jsonl"
        return [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()] if record.exists() else []


WINDOWS_PATH = str(REPO).replace("\\", "/")
ASK_REPO = ["-d", DISTRO, "--", "wslpath", "-a", WINDOWS_PATH]
ASK_INSTALLED = ["-d", DISTRO, "--", "bash", "/mnt/x/repo/ops/ctl.sh", "installed"]


@pytest.mark.parametrize("shell", powershells())
@pytest.mark.parametrize("utf16", [True, False])
def test_auto_mode_uses_wsl_when_the_distro_has_wardroom(tmp_path: Path, shell: str, utf16: bool) -> None:
    harness = Harness(tmp_path, shell, distros=["docker-desktop", DISTRO], installed=True, utf16=utf16)
    result = harness.run("logs")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Mode: wsl (Wardroom inside the WSL distro {DISTRO})" in result.stdout
    assert "RAN /mnt/x/repo/ops/ctl.sh logs 60" in result.stdout
    assert harness.calls() == [["-l", "-q"], ASK_REPO, ASK_INSTALLED, ASK_REPO,
                               ["-d", DISTRO, "--", "bash", "/mnt/x/repo/ops/ctl.sh", "logs", "60"]]


@pytest.mark.parametrize("shell", powershells())
@pytest.mark.parametrize("distros,installed", [([], False), (["Debian"], True), ([DISTRO], False)])
def test_auto_mode_goes_native_without_a_wardroom_in_wsl(tmp_path: Path, shell: str, distros: list[str], installed: bool) -> None:
    harness = Harness(tmp_path, shell, distros=distros, installed=installed)
    result = harness.run("status")
    assert f"Mode: native (Wardroom on Windows itself; no Wardroom install found in the WSL distro {DISTRO})" in result.stdout
    assert "Wardroom is not running. Start it with:  .\\wardroom.ps1 start" in result.stdout      # the Python launcher answered
    assert result.returncode == 3, result.stdout + result.stderr                                  # and its exit code came through
    expected = [["-l", "-q"]] + ([ASK_REPO, ASK_INSTALLED] if DISTRO in distros else [])
    assert harness.calls() == expected      # nothing else was run in WSL


@pytest.mark.parametrize("shell", powershells())
def test_explicit_wsl_mode_behaves_as_before_and_explicit_native_never_touches_wsl(tmp_path: Path, shell: str) -> None:
    harness = Harness(tmp_path, shell, distros=[DISTRO], installed=False)
    stop = harness.run("stop", "-Mode", "wsl")
    assert stop.returncode == 0, stop.stdout + stop.stderr
    assert "Mode: wsl" in stop.stdout and "Wardroom stopped. Sandboxes and hosted app containers keep their state." in stop.stdout
    install = harness.run("install", "-Mode", "wsl")
    assert install.returncode == 0, install.stdout + install.stderr
    assert "RAN /mnt/x/repo/ops/provision.sh tester" in install.stdout and "Start it with:  .\\wardroom.ps1 start" in install.stdout
    doctor = harness.run("doctor", "-Mode", "wsl")
    assert doctor.returncode == 0 and "RAN /mnt/x/repo/ops/doctor.sh" in doctor.stdout
    assert harness.calls() == [                 # no detection in an explicit mode: exactly the calls the old script made
        ASK_REPO, ["-d", DISTRO, "--", "bash", "/mnt/x/repo/ops/ctl.sh", "stop"],
        ASK_REPO, ["-d", DISTRO, "--", "id", "-un"],
        ["-d", DISTRO, "-u", "root", "--", "bash", "/mnt/x/repo/ops/provision.sh", "tester"],
        ASK_REPO, ["-d", DISTRO, "--", "bash", "/mnt/x/repo/ops/doctor.sh"],
    ]
    (harness.dir / "record.jsonl").unlink()
    native = harness.run("doctor", "-Mode", "native")
    assert "Mode: native (Wardroom on Windows itself)" in native.stdout and "Wardroom doctor" in native.stdout
    assert ".\\wardroom.ps1 install" in native.stdout and native.returncode == 1       # not installed in the temp folder
    logs = harness.run("logs", "-Mode", "native")
    assert logs.returncode == 0 and "no logs yet" in logs.stdout
    assert harness.calls() == []


@pytest.mark.parametrize("shell", powershells())
def test_powershell_script_parses_and_keeps_every_command(shell: str) -> None:
    check = ("$errors = $null; $tokens = $null; "
             f"[void][System.Management.Automation.Language.Parser]::ParseFile('{PS1}', [ref]$tokens, [ref]$errors); "
             "if ($errors.Count) { $errors | ForEach-Object { $_.ToString() }; exit 1 }; "
             f"(Get-Command '{PS1}').Parameters['Command'].Attributes.ValidValues -join ','; "
             f"(Get-Command '{PS1}').Parameters['Mode'].Attributes.ValidValues -join ','")
    result = subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", check], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    commands, modes = result.stdout.split()[-2:]
    assert set(commands.split(",")) == COMMANDS
    assert modes == "auto,wsl,native"
    assert PS1.read_bytes().isascii()        # Windows PowerShell 5.1 reads a file without a BOM as ANSI


def test_the_windows_script_knows_the_commands_of_the_launcher() -> None:
    """Read as text, so that a command added to one of them is missed on every system and not only on Windows."""
    known = re.search(r"\[ValidateSet\(([^)]*)\)\]\s*\[string\]\$Command", PS1.read_text(encoding="ascii"))
    of_script = set(re.findall(r"'([a-z]+)'", known[1]))
    assert of_script == COMMANDS             # what PowerShell itself is asked for above, where there is one
    of_launcher = set(next(a for a in ctl.build_parser()._actions if a.dest == "command").choices)
    assert "recovery" in of_launcher and of_launcher - of_script <= {"supervise", "restore"}         # started by the launcher itself; named only by a message
    assert of_script - of_launcher == {"autostart", "unautostart"}


# ------------------------------------------------------------------ ./wardroom and the shell scripts

def posix_sh() -> str | None:
    if os.name == "posix":
        return "/bin/sh"
    git = shutil.which("git")       # Git for Windows ships one; `bash` on PATH may be WSL's and is never used here
    if git:
        for candidate in (Path(git).parents[1] / "usr" / "bin" / "sh.exe", Path(git).parents[1] / "bin" / "sh.exe"):
            if candidate.is_file():
                return str(candidate)
    return None


@pytest.mark.skipif(posix_sh() is None, reason="no POSIX shell available")
def test_posix_wrapper_finds_python_and_hands_over(tmp_path: Path) -> None:
    env = {**os.environ, "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
           "WARDROOM_HOME": str(tmp_path / "wardroom"), "STOA_HOME": str(tmp_path / "stoa"),
           "WARDROOM_PORT": str(free_port()), "STOA_PORT": str(free_port())}
    env.pop("WARDROOM_CLI", None)
    wrapper = (REPO / "wardroom").as_posix()        # as a POSIX shell is given it: with forward slashes
    assert subprocess.run([posix_sh(), "-n", wrapper], capture_output=True).returncode == 0
    result = subprocess.run([posix_sh(), wrapper, "status"], env=env, cwd=tmp_path, capture_output=True,
                            text=True, timeout=120, stdin=subprocess.DEVNULL)
    assert "Wardroom is not running. Start it with:  ./wardroom start" in result.stdout, result.stdout + result.stderr
    assert result.returncode == 3


def fake_python(path: Path, *, code: int) -> Path:
    """A stand-in that answers the finder's question with an exit status: 0 complete, 10 partial, 1 too old."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\nexit {code}\n", encoding="ascii")
    path.chmod(0o755)
    return path


@pytest.mark.skipif(os.name != "posix", reason="the finder's fixed locations are POSIX ones")
@pytest.mark.parametrize("place", [".pyenv/versions/3.12.1/bin/python3", ".asdf/installs/python/3.12.1/bin/python3",
                                   ".local/share/mise/installs/python/3.12/bin/python3", "miniconda3/bin/python3",
                                   ".local/share/uv/python/cpython-3.12-x/bin/python3", ".local/bin/python3.12"])
def test_finder_looks_beyond_path(tmp_path: Path, place: str) -> None:
    home = tmp_path / "a home"                  # spaces must survive
    expected = fake_python(home / place, code=0)
    for old in ("python3", "python", "python3.11", "python3.12", "python3.13", "python3.14", "python3.15", "python3.16", "uv"):
        fake_python(tmp_path / "bin" / old, code=1)
    # Fixed system directories are pointed at nothing, so that this machine's own Pythons do not answer first.
    script = (REPO / "ops" / "find-python.sh").read_text(encoding="utf-8")
    for real in ("/opt/", "/usr/local/", "/home/linuxbrew/", "/usr/bin;", "/Library/", "/run/current-system/"):
        script = script.replace(f" {real}", f" /nonexistent{real}")
    (tmp_path / "find.sh").write_text(script, encoding="utf-8")
    result = subprocess.run(["/bin/sh", "-euc", '. "$1"; find_python || PY=none; echo "$PY"', "sh", str(tmp_path / "find.sh")],
                            env={"HOME": str(home), "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"},
                            capture_output=True, text=True, timeout=60)
    assert result.stdout.strip() == str(expected), result.stderr


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell scripts as stand-ins")
def test_finder_prefers_a_complete_python_over_a_partial_one(tmp_path: Path) -> None:
    fake_python(tmp_path / "python3", code=10)
    fake_python(tmp_path / "python", code=1)
    fake_python(tmp_path / "python3.13", code=0)
    result = subprocess.run(["/bin/sh", "-euc", '. "$1"; find_python; echo "$PY $PY_PARTIAL"', "sh", str(REPO / "ops" / "find-python.sh")],
                            env={"HOME": str(tmp_path), "PATH": f"{tmp_path}:/usr/bin:/bin"},
                            capture_output=True, text=True, timeout=60)
    assert result.stdout.strip() == "python3.13 python3", result.stderr


def test_shell_files_have_unix_line_endings_and_the_wrapper_is_executable() -> None:
    for path in [REPO / "wardroom", *sorted((REPO / "ops").glob("*.sh"))]:
        data = path.read_bytes()
        assert b"\r" not in data, f"{path.name} has CR line endings"
        assert data.startswith(b"#!/"), f"{path.name} has no interpreter line"
    assert "/wardroom text eol=lf" in (REPO / ".gitattributes").read_text(encoding="utf-8").splitlines()
    git = shutil.which("git")
    if git and (REPO / ".git").exists():
        listed = subprocess.run([git, "ls-files", "-s", "wardroom"], cwd=REPO, capture_output=True, text=True).stdout
        if listed.strip():                      # in the index: its mode must carry the executable bit
            assert listed.startswith("100755 "), listed
