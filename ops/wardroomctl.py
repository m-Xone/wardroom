#!/usr/bin/env python3
"""Wardroom launcher: one implementation for Windows, macOS and Linux. Standard library only, Python 3.11+.

    python ops/wardroomctl.py install [--for me|others]
    python ops/wardroomctl.py start [--mock] [--foreground] [--no-browser]
    python ops/wardroomctl.py stop | restart | status | logs [n] | open | doctor | login | auth
    python ops/wardroomctl.py recovery create | practise | restore         (an install that others use)

Normally reached through the wrappers in the repository root: ./wardroom (macOS, Linux) and .\\wardroom.ps1
(Windows). `start` launches a supervisor (the `supervise` subcommand of this file) detached from the terminal;
the supervisor runs wardroom-core and Stoa as children and restarts either one if it exits.

Environment: WARDROOM_HOME, STOA_HOME (data directories), WARDROOM_PORT, STOA_PORT, WARDROOM_PYTHON (use this
interpreter, which must already have ops/requirements.txt installed, instead of a virtualenv in the data directory).
"""
from __future__ import annotations

import argparse
import json
import os
import platform as platform_module
import secrets
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

REPO = Path(__file__).resolve().parents[1]
MIN_PYTHON = (3, 11)
REQUIRED_MODULES = ("anthropic", "fastapi", "uvicorn", "aiohttp")
DEFAULT_IMAGE = "wardroom-sandbox:latest"
# Anthropic's `ant` CLI (not Apache Ant, which shares the name); the page ops/ctl.sh cites.
ANT_DOCS = "https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart"

POLL = 0.5              # seconds between supervisor passes
BACKOFF = 2.0           # seconds before a service that exited is started again
CHILD_GRACE = 10.0      # seconds a service gets to stop before it is killed
START_TIMEOUT = 60.0    # seconds `start` waits for the web app to answer
STOP_TIMEOUT = 25.0     # seconds `stop` waits for a clean shutdown before forcing one


def say(message: str = "") -> None:
    print(message, flush=True)


# ---------------------------------------------------------------- where things live

def default_home(name: str, *, platform: str | None = None, env: Mapping[str, str] | None = None,
                 home: Path | None = None) -> Path:
    """Where durable state lives when WARDROOM_HOME / STOA_HOME are not set. `name` is "wardroom" or "stoa".

    Linux: ~/.local/share/<name>. macOS: ~/Library/Application Support/<Name>. Windows: %LOCALAPPDATA%\\<Name>.
    core/wardroom/config.py and stoa/stoa/config.py compute the same paths (a test holds the three together).
    """
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    if platform == "win32":
        return Path(env.get("LOCALAPPDATA") or home / "AppData" / "Local") / name.capitalize()
    if platform == "darwin":
        return home / "Library" / "Application Support" / name.capitalize()
    return home / ".local" / "share" / name


class LauncherError(Exception):
    """Something the user has to fix; the message says what and how."""


@dataclass(frozen=True)
class Context:
    platform: str               # sys.platform: "win32", "darwin", "linux", ...
    env: Mapping[str, str]
    home: Path                  # WARDROOM_HOME
    stoa_home: Path             # STOA_HOME
    port: int
    stoa_port: int
    cli: str                    # how the user runs this launcher, for messages
    outside: Mapping[str, str] = field(default_factory=dict)       # what the environment itself sets; it comes before what is saved

    @property
    def windows(self) -> bool:
        return self.platform == "win32"

    @property
    def venv_dir(self) -> Path:
        return self.home / "venv"

    @property
    def python(self) -> Path:
        """The interpreter the services run under."""
        override = self.env.get("WARDROOM_PYTHON")
        if override:
            return Path(override)
        return self.venv_dir / ("Scripts/python.exe" if self.windows else "bin/python")

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def pid_path(self) -> Path:
        return self.home / "run.pid"

    @property
    def lock_path(self) -> Path:
        return self.home / "run.lock"       # the same file ops/run.sh locks, so the two never run together

    @property
    def shared_path(self) -> Path:          # what `install --for others` was told; the environment comes before it
        return self.home / "shared.json"

    @property
    def wishes_path(self) -> Path:          # what was chosen while installing and only a running Wardroom can do
        return self.home / "first-start.json"

    @property
    def stop_path(self) -> Path:
        return self.home / "run.stop"

    @property
    def token_path(self) -> Path:
        return self.stoa_home / "token"

    @property
    def url(self) -> str:
        return f"http://localhost:{self.port}"

    @property
    def probe_url(self) -> str:             # straight to IPv4: 'localhost' may try ::1 first and eat the timeout
        return f"http://127.0.0.1:{self.port}"


class DamagedSettings(LauncherError):
    pass


def read_settings(path: Path) -> dict[str, str]:
    """The variables of a shared install. A file that is there and cannot be read must not turn it into a local one."""
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise DamagedSettings(f"{path} cannot be read ({exc}). It has the settings of this shared install. Put it right, or run install again.") from exc
    if not isinstance(found, dict) or not all(isinstance(v, str) and k.startswith("WARDROOM_") for k, v in found.items()):
        raise DamagedSettings(f"{path} is not what 'install --for others' writes. Put it right, or run install again.")
    return found


def make_context(env: Mapping[str, str] | None = None, platform: str | None = None,
                 user_home: Path | None = None, fresh: bool = False) -> Context:
    """`fresh`: without the settings of a shared install, whose file is damaged and about to be written again."""
    env = dict(os.environ if env is None else env)
    platform = sys.platform if platform is None else platform

    def directory(variable: str, name: str) -> Path:
        chosen = env.get(variable) or default_home(name, platform=platform, env=env, home=user_home)
        return Path(os.path.abspath(Path(chosen).expanduser()))

    def port(variable: str, default: int) -> int:
        raw = env.get(variable) or str(default)
        if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= 65535:
            raise LauncherError(f"{variable} must be a port number between 1 and 65535, got {raw!r}")
        return int(raw)

    home = directory("WARDROOM_HOME", "wardroom")
    outside = {k: v for k, v in env.items() if v}      # set to nothing counts as not set: it must not undo a shared install
    saved = {} if fresh else read_settings(home / "shared.json")
    env = {**env, **saved, **outside}
    cli = env.get("WARDROOM_CLI") or ("python ops\\wardroomctl.py" if platform == "win32" else "python3 ops/wardroomctl.py")
    return Context(platform=platform, env=env, home=home,
                   stoa_home=directory("STOA_HOME", "stoa"), port=port("WARDROOM_PORT", 7700),
                   stoa_port=port("STOA_PORT", 7800), cli=cli, outside=outside)


def service_env(ctx: Context, mock: bool = False) -> dict[str, str]:
    """The environment of the supervisor and the services: the launcher's own, with every path and port explicit."""
    env = dict(ctx.env)
    env["WARDROOM_HOME"], env["STOA_HOME"] = str(ctx.home), str(ctx.stoa_home)
    env["WARDROOM_PORT"], env["STOA_PORT"] = str(ctx.port), str(ctx.stoa_port)
    env.setdefault("STOA_URL", f"http://127.0.0.1:{ctx.stoa_port}")
    env.setdefault("STOA_PUBLIC_URL", f"http://localhost:{env.get('STOA_PUBLIC_PORT') or ctx.stoa_port}")
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")     # log files are UTF-8 on every OS
    if mock:
        env["WARDROOM_LLM"] = "mock"
    return env


# ---------------------------------------------------------------- talking to what is running

def core_json(ctx: Context, path: str, *, method: str = "GET", timeout: float = 3.0, body: Any = None) -> Any:
    """`http_json` to the core's API, with this install's token (core/wardroom/access.py)."""
    try:
        token = (ctx.home / "secrets" / "api_token").read_text(encoding="utf-8").strip()
    except OSError:
        token = ""
    return http_json(f"{ctx.probe_url}{path}", method=method, timeout=timeout, token=token, body=body)


def http_json(url: str, *, method: str = "GET", timeout: float = 3.0, token: str = "", body: Any = None) -> Any:
    """The JSON body of a 2xx answer from a local service, or None for anything else. Never through a proxy."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else b"" if method == "POST" else None)
    if body is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with opener.open(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except (OSError, ValueError, urllib.error.URLError):
        return None


def tcp_connects(port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def can_bind(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if os.name != "nt":     # as the services do; on Windows this option would let the bind steal a live port
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def port_state(port: int, *, fetch: Callable[..., Any] = http_json, connects: Callable[[int], bool] = tcp_connects,
               bindable: Callable[[int], bool] = can_bind) -> str:
    """What holds a loopback port: "free", "wardroom" (the core), "stoa", "other" (some other program answers),
    or "blocked" (nothing answers, yet it cannot be bound: reserved by the OS or held by another program)."""
    if not connects(port):
        return "free" if bindable(port) else "blocked"
    health = fetch(f"http://127.0.0.1:{port}/api/health")
    if isinstance(health, dict) and health.get("ok") is True:
        if "docker" in health:
            return "stoa"
        if "version" in health:
            return "wardroom"
    return "other"


def core_is_up(ctx: Context) -> bool:
    health = http_json(f"{ctx.probe_url}/api/health")
    return isinstance(health, dict) and health.get("ok") is True and "version" in health


# ---------------------------------------------------------------- the run lock and the pid file

def acquire_lock(path: Path, attempts: int = 1):
    """Take the exclusive run lock without waiting; returns the open file to keep, or None if another process has it.

    The operating system drops the lock when its holder dies, however it dies, so a stale pid file can never make
    Wardroom look as if it were running.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(attempts):
        handle = open(path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except OSError:
            handle.close()
            if attempt + 1 < attempts:
                time.sleep(0.2)     # a `status` or `stop` looking at the lock holds it for an instant
    return None


def supervisor_running(ctx: Context) -> bool:
    """Whether a supervisor holds the run lock of this data directory. Looking never creates the directory."""
    if not ctx.home.is_dir():
        return False
    try:
        handle = acquire_lock(ctx.lock_path)
    except OSError:         # the lock file cannot even be opened (permissions): nothing of ours is running from here
        return False
    if handle is None:
        return True
    handle.close()
    return False


def read_pid(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() and int(text) > 1 else None


def write_atomic(path: Path, text: str) -> None:
    scratch = path.with_name(path.name + ".tmp")
    scratch.write_text(text, encoding="utf-8")
    os.replace(scratch, path)


def wait_until(condition: Callable[[], bool], timeout: float, interval: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if condition():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def tail(path: Path, lines: int) -> list[str]:
    """The last `lines` lines of a text file, reading at most the final megabyte."""
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - 1024 * 1024))
        text = handle.read().decode("utf-8", "replace")
    return text.splitlines()[-lines:] if lines > 0 else []


# ---------------------------------------------------------------- the supervisor

@dataclass
class Service:
    name: str
    cwd: Path
    argv: list[str]
    process: subprocess.Popen | None = None
    not_before: float = 0.0             # monotonic time before which it is not (re)started


def services(ctx: Context) -> list[Service]:
    python = str(ctx.python)
    return [Service("stoa", REPO / "stoa", [python, "-m", "stoa"]),
            Service("core", REPO / "core", [python, "-m", "wardroom"])]


def child_options(platform: str) -> dict[str, Any]:
    """How the supervisor starts a service. On Windows each gets its own process group, which is what lets the
    supervisor ask it to stop with Ctrl+Break and keeps a Ctrl+C typed at the supervisor from hitting it twice.
    On POSIX services stay in the supervisor's process group, so one signal to the group reaches everything."""
    if platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}
    return {}


class Supervisor:
    """Runs the services in the foreground of this process until asked to stop."""

    def __init__(self, ctx: Context, mock: bool = False, *, echo: bool = False, run: list[Service] | None = None,
                 backoff: float = BACKOFF, poll: float = POLL, grace: float = CHILD_GRACE) -> None:
        self.ctx, self.mock, self.echo = ctx, mock, echo
        self.services = services(ctx) if run is None else run
        self.backoff, self.poll, self.grace = backoff, poll, grace
        self.stop_requested = False
        self.stop_signal: int | None = None

    def log(self, message: str) -> None:
        line = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}"
        try:
            self.ctx.logs_dir.mkdir(parents=True, exist_ok=True)
            with open(self.ctx.logs_dir / "supervisor.log", "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:         # a full disk must not stop the supervisor from supervising, or from stopping
            pass
        if self.echo:
            say(line)

    def run(self) -> int:
        ctx = self.ctx
        lock = acquire_lock(ctx.lock_path, attempts=5)
        if lock is None:
            say(f"Wardroom is already running (see {ctx.pid_path}).")
            return 0
        try:
            ctx.stop_path.unlink(missing_ok=True)       # a request left over from an earlier run
            ctx.pid_path.unlink(missing_ok=True)
            write_atomic(ctx.pid_path, f"{os.getpid()}\n")
            self._handle_signals()
            self.log(f"supervisor started (pid {os.getpid()}{', scripted model' if self.mock else ''})")
            try:
                while not (self.stop_requested or ctx.stop_path.exists()):
                    for service in self.services:
                        self._tend(service)
                    time.sleep(self.poll)
            finally:
                self._shutdown()        # whatever ended the loop, services are never left running unsupervised
        finally:
            ctx.pid_path.unlink(missing_ok=True)
            ctx.stop_path.unlink(missing_ok=True)
            lock.close()
        return 0

    def _handle_signals(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return

        def request_stop(signum: int, _frame: Any) -> None:
            self.stop_requested, self.stop_signal = True, signum

        for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), request_stop)

    def _tend(self, service: Service) -> None:
        process = service.process
        if process is not None:
            status = process.poll()
            if status is None:
                return
            self.log(f"{service.name} exited with status {status}; restarting in {self.backoff:g}s")
            service.process, service.not_before = None, time.monotonic() + self.backoff
        if time.monotonic() < service.not_before:
            return
        try:
            service.process = self._spawn(service)
        except OSError as exc:
            self.log(f"could not start {service.name}: {exc}; trying again in {self.backoff:g}s")
            service.not_before = time.monotonic() + self.backoff

    def _spawn(self, service: Service) -> subprocess.Popen:
        self.ctx.logs_dir.mkdir(parents=True, exist_ok=True)
        with open(self.ctx.logs_dir / f"{service.name}.log", "ab") as output:
            return subprocess.Popen(service.argv, cwd=service.cwd, env=service_env(self.ctx, self.mock),
                                    stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                    **child_options(self.ctx.platform))

    def _shutdown(self) -> None:
        running = [s.process for s in self.services if s.process is not None and s.process.poll() is None]

        def alive() -> list[subprocess.Popen]:
            return [process for process in running if process.poll() is None]

        if os.name != "nt" and self.stop_signal is not None:
            # A signal for the whole process group (the launcher's `stop`, Ctrl+C in a terminal) has reached the
            # services too: let them act on it before asking a second time.
            wait_until(lambda: not alive(), 3.0, 0.1)
        for process in alive():
            self._ask_to_stop(process)
        if not wait_until(lambda: not alive(), self.grace, 0.1):
            for process in alive():
                self.log(f"pid {process.pid} did not stop within {self.grace:g}s; killing it")
                process.kill()
        for process in running:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.log(f"pid {process.pid} could not be killed")
        self.log("supervisor stopped")

    @staticmethod
    def _ask_to_stop(process: subprocess.Popen) -> None:
        try:
            if os.name == "nt":
                process.send_signal(signal.CTRL_BREAK_EVENT)    # uvicorn and Stoa both shut down cleanly on it
            else:
                process.terminate()
        except OSError:                                         # no console to send through, or it just exited
            try:
                process.terminate()
            except OSError:
                pass


# ---------------------------------------------------------------- start

def supervise_command(mock: bool) -> list[str]:
    return [sys.executable, str(Path(__file__).resolve()), "supervise", *(["--mock"] if mock else [])]


def detach_options(platform: str) -> list[dict[str, Any]]:
    """Popen options that cut the supervisor loose from this terminal, most preferred first."""
    if platform != "win32":
        return [{"start_new_session": True}]        # its own session and process group: no terminal, no SIGHUP
    hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    # Some terminals run their children in a job that is killed when the window closes; leave it when allowed.
    return [{"creationflags": hidden | breakaway}, {"creationflags": hidden}]


def launch_supervisor(ctx: Context, mock: bool) -> None:
    ctx.logs_dir.mkdir(parents=True, exist_ok=True)
    failure: OSError | None = None
    with open(ctx.logs_dir / "supervisor.log", "ab") as output:
        for options in detach_options(ctx.platform):
            try:
                subprocess.Popen(supervise_command(mock), cwd=REPO, env=service_env(ctx, mock), stdin=subprocess.DEVNULL,
                                 stdout=output, stderr=subprocess.STDOUT, close_fds=True, **options)
                return
            except OSError as exc:
                failure = exc
    raise LauncherError(f"could not start the supervisor: {failure}")


def not_installed(ctx: Context) -> str | None:
    if ctx.python.is_file():
        return None
    return f"Wardroom is not installed yet (no Python environment at {ctx.python}). Run:  {ctx.cli} install"


def another_install(platform: str | None = None) -> str:
    """Words for a Wardroom this launcher does not own. Only on Windows can that be an install inside WSL."""
    platform = sys.platform if platform is None else platform
    return "another install, for example one inside WSL" if platform == "win32" else "another copy of Wardroom on this computer"


def port_problem(port: int, variable: str, state: str) -> str | None:
    if state == "free":
        return None
    if state in ("wardroom", "stoa"):
        return (f"Port {port} is already serving a Wardroom {'core' if state == 'wardroom' else 'app host (Stoa)'} that this "
                f"launcher did not start with this data directory ({another_install()}). "
                f"Stop that one first, or set {variable} to another port.")
    if state == "other":
        return f"Port {port} is in use by another program. Stop it, or set {variable} to another port."
    return f"Port {port} cannot be used (the operating system reserves it or another program holds it). Set {variable} to another port."


def signed_in_url(ctx: Context) -> str:
    """The app's address with a single-use sign-in code, good for two minutes."""
    made = core_json(ctx, "/api/login-code", method="POST")
    return f"{ctx.url}/#login={made['code']}" if isinstance(made, dict) and made.get("code") else ctx.url


def open_browser(ctx: Context) -> None:
    url = signed_in_url(ctx)
    graphical = ctx.platform in ("win32", "darwin") or bool(ctx.env.get("DISPLAY") or ctx.env.get("WAYLAND_DISPLAY"))
    if not graphical:       # a server or an SSH session: do not start a text browser in the terminal
        say(f"Open {url} in a browser (within two minutes; '{ctx.cli} open' makes a new link).")
        return
    try:
        webbrowser.open(url)
    except Exception:       # no usable browser is not a reason to fail a start
        say(f"Open {url} in a browser (within two minutes; '{ctx.cli} open' makes a new link).")


def cmd_start(ctx: Context, mock: bool = False, foreground: bool = False, browser: bool = True) -> int:
    if core_is_up(ctx) and supervisor_running(ctx):
        say(f"Wardroom is already running at {ctx.url}")
        if browser:
            open_browser(ctx)
        return 0
    missing = not_installed(ctx)
    if missing:
        raise LauncherError(missing)
    if supervisor_running(ctx):
        raise LauncherError(f"Wardroom's supervisor is running but the web app is not answering on port {ctx.port}. "
                            f"Look at '{ctx.cli} logs', or run '{ctx.cli} restart'.")
    for port, variable in ((ctx.port, "WARDROOM_PORT"), (ctx.stoa_port, "STOA_PORT")):
        problem = port_problem(port, variable, port_state(port))
        if problem:
            raise LauncherError(problem)
    if foreground:
        say(f"Wardroom is starting in the foreground:  {ctx.url}   (apps: http://localhost:{ctx.stoa_port})")
        say(f"Logs: {ctx.logs_dir}   Stop with Ctrl+C, or '{ctx.cli} stop' from another terminal.")
        return Supervisor(ctx, mock, echo=True).run()
    launch_supervisor(ctx, mock)
    started = time.monotonic()

    def settled() -> bool:      # up, or the supervisor is gone (given long enough to have taken its lock first)
        return core_is_up(ctx) or (time.monotonic() - started > 15 and not supervisor_running(ctx))

    wait_until(settled, START_TIMEOUT, 0.5)
    if not core_is_up(ctx):
        if supervisor_running(ctx):
            raise LauncherError(f"Wardroom has not answered on port {ctx.port} after {START_TIMEOUT:g} seconds; its supervisor "
                                f"is still trying. See why with:  {ctx.cli} logs   (and stop it with:  {ctx.cli} stop)")
        raise LauncherError(f"Wardroom's supervisor stopped before the web app came up. See why with:  {ctx.cli} logs")
    fulfil_wishes(ctx)
    say(f"Wardroom is up: {ctx.url}{'   (scripted model: nothing is sent to the API)' if mock else ''}")
    if browser:
        open_browser(ctx)
    return 0


# ---------------------------------------------------------------- stop

def stop_posix(pid: int, stopped: Callable[[], bool], *, timeout: float = STOP_TIMEOUT, patience: float = 5.0,
               kill=None, killpg=None, getpgid=None) -> None:
    """SIGTERM, then SIGKILL, to the supervisor's process group (to the supervisor alone if it does not lead one)."""
    kill, killpg, getpgid = kill or os.kill, killpg or os.killpg, getpgid or os.getpgid
    try:
        leads_group = getpgid(pid) == pid
    except OSError:
        return                  # already gone

    def send(signum: int) -> None:
        try:
            killpg(pid, signum) if leads_group else kill(pid, signum)
        except ProcessLookupError:
            pass

    send(signal.SIGTERM)
    if not wait_until(stopped, timeout):
        send(getattr(signal, "SIGKILL", signal.SIGTERM))
        wait_until(stopped, patience)


def stop_windows(ctx: Context, pid: int, stopped: Callable[[], bool], *, timeout: float = STOP_TIMEOUT,
                 patience: float = 5.0, run: Callable[..., Any] = subprocess.run) -> None:
    """Ask the supervisor to stop (it watches for run.stop), then `taskkill /T`, then `taskkill /T /F`."""
    ctx.stop_path.touch()
    if wait_until(stopped, timeout):
        return
    taskkill = shutil.which("taskkill") or str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe")
    for extra in ((), ("/F",)):
        run([taskkill, "/PID", str(pid), "/T", *extra], capture_output=True)
        if wait_until(stopped, patience):
            return


def cmd_stop(ctx: Context) -> int:
    def serving() -> list[int]:
        return [port for port in (ctx.port, ctx.stoa_port) if port_state(port) in ("wardroom", "stoa")]

    if not supervisor_running(ctx):
        ctx.pid_path.unlink(missing_ok=True)        # whatever it says, it is stale: nothing holds the lock
        ctx.stop_path.unlink(missing_ok=True)
        ports = serving()
        if ports:
            raise LauncherError(f"No Wardroom started by this launcher is running here, but port {ports[0]} is serving one "
                                f"({another_install(ctx.platform)}). Stop it where it was started.")
        say("Wardroom is not running.")
        return 0
    wait_until(lambda: read_pid(ctx.pid_path) is not None, 3.0, 0.1)
    pid = read_pid(ctx.pid_path)
    if pid is None:
        raise LauncherError(f"Wardroom is running but {ctx.pid_path} does not say which process it is; "
                            f"stop the 'wardroomctl.py supervise' process by hand.")
    stopped = lambda: not supervisor_running(ctx)  # noqa: E731
    if ctx.windows:
        stop_windows(ctx, pid, stopped)
    else:
        stop_posix(pid, stopped)
    ctx.stop_path.unlink(missing_ok=True)
    if not stopped():
        raise LauncherError(f"Could not stop Wardroom: the supervisor (pid {pid}) is still running.")
    ctx.pid_path.unlink(missing_ok=True)
    if not wait_until(lambda: not serving(), 10.0, 0.5):
        raise LauncherError(f"The supervisor stopped, but port {serving()[0]} is still being served: a service outlived it. "
                            f"Find it with your system's process list (a 'python -m wardroom' or 'python -m stoa' process).")
    say("Wardroom stopped. Sandboxes and hosted app containers keep their state.")
    return 0


# ---------------------------------------------------------------- isolation: the sandbox probe and the engine

def run_probe(ctx: Context, run: Callable[..., Any] = subprocess.run) -> tuple[dict | None, str]:
    """Ask the core which sandbox tier this machine gets: (`python -m wardroom.sandbox_probe` output, "") or
    (None, why not). Nothing here may fail the caller: an unknown tier is reported as unknown."""
    try:
        done = run([str(ctx.python), "-m", "wardroom.sandbox_probe"], cwd=REPO / "core", env=service_env(ctx),
                   capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, "the sandbox probe did not finish in time"
    except OSError as exc:
        return None, f"the sandbox probe could not be run ({exc})"
    if done.returncode != 0:
        stderr = (done.stderr or "").strip()
        if "No module named" in stderr and "sandbox_probe" in stderr:
            return None, "this version of the core has no sandbox probe"
        return None, f"the sandbox probe failed ({stderr.splitlines()[-1] if stderr else f'exit {done.returncode}'})"
    try:
        result = json.loads(done.stdout)
    except (TypeError, ValueError):
        return None, "the sandbox probe did not print JSON"
    if not isinstance(result, dict):
        return None, "the sandbox probe did not print a JSON object"
    return result, ""


def as_text(value: Any) -> str:
    """A probe field as one line of text; the fields may be strings, lists of strings, or missing."""
    if isinstance(value, (list, tuple)):
        return "; ".join(str(item) for item in value if item)
    return "" if value is None or isinstance(value, bool) else str(value)


def isolation_lines(sandbox: dict | None, why_not: str = "") -> list[str]:
    """What to tell the user about the sandbox tier, from a probe result or the `sandbox` object of /api/settings."""
    if not isinstance(sandbox, dict):
        return [f"The isolation tier could not be determined ({why_not or 'no answer'})."]
    mode = as_text(sandbox.get("mode"))
    if not mode:        # a core from before the tiers: only availability and a detail line
        state = "ready" if sandbox.get("available") else "not ready"
        return [f"The isolation tier could not be determined; sandboxes are {state}" + (f": {as_text(sandbox.get('detail'))}" if sandbox.get("detail") else ".")]
    lines = [f"tier {mode}{' (reduced isolation)' if sandbox.get('reduced') else ''}: {as_text(sandbox.get('isolation')) or as_text(sandbox.get('detail')) or 'no description given'}"]
    if as_text(sandbox.get("engine")) or as_text(sandbox.get("runtime")):
        lines.append(f"engine: {as_text(sandbox.get('engine')) or 'none'}, runtime: {as_text(sandbox.get('runtime')) or 'none'}")
    if not sandbox.get("available", True) and sandbox.get("detail"):
        lines.append(f"not ready: {as_text(sandbox.get('detail'))}")
    egress = sandbox.get("egress")
    if isinstance(egress, dict) and as_text(egress.get("mode")):
        # The network policy for sandboxes: which mode, how it is enforced, and the core's own sentence about it.
        named = {"allowlist": "allowlist (only listed sites)", "public": "public internet (not this computer or your network)"}
        how = as_text(egress.get("enforced_by"))
        line = f"network: {named.get(as_text(egress['mode']), as_text(egress['mode']))}"
        if how and how != "none":
            line += f", enforced by the {how}"
        if as_text(egress.get("detail")):
            line += f". {as_text(egress['detail'])}"
        lines.append(line)
    elif isinstance(egress, str) and egress:
        lines.append(f"network: {egress}")
    if as_text(sandbox.get("improve")):
        lines.append(f"to improve: {as_text(sandbox.get('improve'))}")
    return lines


@dataclass(frozen=True)
class Engine:
    name: str = ""              # "docker", "podman", or what WARDROOM_DOCKER names; "" when none is installed
    path: str = ""
    reachable: bool = False
    runtimes: tuple[str, ...] = ()
    detail: str = ""

    def describe(self) -> str:
        if not self.name:
            return "none found (Docker Engine or Desktop, OrbStack, Colima and Podman all work)"
        if not self.reachable:
            return f"{self.name} is installed but not answering: {self.detail or 'is it running?'}"
        return f"{self.name}, runtimes: {', '.join(self.runtimes) or 'default only'}"


def find_engine(env: Mapping[str, str], which: Callable[[str], str | None] = shutil.which,
                run: Callable[..., Any] = subprocess.run) -> Engine:
    """The container engine CLI and whether its daemon answers: WARDROOM_DOCKER if set, else docker, else podman."""
    configured = env.get("WARDROOM_DOCKER")
    installed = [(name, which(name)) for name in ([configured] if configured else ["docker", "podman"])]
    fallback = Engine()
    for name, path in installed:
        if not path:
            continue
        engine = _ask_engine(os.path.basename(name), path, run)
        if engine.reachable:
            return engine
        fallback = fallback if fallback.name else engine
    return fallback


def _ask_engine(name: str, path: str, run: Callable[..., Any]) -> Engine:
    def call(*arguments: str) -> tuple[int, str, str]:
        try:
            done = run([path, *arguments], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return 1, "", "no answer within 30 seconds"
        except OSError as exc:
            return 1, "", str(exc)
        return done.returncode, done.stdout or "", done.stderr or ""

    code, out, err = call("info", "--format", "{{json .Runtimes}}")
    if code == 0:
        try:
            runtimes = json.loads(out)
        except ValueError:
            runtimes = None
        if isinstance(runtimes, (dict, list)):
            return Engine(name, path, True, tuple(sorted(str(item) for item in runtimes)))
    plain_code, _, plain_err = call("info")       # Podman has no runtime list in `info`
    if plain_code == 0:
        return Engine(name, path, True)
    lines = [line.strip() for line in (plain_err or err).splitlines() if line.strip()]
    return Engine(name, path, False, detail=lines[-1] if lines else "")


def image_build_command(engine: Engine, env: Mapping[str, str]) -> list[str]:
    command = [engine.path, "build", "-t", DEFAULT_IMAGE]
    if env.get("WARDROOM_SANDBOX_UID"):     # the image's user must be the uid the core runs sandboxes as
        command += ["--build-arg", f"AGENT_UID={env['WARDROOM_SANDBOX_UID']}"]
    return [*command, str(REPO / "ops" / "sandbox")]


def ensure_image(ctx: Context, engine: Engine, run: Callable[..., Any] = subprocess.run) -> None:
    """Build the sandbox image when an engine is there and the image is not. A failure is a warning, never fatal."""
    image = ctx.env.get("WARDROOM_SANDBOX_IMAGE") or DEFAULT_IMAGE
    if not engine.reachable:
        return
    try:
        if run([engine.path, "image", "inspect", image], capture_output=True, timeout=60).returncode == 0:
            say(f"Sandbox image {image}: present.")
            return
        if image != DEFAULT_IMAGE:
            say(f"WARNING: the sandbox image {image} (WARDROOM_SANDBOX_IMAGE) is not in {engine.name}; build or pull it yourself.")
            return
        command = image_build_command(engine, ctx.env)
        say(f"Building the sandbox image (several minutes the first time):\n  {shlex.join(command)}")
        if run(command).returncode != 0:
            say("WARNING: the sandbox image could not be built, so sandboxes are not available yet. "
                "Fix what the build reported and run the command above again.")
    except (OSError, subprocess.TimeoutExpired) as exc:
        say(f"WARNING: could not check or build the sandbox image ({exc}).")


def os_release(path: str = "/etc/os-release") -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            key, separator, value = line.partition("=")
            if separator and key.strip():
                values[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return values


def system_description(platform: str = sys.platform) -> str:
    machine = platform_module.machine()
    if platform == "darwin":
        return f"macOS {platform_module.mac_ver()[0] or platform_module.release()} ({machine})"
    if platform == "win32":
        return f"{platform_module.platform()} ({machine})"
    name = os_release().get("PRETTY_NAME") or platform_module.system()
    wsl = ", inside WSL" if "microsoft" in platform_module.release().lower() else ""
    return f"{name}, kernel {platform_module.release()} ({machine}{wsl})"


def python_problem() -> str | None:
    version = ".".join(str(part) for part in sys.version_info[:3])
    if sys.version_info < MIN_PYTHON:
        return f"Python {version} is too old: Wardroom needs {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer."
    if not hasattr(tarfile, "data_filter"):
        return (f"Python {version} lacks tarfile extraction filters, which Stoa relies on to unpack apps safely; "
                f"use a current {sys.version_info[0]}.{sys.version_info[1]} patch release or a newer Python.")
    return None


def modules_report(ctx: Context, run: Callable[..., Any] = subprocess.run) -> tuple[bool, str]:
    """Whether the services' interpreter has the packages they need, and their versions (or what went wrong)."""
    code = ("import importlib.metadata as m; "
            f"print(', '.join(name + ' ' + m.version(name) for name in {REQUIRED_MODULES!r})); "
            f"import {', '.join(REQUIRED_MODULES)}")
    try:
        done = run([str(ctx.python), "-c", code], capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if done.returncode != 0:
        lines = (done.stderr or "").strip().splitlines()
        return False, lines[-1] if lines else f"exit {done.returncode}"
    return True, (done.stdout or "").strip()


def provision_hint(ctx: Context, sandbox: dict | None) -> str | None:
    """On Debian and Ubuntu the strongest tier is one root command away; never run here, only named."""
    if not ctx.platform.startswith("linux") or (isinstance(sandbox, dict) and sandbox.get("mode") == "gvisor"):
        return None
    release = os_release()
    if release.get("ID") not in ("debian", "ubuntu"):
        return None
    user = ctx.env.get("USER") or ctx.env.get("LOGNAME") or "<your-user>"
    return (f"For the strongest isolation on {release.get('PRETTY_NAME') or 'this system'} (Docker Engine, gVisor and the "
            f"sandbox firewall), run once:  sudo bash ops/provision.sh {user}")


# ---------------------------------------------------------------- install

def show(command: list[str]) -> str:
    return subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)


def ensure_token(path: Path) -> bool:
    """Create the secret wardroom-core and Stoa share (mode 0600 where the OS has file modes); True if it was made."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.read_text(encoding="utf-8").strip():
            return False
    except OSError:
        pass
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(secrets.token_urlsafe(32))
    try:
        os.chmod(path, 0o600)       # an existing empty file keeps its old mode otherwise
    except OSError:
        pass
    return True


def make_directories(ctx: Context) -> None:
    for directory in (ctx.home / "threads", ctx.logs_dir, ctx.stoa_home / "apps", ctx.stoa_home / "logs"):
        directory.mkdir(parents=True, exist_ok=True)
    if not ctx.windows:
        for directory in (ctx.home, ctx.stoa_home):
            os.chmod(directory, 0o700)


def venv_commands(ctx: Context) -> list[list[str]]:
    """What `install` runs to build the services' Python environment, in order."""
    python = str(ctx.python)
    # An environment whose base Python was removed has dangling links, which venv only replaces with --clear.
    stale = ["--clear"] if ctx.venv_dir.is_dir() else []
    create = [] if ctx.python.is_file() else [[sys.executable, "-m", "venv", *stale, str(ctx.venv_dir)]]
    return [*create,
            [python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade", "pip"],
            [python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-r", str(REPO / "ops" / "requirements.txt")]]


def build_environment(ctx: Context, run: Callable[..., Any] = subprocess.run) -> None:
    """Create the virtualenv if there is none and install the requirements into it. A failed pip is only a
    warning here (there may be no network); whether the packages are really there is checked afterwards."""
    for command in venv_commands(ctx):
        if run(command).returncode == 0:
            continue
        if command[2] == "venv":
            # What a failed creation leaves behind looks enough like an environment to be taken for one next time.
            shutil.rmtree(ctx.venv_dir, ignore_errors=True)
            hint = "  On Debian and Ubuntu:  sudo apt install python3-venv" if ctx.platform.startswith("linux") else ""
            raise LauncherError(f"could not create a virtual environment with:  {show(command)}\n{hint}".rstrip())
        say(f"WARNING: this did not succeed (no network?):  {show(command)}")


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def ask(question: str, default: str = "") -> str:
    try:
        return input(f"{question}{f' [{default}]' if default else ''}: ").strip() or default
    except EOFError:
        raise LauncherError("stopped: there is nobody to answer") from None


def choose(question: str, options: list[tuple[str, str]]) -> int:
    """The number of the option picked, from 0. The first is what Enter means."""
    say(f"\n{question}")
    for i, (name, text) in enumerate(options, 1):
        say(f"  {i}. {name}{'  (recommended)' if i == 1 else ''}")
        if text:
            say(f"     {text}")
    while True:
        answer = ask("Your choice", "1")
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer) - 1
        say(f"  Please type a number from 1 to {len(options)}.")


def fulfil_wishes(ctx: Context) -> None:
    """Do what was chosen while installing. If it does not work out, it is said, and can be done in Settings."""
    try:
        wishes = json.loads(ctx.wishes_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    ctx.wishes_path.unlink(missing_ok=True)
    if isinstance(wishes, dict) and wishes.get("basic") is True:
        settings = core_json(ctx, "/api/settings", method="PATCH", timeout=90, body={"sandbox": {"basic": True}})
        if dig(settings, "sandbox", "mode") == "basic":
            say("Basic protection is on: agents can run code on this computer.")
        else:
            why = as_text(dig(settings, "sandbox", "basic", "problem")) or "see Settings > Sandbox"
            say(f"Basic protection could not be turned on ({why}). Everything else works.")


def where_code_runs(ctx: Context, engine: "Engine", sandbox: dict | None) -> None:
    """Nothing here can run agents' code yet. Say what that means, and offer what this machine can do about it."""
    if not isinstance(sandbox, dict) or sandbox.get("available", True):
        return
    say("\nAgents cannot run code on this computer yet. They can still research, plan, write and review.")
    possible = bool(dig(sandbox, "basic", "possible"))
    if not interactive():
        say(f"To change that, {'start ' + engine.name if engine.name else 'install a container program'}" + (", or turn on basic protection in Settings > Sandbox." if possible else "."))
        return
    if engine.name and not engine.reachable:
        say(f"{engine.name} is installed but not running. Start it and run '{ctx.cli} install' again for the safer way.")
    if not possible:
        if not engine.name:
            say(f"To change that, install a container program such as Docker Desktop, and run '{ctx.cli} install' again.")
        return
    warning = as_text(dig(sandbox, "basic", "warning"))
    options = [("Use basic protection", "Code runs in the operating system's own sandbox: it can change only its project's files, and cannot read your other files. "
                                        f"Weaker than a container.{' ' + warning if warning else ''}"),
               ("Not now", "You can turn it on later in Settings > Sandbox, or install Docker, which is safer.")]
    if choose("Let agents run code?", options) == 0:
        write_atomic(ctx.wishes_path, json.dumps({"basic": True}))
        say("It is checked and turned on when Wardroom starts.")


def check_setup(ctx: Context, values: dict[str, str], what: str, run: Callable[..., Any] = subprocess.run) -> tuple[bool, str]:
    # As the service will see them: what is set in the environment comes before what is saved.
    done = run([str(ctx.python), "-m", "wardroom.setup_check", what], cwd=REPO / "core", env={**service_env(ctx), **values, **ctx.outside},
               capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    return done.returncode == 0, (done.stdout or done.stderr or "no answer").strip().splitlines()[-1]


# Each step of setting up an install for others: what is asked, and what is tried before going on.
SHARED_STEPS: list[tuple[str, str, list[tuple[str, str, bool]]]] = [
    ("The address people will use", "", [
        ("WARDROOM_PUBLIC_URL", "Address, such as https://wardroom.example.org", True)]),
    ("Signing in", "sign-in", [
        ("WARDROOM_OIDC_ISSUER", "Your identity provider's issuer address (OpenID Connect)", True),
        ("WARDROOM_OIDC_CLIENT_ID", "Client ID it gave Wardroom", True),
        ("WARDROOM_OIDC_CLIENT_SECRET_FILE", "File with the client secret (leave empty if there is none)", False),
        ("WARDROOM_OIDC_ADMIN_GROUP", "Group whose members administer Wardroom", True)]),
    ("Encryption", "keys", [
        ("WARDROOM_VAULT_URL", "Address of HashiCorp Vault", True),
        ("WARDROOM_VAULT_KEY", "Name of the key in its transit engine", True),
        ("WARDROOM_VAULT_TOKEN_FILE", "File with Wardroom's Vault token", True)]),
]


def set_up_shared(ctx: Context) -> None:
    """Ask for what a shared install needs, one step at a time, trying each before the next. Can be stopped and run again:
    what was entered is kept, and offered as the answer."""
    say("\nSetting up Wardroom for others. docs/SHARED.md explains each step, and what is not ready yet: read that part before\n"
        "people rely on it. You need a web address with TLS, an OpenID Connect provider and HashiCorp Vault.\n"
        "Secrets are not typed here: you name the file that holds them.")
    try:
        values = read_settings(ctx.shared_path)
    except DamagedSettings as damaged:      # it stays where it is until the first answer replaces it: without the file this would be a local install
        values, aside = {}, ctx.shared_path.with_name(f"shared.json.damaged-{secrets.token_hex(3)}")
        write_private(aside, ctx.shared_path.read_text(encoding="utf-8", errors="replace"))
        say(f"\n{damaged}\nA copy is kept as {aside.name}, and the questions start from the beginning.")
    values["WARDROOM_ENCRYPTION"] = "vault"
    for title, check, questions in SHARED_STEPS:
        while True:
            say(f"\n{title}")
            for name, question, needed in questions:
                if ctx.outside.get(name):
                    say(f"  {name} is set in this environment, and that is what counts: {ctx.outside[name]}")
                    values[name] = ctx.outside[name]
                    continue
                answer = ask(f"  {question}", values.get(name, ""))
                while needed and not answer:
                    answer = ask(f"  This is needed. {question}")
                if answer:
                    values[name] = os.path.abspath(os.path.expanduser(answer)) if name.endswith("_FILE") else answer
                else:
                    values.pop(name, None)
            if title == "The address people will use":
                say(f"  Register this as the redirect address with your identity provider:\n    {values['WARDROOM_PUBLIC_URL'].rstrip('/')}/auth/callback")
            write_private(ctx.shared_path, json.dumps(values, indent=2))
            if not check:
                break
            works, text = check_setup(ctx, values, check)
            say(f"  {'ok' if works else 'NOT WORKING'}: {text}")
            if works or choose("What now?", [("Change the answers", ""), ("Go on, and put it right later", "Wardroom will not start until it works.")]) == 1:
                break
    say(f"\nSaved in {ctx.shared_path}. Three things are left:\n"
        f"  1. With five people you trust present, make the recovery kit:   {ctx.cli} recovery create\n"
        f"  2. Start Wardroom, then try the kit with three of them:         {ctx.cli} recovery practise\n"
        "  3. Point your TLS proxy at Wardroom, as docs/SHARED.md describes. Nobody can sign in before step 2.")


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(f"{path.name}.{secrets.token_hex(4)}")
    with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(fresh, path)


def cmd_recovery(ctx: Context, action: str) -> int:
    """The recovery kit, with this install's settings (core/wardroom/recovery_kit.py)."""
    if not_installed(ctx):
        raise LauncherError(not_installed(ctx) or "")
    made = ctx.home / f"recovery-key.{secrets.token_hex(4)}"
    env = {**service_env(ctx), **({"WARDROOM_RECOVERY_KEY_OUT": str(made)} if action == "create" else {})}
    code = subprocess.run([str(ctx.python), "-m", "wardroom.recovery_kit", action], cwd=REPO / "core", env=env).returncode
    if made.is_file():
        public = made.read_text(encoding="utf-8").strip()
        made.unlink()
        if ctx.shared_path.is_file():
            write_private(ctx.shared_path, json.dumps({**read_settings(ctx.shared_path), "WARDROOM_RECOVERY_KEY": public}, indent=2))
            say(f"The setting is saved in {ctx.shared_path}. Start Wardroom, then:  {ctx.cli} recovery practise")
    return code


def cmd_install(ctx: Context, whom: str | None = None) -> int:
    problem = python_problem()
    if problem:
        raise LauncherError(problem)
    if whom is None:                        # asked once: an install that is there already knows what it is
        whom = "others" if ctx.shared_path.is_file() else "me"
        if whom == "me" and interactive() and not (ctx.home / "wardroom.db").exists() and choose("Who is this for?", [
                ("Just me", "Wardroom runs on this computer, and only you use it."),
                ("Other people too", "One Wardroom for an organization, with its own sign-in. A preview: not ready for real use yet.")]) == 1:
            whom = "others"
    if whom == "others" and not interactive():
        raise LauncherError("setting up an install for others asks questions, so run it in a terminal. docs/SHARED.md has the settings if you would rather set them yourself")
    if whom == "me" and ctx.shared_path.is_file():
        raise LauncherError(f"this install is set up for others ({ctx.shared_path}). docs/SHARED.md says how to make it a local one again")
    make_directories(ctx)
    say(f"Data: {ctx.home}\nApps: {ctx.stoa_home}")
    if ctx.env.get("WARDROOM_PYTHON"):
        say(f"Using the interpreter WARDROOM_PYTHON names, as it is: {ctx.python}")
    else:
        say("Setting up the Python environment (this can take a minute the first time)...")
        build_environment(ctx)
    ready, detail = modules_report(ctx)
    if not ready:
        raise LauncherError(f"the Python environment at {ctx.python} is missing packages ({detail}). "
                            f"They are listed in ops/requirements.txt; with a network connection, run this again.")
    say(f"Python environment ok: {detail}")
    if ensure_token(ctx.token_path):
        say(f"Created the token wardroom-core and Stoa share: {ctx.token_path}")
    engine = find_engine(ctx.env)
    if engine.name:
        say(f"Container engine: {engine.describe()}")
    ensure_image(ctx, engine)
    sandbox, why_not = run_probe(ctx)
    if not isinstance(sandbox, dict) or sandbox.get("available", True):          # (if there is none, where_code_runs says so in plain words)
        say(f"Where agents' code runs: {isolation_lines(sandbox, why_not)[0]}")
    hint = provision_hint(ctx, sandbox)
    if hint:
        say(f"  {hint}")
    if whom == "others":
        set_up_shared(ctx)
        return 0
    where_code_runs(ctx, engine, sandbox)
    say(f"\nDone. '{ctx.cli} doctor' has the details of what was found.")
    if interactive() and ask("Start Wardroom now? (y/n)", "y").lower().startswith("y"):
        return cmd_start(ctx)
    say(f"Start it with:  {ctx.cli} start")
    return 0


# ---------------------------------------------------------------- status, doctor, logs, open

def dig(value: Any, *keys: str) -> Any:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def credential_line(settings: Any) -> tuple[bool, str]:
    """(usable, description) of the model credential the running core reports. The core never reveals a secret."""
    credential = dig(settings, "llm", "api_key")
    if dig(settings, "llm", "mode") == "mock":
        return True, "scripted model: nothing is sent to the API"
    present = bool(dig(credential, "present"))
    return present, f"{'ready' if present else 'NOT SIGNED IN'}: {as_text(dig(credential, 'detail')) or 'no detail given'}"


def cmd_status(ctx: Context) -> int:
    ours = supervisor_running(ctx)
    if not core_is_up(ctx):
        if ours:
            say(f"Wardroom's supervisor is running (pid {read_pid(ctx.pid_path) or 'unknown'}) but the web app is not "
                f"answering on port {ctx.port}. See:  {ctx.cli} logs")
            return 1
        say(f"Wardroom is not running. Start it with:  {ctx.cli} start")
        return 3
    settings = core_json(ctx, "/api/settings", timeout=45)
    say(f"Wardroom {as_text(dig(settings, 'version')) or '(unknown version)'} is running at {ctx.url}")
    if not ours:
        say(f"  note         : it was not started by this launcher with this data directory ({another_install(ctx.platform)})")
    say(f"  model access : {credential_line(settings)[1]}")
    lines = isolation_lines(dig(settings, "sandbox"), "the core did not answer")
    say(f"  sandboxes    : {lines[0]}")
    for line in lines[1:]:
        say(f"                 {line}")
    say(f"  app hosting  : {'ready' if dig(settings, 'stoa', 'available') else 'NOT RUNNING'} at "
        f"{as_text(dig(settings, 'stoa', 'base_url')) or 'http://localhost:' + str(ctx.stoa_port)}")
    if ours:
        say(f"  data         : {ctx.home}   (supervisor pid {read_pid(ctx.pid_path) or 'unknown'})")
    return 0


def cmd_doctor(ctx: Context) -> int:
    blocking: list[str] = []        # Wardroom cannot start until these are fixed
    notes: list[str] = []           # it runs, with less than it could

    def row(label: str, text: str) -> None:
        say(f"  {label:<13}: {text}")

    say("Wardroom doctor")
    row("system", system_description(ctx.platform))
    row("python", f"{'.'.join(str(part) for part in sys.version_info[:3])} ({sys.executable})")
    problem = python_problem()
    if problem:
        blocking.append(f"{problem} Install a newer Python and run '{ctx.cli} install' with it.")
    if ctx.windows and "WindowsApps" in f"{sys.executable} {sys.base_prefix}":
        notes.append("This is the Microsoft Store Python, which keeps %LOCALAPPDATA% in a private per-app folder: the data "
                     "directory will not be where the path above says. Use Python from python.org, or set WARDROOM_HOME "
                     "and STOA_HOME to folders outside AppData.")
    for label, path in (("data", ctx.home), ("app data", ctx.stoa_home)):
        row(label, f"{path}{'' if path.is_dir() else '  (not created yet)'}")
        if path.is_dir() and not os.access(path, os.W_OK):
            blocking.append(f"{path} is not writable by this user. Fix its ownership, or point "
                            f"{'WARDROOM_HOME' if path == ctx.home else 'STOA_HOME'} somewhere that is.")
    installed = not_installed(ctx) is None
    if installed:
        installed, detail = modules_report(ctx)
        row("environment", f"{ctx.python} ({detail})")
        if not installed:
            blocking.append(f"The Python environment is incomplete ({detail}). Run:  {ctx.cli} install")
    else:
        row("environment", "not installed")
        blocking.append(not_installed(ctx) or "")
    ours = supervisor_running(ctx)
    for port, variable, expected in ((ctx.port, "WARDROOM_PORT", "wardroom"), (ctx.stoa_port, "STOA_PORT", "stoa")):
        state = port_state(port)
        if state == "free":
            row(f"port {port}", "free")
        elif state == expected and ours:
            row(f"port {port}", "in use by Wardroom (it is running)")
        else:
            row(f"port {port}", "NOT AVAILABLE")
            blocking.append(port_problem(port, variable, state) or "")
    engine = find_engine(ctx.env)
    row("engine", engine.describe())
    if engine.name and not engine.reachable and "permission denied" in engine.detail.lower():
        notes.append(f"{engine.name} is installed but refuses this session (permission denied). If your user was just "
                     f"given access to it (the docker group on Linux, docker-users on Windows), log out and in again; "
                     f"then run '{ctx.cli} restart'.")
    elif engine.name and not engine.reachable:
        notes.append(f"Start {engine.name} (its daemon or desktop app is not answering) to get container isolation.")
    settings = core_json(ctx, "/api/settings", timeout=45) if ours and core_is_up(ctx) else None
    if isinstance(settings, dict):
        sandbox, why_not = dig(settings, "sandbox"), "the core gave no sandbox report"
    elif installed:
        sandbox, why_not = run_probe(ctx)
    else:
        sandbox, why_not = None, "Wardroom is not installed yet"
    lines = isolation_lines(sandbox if isinstance(sandbox, dict) else None, why_not)
    row("isolation", lines[0])
    for line in lines[1:]:
        say(f"                 {line}")
    hint = provision_hint(ctx, sandbox if isinstance(sandbox, dict) else None)
    if hint:
        notes.append(hint)
    if isinstance(settings, dict):
        usable, text = credential_line(settings)
        row("model access", text)
        if not usable:
            notes.append(f"No model credentials yet: run '{ctx.cli} login', or paste an API key or token in Settings > Model access.")
    else:
        row("model access", f"unknown while Wardroom is not running (start it, then run '{ctx.cli} doctor' again)")
    for title, items in (("Problems (Wardroom cannot start until these are fixed)", blocking), ("Notes", notes)):
        if items:
            say(f"\n{title}:")
            for item in items:
                say(f"  - {item}")
    say("\nResult: " + ("Wardroom CANNOT start on this machine yet." if blocking else "Wardroom can run on this machine."))
    return 1 if blocking else 0


def cmd_logs(ctx: Context, lines: int = 60) -> int:
    files = sorted(ctx.logs_dir.glob("*.log")) if ctx.logs_dir.is_dir() else []
    if not files:
        say(f"no logs yet in {ctx.logs_dir}")
        return 0
    for path in files:
        say(f"==> {path} <==")
        for line in tail(path, lines):
            say(line)
        say()
    return 0


# ---------------------------------------------------------------- going back to an earlier database

def database_copies(ctx: Context) -> list[Path]:
    """The copies made before each upgrade (core/wardroom/upgrade.py), newest first."""
    return sorted((ctx.home / "backups").glob("wardroom-v*.db"), key=lambda p: p.stat().st_mtime, reverse=True)


def check_database(path: Path) -> int:
    """The version of a Wardroom database file, once it is known to be one and to be sound."""
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            if conn.execute("PRAGMA integrity_check(1)").fetchone()[0] != "ok":
                raise LauncherError(f"{path} is damaged")
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'").fetchone():
                raise LauncherError(f"{path} is not a Wardroom database")
            return conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise LauncherError(f"{path} cannot be read as a database: {exc}") from exc


def copy_database(source: Path, target: Path) -> None:
    """Make `target` hold exactly what `source` does, through SQLite, so that neither file's journal is left behind."""
    a = sqlite3.connect(str(source))
    try:
        b = sqlite3.connect(str(target))
        try:
            a.backup(b)
        finally:
            b.close()
    finally:
        a.close()


def cmd_restore(ctx: Context, name: str | None = None) -> int:
    if ctx.env.get("WARDROOM_DATABASE_URL"):         # the file here is not what Wardroom uses
        raise LauncherError("Wardroom's database is on a PostgreSQL server (WARDROOM_DATABASE_URL). Nothing here was changed: go back to a backup of that server, with its own tools.")
    copies = database_copies(ctx)
    if not name:
        if not copies:
            say(f"There are no copies in {ctx.home / 'backups'}. One is made before each upgrade of the database.")
            return 0
        say("Copies of the database, newest first:")
        for p in copies:
            say(f"  {p.name}   {time.strftime('%Y-%m-%d %H:%M', time.localtime(p.stat().st_mtime))}   {p.stat().st_size / 1e6:.1f} MB")
        say(f"Go back to one with:  {ctx.cli} restore <name>   Work done since then is not in it.")
        return 0
    chosen = next((p for p in copies if p.name == name), None)
    if chosen is None:
        raise LauncherError(f"there is no copy named '{name}'. See them with:  {ctx.cli} restore")
    version = check_database(chosen)
    lock = acquire_lock(ctx.lock_path)
    if lock is None or core_is_up(ctx):
        if lock is not None:
            lock.close()
        raise LauncherError(f"Wardroom is running. Stop it first:  {ctx.cli} stop")
    try:
        current = ctx.home / "wardroom.db"
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        if current.exists():
            try:
                kept = ctx.home / "backups" / f"wardroom-v{check_database(current)}-{stamp}-replaced.db"
                os.close(os.open(kept, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                copy_database(current, kept)
                check_database(kept)
            except LauncherError:           # what is there now is not a sound database: set it aside, whole
                kept = current.with_name(f"wardroom.db.damaged-{stamp}")
                for suffix in ("", "-wal", "-shm"):
                    part = current.with_name(current.name + suffix)
                    if part.exists():
                        part.rename(kept.with_name(kept.name + suffix))
            say(f"What was there is kept as {kept}")
        copy_database(chosen, current)
        if check_database(current) != version:
            raise LauncherError(f"the database does not match the copy; do not start Wardroom. The copy is still at {chosen}")
    finally:
        lock.close()
    say(f"Restored {chosen.name} (database version {version}).")
    say("A newer Wardroom upgrades it again when it starts. To stay on an older Wardroom, install that before starting.")
    return 0


def cmd_demo(ctx: Context) -> int:
    """Invented projects, a scripted model and a data folder of its own: nothing of this install is read or changed."""
    if not ctx.python.is_file():
        raise LauncherError(f"Wardroom is not installed yet. Run this first:  {ctx.cli} install")
    env = {k: v for k, v in ctx.outside.items() if not k.startswith(("WARDROOM_", "STOA_", "ANTHROPIC_")) or k.startswith("WARDROOM_DEMO_")}
    say("Opening a sample workspace, played by a scripted model. It costs nothing and touches nothing of yours. Ctrl+C ends it.")
    try:
        return subprocess.call([str(ctx.python), str(REPO / "ops" / "demo.py")], cwd=REPO, env={"WARDROOM_DEMO_OPEN": "1", **env})
    except KeyboardInterrupt:
        return 0


def cmd_open(ctx: Context) -> int:
    open_browser(ctx)
    return 0


# ---------------------------------------------------------------- signing in to the Claude API

def is_anthropic_ant(path: str, run: Callable[..., Any] = subprocess.run) -> bool:
    """Whether `path` is Anthropic's ant CLI rather than Apache Ant, which installs a program of the same name."""
    try:
        done = run([path, "--version"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0 and "apache" not in f"{done.stdout} {done.stderr}".lower()


def find_ant(ctx: Context, which: Callable[[str], str | None] = shutil.which, run: Callable[..., Any] = subprocess.run,
             user_home: Path | None = None) -> str | None:
    local = (user_home or Path.home()) / ".local" / "bin" / "ant"     # where ops/ctl.sh installs it on Linux
    candidates = [which("ant"), str(local) if not ctx.windows and local.is_file() else None]
    return next((path for path in candidates if path and is_anthropic_ant(path, run)), None)


def ant_missing_text(ctx: Context) -> str:
    return ("Anthropic's `ant` CLI is not on PATH, so there is nothing to sign in with yet.\n"
            f"  Install it as described at {ANT_DOCS}\n"
            f"  and then run:  {ctx.cli} login\n"
            "Or do without it: open Wardroom, go to Settings > Model access, and paste an API key or an OAuth token.")


def login_command(ctx: Context, ant: str | None, which: Callable[[str], str | None] = shutil.which) -> list[str] | None:
    """The command that signs in, or None when there is nothing to run. Only on Linux, and only through the
    existing ops/ctl.sh, is the CLI ever downloaded; on macOS and Windows the user installs it."""
    if ant:
        return [ant, "auth", "login"]
    if ctx.platform.startswith("linux") and which("bash") and which("curl"):
        return ["bash", str(REPO / "ops" / "ctl.sh"), "login"]
    return None


def cmd_login(ctx: Context) -> int:
    ant = find_ant(ctx)
    command = login_command(ctx, ant)
    if command is None:
        say(ant_missing_text(ctx))
        return 1
    if ant:
        say("Signing in to the Claude API (OAuth) with Anthropic's ant CLI; approve the request in your browser.\n")
    else:
        say("Anthropic's ant CLI is not installed: ops/ctl.sh will download it into ~/.local/bin (user-level, no root)\n"
            "and start the sign-in. Open the URL it prints in a browser on this computer and approve.\n")
    code = subprocess.call(command, env=service_env(ctx))
    if code != 0:
        raise LauncherError(f"The sign-in did not complete (exit {code}). Run '{ctx.cli} login' again.")
    if core_is_up(ctx):
        settings = core_json(ctx, "/api/settings/credentials/recheck", method="POST", timeout=45)
        say(f"\nWardroom is now using: {as_text(dig(settings, 'llm', 'api_key', 'detail')) or 'see Settings > Model access'}")
    else:
        say(f"\nSigned in. Start Wardroom with:  {ctx.cli} start")
    return 0


def cmd_auth(ctx: Context) -> int:
    ant = find_ant(ctx)
    if ant:
        subprocess.call([ant, "auth", "status"])
    else:
        say(f"Anthropic's ant CLI is not installed, so there is no sign-in to show. '{ctx.cli} login' explains how to get it.")
    if core_is_up(ctx):
        credential = dig(core_json(ctx, "/api/settings", timeout=45), "llm", "api_key")
        say(f"\nWardroom is using: {as_text(dig(credential, 'source')) or 'unknown'} - {as_text(dig(credential, 'detail'))}")
    return 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=os.environ.get("WARDROOM_CLI") or "wardroomctl.py",
        description="Install, run and check Wardroom on this computer.")
    commands = parser.add_subparsers(dest="command", metavar="command")
    install = commands.add_parser("install", help="set Wardroom up on this computer, for yourself or for others")
    install.add_argument("--for", dest="whom", choices=("me", "others"), help="just for you (what Enter means), or an install that other people sign in to")
    recovery = commands.add_parser("recovery", help="an install for others: make, practise or use the recovery kit")
    recovery.add_argument("action", choices=("create", "practise", "restore"))
    for name, text in (("start", "start Wardroom in the background and open the web app"),
                       ("restart", "stop, then start")):
        start = commands.add_parser(name, help=text)
        start.add_argument("--mock", action="store_true", help="use the scripted offline model (no API access needed)")
        start.add_argument("--foreground", action="store_true", help="stay attached to this terminal")
        start.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    commands.add_parser("stop", help="stop Wardroom")
    commands.add_parser("status", help="say whether it is running and how (exit 0 running, 3 not running)")
    logs = commands.add_parser("logs", help="print the last lines of the service logs")
    logs.add_argument("lines", nargs="?", type=int, default=60)
    restore = commands.add_parser("restore", help="go back to a copy of the database made before an upgrade; without a name, list them")
    restore.add_argument("name", nargs="?")
    commands.add_parser("open", help="open the web app in a browser")
    commands.add_parser("demo", help="look around in a sample workspace, without an API key")
    commands.add_parser("doctor", help="check this machine; exit 0 when Wardroom can run")
    commands.add_parser("login", help="sign in to the Claude API with Anthropic's ant CLI")
    commands.add_parser("auth", help="show who is signed in and what Wardroom is using")
    supervise = commands.add_parser("supervise")        # internal: what `start` launches
    supervise.add_argument("--mock", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):     # a console that cannot show a character must not end the command
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    if sys.version_info < MIN_PYTHON:
        print(python_problem(), file=sys.stderr)
        return 1
    args = build_parser().parse_args(argv)
    try:
        command = args.command or "status"
        try:
            ctx = make_context()
        except DamagedSettings:
            if command != "install":        # which sees from the file that this is a shared install, whatever is in it
                raise
            ctx = make_context(fresh=True)
        if command == "install":
            return cmd_install(ctx, args.whom)
        if command == "recovery":
            return cmd_recovery(ctx, args.action)
        if command in ("start", "restart"):
            if command == "restart":
                cmd_stop(ctx)
            return cmd_start(ctx, mock=args.mock, foreground=args.foreground, browser=not args.no_browser)
        if command == "supervise":
            if not_installed(ctx):
                raise LauncherError(not_installed(ctx) or "")
            return Supervisor(ctx, mock=args.mock).run()
        if command == "logs":
            return cmd_logs(ctx, args.lines)
        if command == "restore":
            return cmd_restore(ctx, args.name)
        simple = {"stop": cmd_stop, "status": cmd_status, "open": cmd_open, "demo": cmd_demo, "doctor": cmd_doctor,
                  "login": cmd_login, "auth": cmd_auth}
        return simple[command](ctx)
    except LauncherError as exc:
        print(f"wardroom: {exc}", file=sys.stderr, flush=True)
        return 1
    except OSError as exc:      # an unreadable or unwritable data directory, most likely: say so without a traceback
        print(f"wardroom: {exc}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
