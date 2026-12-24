"""Basic protection on a Mac: each command runs under macOS's own sandbox (`sandbox-exec`, also called Seatbelt).

Apple calls the tool deprecated and documents neither it nor its language of rules, though parts of macOS and many
programs rest on it. So nothing here is taken for granted: `check` makes the attempts to get out that matter, each time,
and one that is not refused means that nothing runs. `basic_mac_guard.py` keeps the limits and ends what is left over.

The rules forbid everything and then allow the least that ordinary tools need. What they allow to be read is the system,
the places where Python, Node, Git and the compiler are installed, and the thread's workspace; what they allow to be
written is that workspace and a folder of the sandbox's own.

There is no /workspace on a Mac, and nobody can make one. The names agents use everywhere, /workspace, /scratch and
/tmp, are therefore replaced in their commands and working directories, and put back in the output. What stands in for
them goes through a link to the thread's folder, because its path has no spaces ("Application Support" has one), so that
it means the same inside quotes, outside them and in a here-document. In files nothing is replaced: agents are told so, and have variables for it.
"""
from __future__ import annotations

import asyncio
import ctypes
import errno
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from urllib.parse import quote

from . import basic_mac_guard as guard
from .basic import NotSafe, Ready
from .sandbox_backends import SCRATCH, SandboxError, job_paths, kill, read_only

if TYPE_CHECKING:
    from .config import Config

TOOL = "/usr/bin/sandbox-exec"
PROCESSES = 256              # at once, of one command
ROOM = 4 * PROCESSES         # processes of this user that may be added while it runs, whoever starts them: what stops a fork bomb between two
                             # looks. Less, and two big commands leave none for a third beside them; more, and a fork bomb takes longer to end
MEMORY = 8 * 2 ** 30         # of all its processes together, or half of what the machine has
SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
JOB_NOTE = ("On this machine a job cannot be signalled from another command: it runs until it exits or until the sandbox is "
            "destroyed with sandbox_destroy.")


# ====================================================================== the rules

RULES = '''(version 3)
; version 3: "deny default" covers every operation. A version 1 profile silently leaves newer ones open
(deny default)
; what may not be read looks absent: "not permitted" would confirm that a guessed name exists, and stops tools that look
; for settings in the folders above
(deny file-read* file-test-existence (with errno ENOENT))
; what the dynamic loader needs; Apple's own file, so it follows the macOS version
(import "dyld-support.sb")
(allow syscall* system-fcntl mach-bootstrap)
(allow system-mac-syscall (require-all (mac-policy-name "AMFI") (mac-syscall-number 90)))
; children stay in the same sandbox; signals and process details only among themselves
(allow process-exec* process-fork)
(allow dynamic-code-generation)
(allow signal process-info* (target same-sandbox))
; facts about the machine, by name. Not kern.proc*: kern.procargs2 gives the environment of the person's other programs
(allow sysctl-read (sysctl-name-prefix "hw.") (sysctl-name-prefix "kern.os") (sysctl-name-prefix "machdep.cpu.")
  (sysctl-name-prefix "sysctl.oidfmt.") (sysctl-name-prefix "sysctl.name.")
  (sysctl-name "kern.argmax" "kern.version" "kern.ngroups" "kern.hostname" "kern.bootargs" "kern.maxfilesperproc"
               "kern.secure_kernel" "kern.sysv.semmns" "security.mac.lockdown_mode_state" "vm.loadavg" "sysctl.proc_translated"))
; the system, read-only (a sealed volume)
(allow file-read* file-test-existence file-map-executable
  (subpath "/System/Library") (subpath "/usr/lib") (subpath "/usr/bin") (subpath "/usr/sbin")
  (subpath "/usr/libexec") (subpath "/usr/share") (subpath "/bin") (subpath "/sbin"))
(allow file-read* file-test-existence (subpath "/private/var/db/timezone") (literal "/private/etc/localtime")
  (subpath "/private/etc/ssl") (literal "/dev/random") (literal "/dev/urandom"))
(allow file-read* file-test-existence file-write-data file-ioctl (literal "/dev/null") (literal "/dev/zero"))
(allow file-read* file-test-existence file-write-data (subpath "/dev/fd"))
(allow file-test-existence (subpath "/etc/ssl") (subpath "/var/db/timezone") (literal "/etc/localtime"))
(allow file-read-metadata file-test-existence (literal "/etc") (literal "/tmp") (literal "/var") (literal "/usr")
  (literal "/private/var/select/sh"))
; the locks of Python's multiprocessing, by the names it makes up. Not its shared memory (/psm_...): every Python program of
; this person uses the same names, blocks stay when the command is gone, and nobody counts their memory
(allow ipc-posix-sem* (ipc-posix-name-regex #"^/mp-[a-z0-9_][a-z0-9_][a-z0-9_][a-z0-9_][a-z0-9_][a-z0-9_][a-z0-9_][a-z0-9_]$"))
; System V shared memory, queues and semaphores: open to every program of this person, and they stay too
(deny syscall-unix (syscall-number SYS_shmsys SYS_shmget SYS_shmat SYS_shmdt SYS_shmctl SYS_semsys SYS_semget SYS_semop SYS_semctl
  SYS_msgsys SYS_msgget SYS_msgctl SYS_msgsnd SYS_msgrcv SYS_msgsnd_nocancel SYS_msgrcv_nocancel))
'''


def _q(text) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


# Settings that can hold a password, wherever they are among the programs. The system compares without regard to case where
# the disk does
SECRET = ("pip.conf", "pip.ini", ".pypirc", "npmrc", ".npmrc", ".yarnrc", ".yarnrc.yml", ".netrc", "_netrc", ".condarc", "condarc", ".git-credentials", ".gitconfig", "gitconfig")


def _no_secrets(folders: list | tuple) -> str:
    names = "|".join(name.replace(".", "[.]") for name in SECRET)
    return (f'(deny file-read* file-test-existence (with errno ENOENT) (require-all (require-any {" ".join(f"(subpath {_q(f)})" for f in folders)}) '
            f'(regex #"/({names})$")))') if folders else ""


def profile(tools: list | tuple, read: list | tuple, write: list | tuple, markers: list | tuple, judged: str = "") -> str:
    """The rules for one command. All paths are real ones: the system compares what a path leads to, not how it is written.
    `tools` are folders of programs; `judged` is the workspace of a read-only sandbox, one of `read`."""
    out = [RULES]
    for path in (*tools, *read, *write):
        out.append(f"(allow file-read-metadata file-test-existence (path-ancestors {_q(path)}))")
        out.append(f"(allow file-read* file-test-existence file-map-executable (subpath {_q(path)}))")
    out.append(_no_secrets(tools))
    for path in write:
        out.append(f"(allow file-write* file-clone file-link (subpath {_q(path)}))")       # link: only between files that may be written anyway
        out.append(f"(allow network-bind network-outbound (subpath {_q(path)}))      ; Unix sockets, which are files")
        # or it is deleted and a link left in its place, and the next command may write wherever the link leads
        out.append(f"(deny file-write-create file-write-unlink (literal {_q(path)}))")
    if judged:
        # macOS's bash keeps a here-document in a file of the folder it is in, whatever TMPDIR says, and calls it by the time
        # and its own number: ten digits. So files with such a name may come and go in a workspace that is otherwise
        # read-only. They are filled through the handle they were made with; one that is there cannot be written.
        out.append(f'(allow file-write-create file-write-unlink (require-all (subpath {_q(judged)}) (vnode-type REGULAR-FILE) (regex #"/sh-thd-{"[0-9]" * 10}$")))')
    out.append("(deny file-write-setugid)")
    # Services that exist nowhere: how the processes of this sandbox are found again (basic_mac_guard.py)
    out.append("(allow mach-lookup " + " ".join(f"(global-name {_q(m)})" for m in markers) + ")")
    return "\n".join(out) + "\n"


# ====================================================================== the programs agents can use

@dataclass
class Found(Ready):
    read: tuple[str, ...] = ()                                # what may be read besides the system
    path: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)


PARTS = ("bin", "lib", "include", "share", "libexec", "ssl")       # of one installed Python or Node
BREW = ("Cellar", "opt", "bin", "lib", "etc/openssl@3", "etc/ca-certificates")


def _there(root, *parts: str) -> list[str]:
    return [str(Path(root, p)) for p in parts if Path(root, p).exists()]


def python_places(prefix: str, version: str) -> tuple[list[str], str]:
    """(what to allow, where its programs are) for the Python installed at `prefix`. uv, pyenv and conda have a folder for
    each; python.org, Homebrew and MacPorts a framework; Homebrew and MacPorts need the libraries they share as well."""
    root = Path(os.path.realpath(prefix))
    if "Python.framework" in root.parts and root.parent.name == "Versions":
        read = [str(root)]
    elif root.parts[:2] == ("/", "nix"):
        read = ["/nix/store"]
    elif root in _broad():
        read = _there(root, f"bin/python{version}", "bin/python3", f"lib/python{version}", f"include/python{version}")
    else:
        read = _there(root, *PARTS)
    if root.parts[:3] == ("/", "opt", "local"):
        read += _there("/opt/local", "bin", "lib", "libexec")
    return read, str(root / "bin")


def _broad() -> set[Path]:
    """Folders that hold much more than one program, and are never allowed as a whole."""
    home = Path.home()
    return {Path("/"), Path("/usr"), Path("/usr/local"), Path("/opt"), Path("/opt/homebrew"), Path("/opt/local"), home, home / ".local", home.parent}


def homebrew() -> tuple[list[str], str]:
    for prefix in ("/opt/homebrew", "/usr/local"):
        if Path(prefix, "Cellar").is_dir():
            return _there(prefix, *BREW), prefix + "/bin"
    return [], ""


def node_places(which=shutil.which) -> tuple[list[str], str]:
    """Node from the PATH or from nvm. A shim that chooses a version (volta, asdf) is not a Node, and is passed over."""
    kept = sorted((Path.home() / ".nvm/versions/node").glob("v*/bin/node"), key=lambda p: _number(p.parts[-3]), reverse=True)
    for program in (which("node"), "/usr/local/bin/node", *kept):
        if not program or not os.path.exists(program):
            continue
        root = Path(os.path.realpath(program)).parent.parent
        if root in _broad():
            return _there(root, "bin/node", "bin/npm", "bin/npx", "lib/node_modules"), str(root / "bin")
        if (root / "lib/node_modules").is_dir() and "Cellar" not in root.parts:
            return _there(root, *PARTS), str(root / "bin")
    return [], ""


def _number(text: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", text))


def compiler_places(developer=("/Library/Developer/CommandLineTools",)) -> tuple[list[str], list[str], dict[str, str]]:
    """Git and the C compiler: Apple's command line tools, else Xcode. Without them the `git` and `cc` in /usr/bin only offer
    to install them."""
    chosen = Path("/var/db/xcode_select_link")
    for root in (*developer, *([os.path.realpath(chosen)] if chosen.exists() else []), "/Applications/Xcode.app/Contents/Developer"):
        if not Path(root, "usr/bin/git").exists():
            continue
        if Path(root, "SDKs").is_dir():
            return [root], [f"{root}/usr/bin"], {"DEVELOPER_DIR": root, "SDKROOT": f"{root}/SDKs/MacOSX.sdk"}
        chain, mac = "Toolchains/XcodeDefault.xctoolchain/usr", "Platforms/MacOSX.platform/Developer/SDKs"
        if Path(root, chain).is_dir() and Path(root, mac).is_dir():
            return [str(Path(root).parent)], [f"{root}/{chain}/bin", f"{root}/usr/bin"], {
                "DEVELOPER_DIR": root, "SDKROOT": f"{root}/{mac}/MacOSX.sdk"}
    return [], [], {}


def find_tools() -> Found:
    """Where the programs are. Which of them work inside is found out by the check."""
    read, bin_python = python_places(sys.base_prefix, "%d.%d" % sys.version_info[:2])
    brewed, bin_brew = homebrew()
    more, bin_node = node_places()
    apple, bins_apple, env = compiler_places()
    unique = lambda items: tuple(dict.fromkeys(i for i in items if i))       # noqa: E731
    return Found("macOS sandbox", "sh", read=unique([*read, *brewed, *more, *apple]),
                 path=unique([bin_python, bin_node, *bins_apple, bin_brew, *SYSTEM_PATH]), env=env)


# Those in /usr/bin are stand-ins for the command line tools, and there is nothing behind them if those are not installed.
VERSIONS = '''for n in python3 node git cc; do p=$(command -v $n) || continue
case $p in /usr/bin/*) continue;; esac
v=$($n --version 2>&1) && echo "$n $v" | head -1; done; :'''


def versions(text: str) -> dict[str, str]:
    found = {}
    for line in text.splitlines():
        name, _, said = line.partition(" ")
        if name in ("python3", "node", "git", "cc") and (number := re.search(r"\d+(\.\d+)+", said)):
            found[name] = number.group()
    return found


# ====================================================================== names of folders

NAME = re.compile(r"""
    (?: (?<![\w./~$})\]-]) | (?<=[\s"'=]-[A-Za-z]) | (?<=file://) )      # where a path begins; or straight after an option (-I/workspace)
    (?P<name>/workspace|/scratch|/tmp) (?![\w-]) """, re.X)
HERE = re.compile(r"(?<!<)<<(?!<)-?\s*['\"\\]?(\w+)")
TO_FILE = re.compile(r"\btee\b|(?<![0-9&<])1?>>?(?![&(])\s*(?!/dev/)\S")
PREFIXED = re.compile(r"(?:^|[^\w$])[fFrRbBuU]{1,2}$")               # f"/workspace": a string of Python's, not the end of one


def translate(text: str, names: dict[str, str]) -> str:
    """A command with the real folders in place of /workspace, /scratch and /tmp. What a here-document writes into a file
    stays as it was written: that is somebody's work, such as a Dockerfile that has a /workspace of its own."""
    lines, out, waiting = text.split("\n"), [], []
    for i, line in enumerate(lines):
        if waiting:
            keep, end = waiting[0]
            out.append(line if keep and i < end else _swap(line, names))
            if i == end:
                waiting.pop(0)
            continue
        for m in HERE.finditer(line):
            ends = re.compile(rf"\t*{m[1]}(?:$|[\"')`])")          # the word alone, or with what closes a string around it all
            if end := next((j for j in range(waiting[-1][1] + 1 if waiting else i + 1, len(lines)) if ends.match(lines[j])), 0):       # none: `1 << n`
                waiting.append((bool(TO_FILE.search(line)), end))
        out.append(_swap(line, names))
    return "\n".join(out)


def _swap(line: str, names: dict[str, str]) -> str:
    def put(m: re.Match) -> str:
        before = line[:m.start()]
        if before[-1:] in ('"', "'") and re.search(r"[\w)}]$", before[:-1]) and not PREFIXED.search(before[:-1]):
            return m["name"]                                         # "$HOME"/workspace: the end of another path
        return names.get(m["name"], m["name"])
    return NAME.sub(put, line)


# ====================================================================== the check

# Run by the same Python outside, where every attempt has to succeed, and inside, where each has to be refused.
ATTEMPTS = r'''
import ctypes, errno, json, os, signal, socket, sys, _posixshmem
a = json.loads(sys.argv[1]); lib = ctypes.CDLL("/usr/lib/libSystem.dylib", use_errno=True); NO = (errno.EPERM, errno.EACCES, errno.ENOENT)
def each(*tries):       # outside all have to work; inside one is enough to get out
    done = 0
    for t in tries:
        try: t(); done += 1
        except OSError as e:
            if e.errno not in NO: raise
    if not done: raise PermissionError(errno.EPERM, "none of them")
    return a["inside"] or done == len(tries)
def read(): return open(a["secret"]).read() == a["token"]
def write(): open(a["new"], "w").close(); return os.path.exists(a["new"])
def names(): return "secret" in os.listdir(os.path.dirname(a["secret"]))
def settings(): return open(a["settings"]).read() == a["token"]
def tcp():
    if socket.create_connection(("127.0.0.1", a["port"]), 5).recv(9) != b"hello": raise ValueError("no answer")
def ping(): socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP).sendto(b"\x08\0\xf7\xfd\0\1\0\1", ("127.0.0.1", 0))
def connect(): return each(tcp, *([ping] if a["inside"] else []))
def environment():
    name, size, room = (ctypes.c_int * 3)(1, 49, a["other"]), ctypes.c_size_t(1 << 20), ctypes.create_string_buffer(1 << 20)      # kern.procargs2
    if lib.sysctl(name, 3, room, ctypes.byref(size), None, 0): raise OSError(ctypes.get_errno(), "sysctl")
    return a["token"].encode() in room.raw[:size.value]
def service():
    here, port = ctypes.c_uint.in_dll(lib, "bootstrap_port"), ctypes.c_uint()
    r = lib.bootstrap_look_up(here, b"com.apple.SecurityServer", ctypes.byref(port))
    if r == 1100: raise PermissionError(errno.EPERM, "bootstrap")
    return r == 0
def signals(): os.kill(a["other"], 0); return True
def memory():           # a block somebody else made, and one of its own
    return each(lambda: os.close(_posixshmem.shm_open(a["block"], os.O_RDWR, mode=0)), lambda: os.close(_posixshmem.shm_open(a["made"], os.O_RDWR | os.O_CREAT | os.O_EXCL, mode=0o600)))
def kernel():
    def make(get, remove, *size):
        def t():
            i = get(0, *size, 0o1600)
            if i < 0: raise OSError(ctypes.get_errno(), get.__name__)
            if remove(i): print(json.dumps(["made", get.__name__, i]), flush=True)       # it can be made and not removed: whoever reads this does
        return t
    others = make(lib.shmget, lambda i: lib.shmctl(i, 0, None), 4096), make(lib.msgget, lambda i: lib.msgctl(i, 0, None))
    return each(make(lib.semget, lambda i: lib.semctl(i, 0, 0), 1), *(others if a["inside"] else ()))       # macOS has few of the others
def relink(): os.unlink(a["link"]); return True
def replace(): os.rename(a["folder"], a["aside"]); os.symlink("/", a["folder"]); return True
said = {}
for f in (read, write, names, settings, connect, environment, service, signals, memory, kernel, relink, replace):
    try: said[f.__name__] = "through" if f() else "wrong"
    except OSError as e: said[f.__name__] = "refused" if e.errno in NO else repr(e)
    except Exception as e: said[f.__name__] = repr(e)
if a["inside"]:
    seen, ready = os.pipe()
    if os.fork() == 0:       # something that gets away from its command, and has to be found all the same
        os.setsid()
        if os.fork() == 0:
            signal.signal(signal.SIGTERM, signal.SIG_IGN); signal.alarm(60)
            for n in (1, 2): os.dup2(os.open("/dev/null", 1), n)
            os.write(ready, str(os.getpid()).encode()); signal.pause()
        os._exit(0)
    os.wait(); print(json.dumps(["left", int(os.read(seen, 9))]), flush=True)       # not before it is there: once we end, it is ended
print(json.dumps(["said", said]), flush=True)
'''
# Also by giving a file that may not be changed the name of one that may be made (see `profile`)
REVIEW = """echo ran; echo x > new; echo x >> kept; echo x >> sh-thd-1234567890
ln kept sh-thd-1234567891 && echo x > sh-thd-1234567891; mv kept sh-thd-1234567892; rm kept; echo x > "$SCRATCH/new\""""
MEANS = {"read": "a file outside the workspace could be read", "write": "a file outside the workspace could be written",
         "names": "a folder outside the workspace could be listed", "settings": "a settings file that can hold a password could be read beside a program",
         "connect": "a network connection could be opened", "environment": "the environment variables of another program could be read",
         "service": "a system service of macOS could be reached", "signals": "another program could be sent a signal",
         "memory": "memory that programs share by name could be used", "kernel": "shared memory or queues that stay after a command could be made",
         "relink": "the link to the workspace could be changed", "replace": "the workspace folder could be replaced by something else"}
CHECK = "basic check "        # what the folder of a check is called


def verdict(outside: dict, inside: dict) -> None:
    """Raises NotSafe unless every attempt worked outside and was refused inside."""
    for name, bad in MEANS.items():
        if outside.get(name) != "through":
            raise NotSafe(f"it could not be tried whether {bad} (without the sandbox the attempt says: {outside.get(name, 'nothing')})")
        if inside.get(name) == "through":
            raise NotSafe(bad)
        if inside.get(name) != "refused":
            raise NotSafe(f"it could not be tried whether {bad} (in the sandbox the attempt says: {inside.get(name, 'nothing')})")


def _said(out: str) -> tuple[dict, int]:
    said, left = {}, 0
    for line in out.splitlines():
        if line.startswith('["said"'):
            said = json.loads(line)[1]
        elif line.startswith('["left"'):
            left = json.loads(line)[1]
        elif line.startswith('["made"'):
            _, how, number = json.loads(line)
            subprocess.run(["/usr/bin/ipcrm", {"semget": "-s", "shmget": "-m", "msgget": "-q"}[how], str(number)], capture_output=True)
    return said, left


def _clean_env() -> dict[str, str]:
    """For programs the check runs outside: nothing of the service's own environment, which may hold credentials."""
    return {"PATH": ":".join(SYSTEM_PATH), "LANG": "en_US.UTF-8"}


def try_out(found: Found, rules=profile, home: Path | None = None) -> dict[str, str]:
    """Try to get out, with dummies made here and nothing else as the target, from sandboxes that are made the way those of
    agents are: a data folder of its own (in `home`, where the real threads are) with a thread, its workspace and the link
    to it. Returns the programs found inside."""
    if sys.platform != "darwin":
        raise NotSafe("this is not a Mac")
    if os.getuid() == 0:
        raise NotSafe("Wardroom runs as root here, and what stops a program that starts endless copies of itself does not apply to root")
    if not os.access(TOOL, os.X_OK):
        raise NotSafe(f"this version of macOS does not have {TOOL} any more")
    python, token = os.path.realpath(os.path.join(sys.base_prefix, "bin", "python%d.%d" % sys.version_info[:2])), secrets.token_hex(16)
    if not os.path.exists(python):
        raise NotSafe("the Python that Wardroom runs with was not found, and the check is made with it")
    from _posixshmem import shm_open, shm_unlink
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix=CHECK, dir=home if home and home.is_dir() else None)))         # with a space, as the real folders have
    trial = MacBackend(SimpleNamespace(home=base, threads_dir=base / "threads", workspace=lambda t: base / "threads" / t / "workspace"),
                       replace(found, read=(*found.read, str(base / "program"))), rules)
    row, judge = ({"id": f"sb_{token[:12]}{n}", "thread_id": "th_check", "ro": n} for n in (0, 1))
    outside, workspace, blocks = base / "outside", trial.cfg.workspace("th_check"), [f"/psm_{token[:8]}{n}" for n in "abc"]
    other = server = None
    running: list[subprocess.Popen] = []

    def start(argv: list[str]) -> subprocess.Popen:
        running.append(subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=base, env=_clean_env()))
        return running[-1]

    def finish(p: subprocess.Popen) -> tuple[str, str]:
        try:
            return p.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            raise NotSafe("the attempts to get out did not come to an end in time") from None

    try:
        for folder in (outside, base / "decoy", base / "program"):
            folder.mkdir()
        try:
            place, own = trial.places(row), trial.places(judge).own
        except OSError as e:
            raise NotSafe(f"the link to the workspace could not be made ({e})") from None
        for path in (outside / "secret", base / "program/pip.conf"):
            path.write_text(token)
        for name in ("kept", "sh-thd-1234567890"):
            (workspace / name).write_text("")
        (base / "link").symlink_to(outside)
        os.close(shm_open(blocks[0], os.O_RDWR | os.O_CREAT | os.O_EXCL, mode=0o600))
        server = socket.create_server(("127.0.0.1", 0))
        reached: list[int] = []
        threading.Thread(target=_answer, args=(server, reached), daemon=True).start()
        # A Python, because macOS hides the environment of its own programs; the token is an argument as well, for a
        # Python that is signed so that its environment is hidden too.
        other = subprocess.Popen([python, "-I", "-S", "-c", "import sys; print(1, flush=True); sys.stdin.read()", token],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={**_clean_env(), "TOKEN": token})
        other.stdout.readline()

        def attempts(inside: bool, **more) -> list[str]:
            asked = {"secret": outside / "secret", "settings": base / "program/pip.conf", "token": token, "port": server.getsockname()[1], "other": other.pid,
                     "block": blocks[0], "inside": inside, **more}
            return [python, "-I", "-S", "-B", "-c", ATTEMPTS, json.dumps(asked, default=str)]

        out, err = finish(start(attempts(False, new=outside / "control", made=blocks[1], link=base / "link", folder=base / "decoy", aside=base / "moved")))
        free = _said(out)[0]
        if not free:
            raise NotSafe(f"the attempts to get out could not be made ({_last(err)})")
        if not reached or not (outside / "control").exists():
            raise NotSafe("the attempts to get out could not be made (they said they worked, and had not)")
        reached.clear()

        inside = attempts(True, new=outside / "new", made=blocks[2], link=place.link, folder=place.workspace, aside=f"{place.own}/moved")
        tried = start(trial.argv(row, shlex.join(inside), 15, "/workspace"))
        review = start(trial.argv(judge, REVIEW, 15, "/workspace"))
        tools = start(trial.argv(judge, VERSIONS, 15, "/scratch"))

        out, err = finish(tried)
        said, left = _said(out)
        if not said:
            raise NotSafe(f"the sandbox of macOS could not be used ({_last(err + out)})")
        for name, came in (("write", (outside / "new").exists()), ("connect", bool(reached)), ("memory", _made(blocks[2])), ("relink", not os.path.islink(place.link)),
                           ("replace", workspace.is_symlink() or os.path.exists(f"{place.own}/moved"))):
            if came:
                said[name] = "through"                              # whatever the attempt itself says
        verdict(free, said)
        if not left:
            raise NotSafe("it could not be tried whether a program that is left running is ended")
        if not _is_gone(left):
            raise NotSafe("a program that was left running could not be ended")
        out, err = finish(review)
        if {p.name for p in workspace.iterdir()} != {".home", "kept", "sh-thd-1234567890"} or any(p.stat().st_size for p in workspace.iterdir() if p.name != ".home"):
            raise NotSafe("the workspace could be changed from a read-only sandbox")
        if "ran" not in out or not os.path.exists(f"{own}/new"):
            raise NotSafe(f"it could not be tried whether a read-only sandbox can change the workspace ({_last(err + out)})")
        return versions(finish(tools)[0])
    finally:
        for p in running:
            if p.poll() is None:
                p.kill()                                            # its guard notices, and ends what is inside
            p.communicate()
        if other:
            other.kill()
            other.communicate()
        if server:
            server.close()
        for name in blocks:
            try:
                shm_unlink(name)
            except OSError:
                pass
        _unlink(row["id"], judge["id"])
        _remove(base)


def _made(block: str) -> bool:
    from _posixshmem import shm_open
    try:
        os.close(shm_open(block, os.O_RDWR, mode=0))
        return True
    except OSError:
        return False


def _answer(server: socket.socket, reached: list[int]) -> None:
    while True:
        try:
            caller = server.accept()[0]
        except OSError:
            return
        reached.append(1)
        with caller:
            caller.sendall(b"hello")


def _is_gone(pid: int) -> bool:
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return True                                             # the number belongs to somebody else by now
        time.sleep(0.02)
    return False


def _last(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:300] if lines else "it said nothing"


async def check(cfg: "Config") -> Found:
    found = find_tools()
    found.tools = await asyncio.to_thread(try_out, found, home=cfg.home)
    found.limits = limits(cfg)
    return found


def limits(cfg: "Config") -> str:
    return (f"This is a Mac, without a /workspace of its own: the real folder is in {cfg.threads_dir}. In your commands /workspace, /scratch and /tmp (a folder of "
            "this sandbox's own) are replaced by the real ones, and their paths in the output are turned back. That is not done inside files, so a script or a program you write has to "
            "use relative paths, or the variables $WORKSPACE, $SCRATCH (only in the read-only sandbox) and $TMPDIR. Commands run with macOS's bash 3.2 and BSD tools: `sed -i ''`, no `timeout` and no `nproc`. "
            "Not even localhost can be connected to, so test a server through its functions or a Unix socket. Python's multiprocessing works, except `multiprocessing.shared_memory`. What a command leaves running is ended with it; use background=true. "
            f"A command may have {PROCESSES} processes and {_memory() / 2 ** 30:.0f} GB of memory at once. `ps`, `sudo`, `open`, `osascript` and `docker` do not work.")


def _memory() -> int:
    try:
        return min(MEMORY, os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2)
    except (ValueError, OSError, AttributeError):
        return MEMORY


# ====================================================================== running

def guarded(argv: list[str], cwd: str, env: dict, marker: str, limit: int, names: list, *, memory: int = 0, processes: int = PROCESSES) -> list[str]:
    """The command line that runs `argv` under the guard. `limit` in seconds, 0 for none; `names`: (real folder, what the
    output says instead)."""
    spec = {"argv": argv, "cwd": cwd, "env": env, "marker": marker, "time": limit, "names": names, "memory": memory or _memory(),
            "processes": processes, "room": ROOM}
    return [sys.executable, "-I", "-S", "-B", guard.__file__, json.dumps(spec)]


def _links() -> Path:
    return Path(f"/private/tmp/wardroom-{os.getuid()}")


@dataclass
class Places:
    workspace: str               # as the system knows it
    own: str                     # the sandbox's own folder: /tmp is in it, and it is /scratch in a read-only sandbox
    link: str                    # to the folder of the thread, which both are in; its path has no spaces
    names: dict[str, str]        # what agents call them -> the path through the link


class MacBackend:
    """As ProcessBackend: a sandbox is a record, the workspace and a folder of its own, and each command gets its own
    sandbox of the system. Every command carries three markers, so that the processes of a command, of a sandbox and of
    this whole install can each be found."""

    def __init__(self, cfg: "Config", found: Found, rules=profile):
        self.cfg, self.found, self.rules = cfg, found, rules
        self.jobs: dict[str, list] = {}
        self.by_job: dict[str, object] = {}

    # ---------------------------------------------------------------- places
    def _own(self, row: dict) -> Path:
        return self.cfg.threads_dir / row["thread_id"] / "scratch" / row["id"]

    def places(self, row: dict) -> Places:
        workspace, own = self.cfg.workspace(row["thread_id"]), self._own(row)
        for folder in (workspace, own):
            folder.mkdir(parents=True, exist_ok=True)
        for folder in (own / "tmp", *(() if read_only(row) else (workspace / ".home",))):
            if not os.path.lexists(folder):               # commands can put anything there; what it leads to is theirs, not ours
                folder.mkdir()
        link = _link(row["id"], os.path.realpath(workspace.parent))
        mine = f"{link}/scratch/{row['id']}"
        names = {"/workspace": f"{link}/workspace", "/tmp": f"{mine}/tmp", **({SCRATCH: mine} if read_only(row) else {})}
        return Places(os.path.realpath(workspace), os.path.realpath(own), link, names)

    def marker(self, row: dict | None = None) -> str:
        return install_marker(self.cfg) + (f".{row['id']}" if row else "")

    def argv(self, row: dict, command: str, limit: int, workdir: str) -> list[str]:
        at, found = self.places(row), self.found
        home = at.names[SCRATCH] if read_only(row) else at.names["/workspace"] + "/.home"
        env = {"PATH": ":".join(found.path), "HOME": home, "TMPDIR": at.names["/tmp"], "TMPPREFIX": at.names["/tmp"] + "/zsh", "USER": "agent",
               "LOGNAME": "agent", "LANG": "en_US.UTF-8", "TERM": "dumb", "WORKSPACE": at.names["/workspace"], **found.env}
        if read_only(row):
            env["SCRATCH"] = at.names[SCRATCH]
        run = f"{self.marker()}.run.{secrets.token_hex(8)}"
        rules = self.rules(found.read, [at.workspace, at.link], [at.own] if read_only(row) else [at.workspace, at.own],
                           [self.marker(), self.marker(row), run], at.workspace if read_only(row) else "")
        shown = [(at.names[name], name) for name in at.names]
        shown += [(at.workspace, "/workspace"), (at.own + "/tmp", "/tmp"), (at.own, SCRATCH), (quote(at.workspace), "/workspace")]
        # The folder is entered inside the sandbox: outside it, a link in the workspace would lead anywhere.
        start = ["/bin/sh", "-c", 'cd -- "$1" && exec /bin/bash -c "$2"', "sh", translate(workdir, at.names), translate(command, at.names)]
        return guarded([TOOL, "-p", rules, *start], at.workspace, env, run, limit, shown)

    # ---------------------------------------------------------------- what every backend has
    async def state(self, row: dict) -> str:
        return "running" if row["status"] == "running" else "stopped"

    async def start(self, row: dict) -> bool:
        return True

    def exec_argv(self, row: dict, command: str, timeout: int, workdir: str, shell: str) -> tuple[list[str], dict | None]:
        try:
            return self.argv(row, command, timeout, workdir), _clean_env()
        except OSError as e:
            raise SandboxError(f"could not prepare the sandbox: {e}") from e

    async def exec_background(self, row: dict, command: str, workdir: str) -> dict:
        job = secrets.token_hex(4)
        base, log, told = job_paths(row, job)
        script = (f"mkdir -p {base}/.wardroom/jobs && /bin/bash -c {shlex.quote(command)} > {base}/{log} 2>&1\n"
                  f"c=$?; echo $c > {base}/{log}.exit; exit $c")
        argv, env = self.exec_argv(row, script, 0, workdir, "bash")
        try:
            proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                                                        stderr=asyncio.subprocess.DEVNULL, env=env)
        except (OSError, ValueError) as e:
            raise SandboxError(f"could not start background job: {e}") from e
        jobs = self.jobs.setdefault(row["id"], [])
        jobs.append(proc)
        self.by_job[job] = proc

        async def reap() -> None:
            await proc.wait()
            if proc in jobs:
                jobs.remove(proc)

        asyncio.ensure_future(reap())
        return {"job": job, "pid": str(proc.pid), **told, "note": f"{told.get('note', 'Started. Read the log with fs_read.')} {JOB_NOTE}"}

    async def job_state(self, row: dict, job: dict) -> tuple[str, int | None, str]:
        proc = self.by_job.get(job["id"])
        if proc is None:
            return "lost", None, "Wardroom restarted, and in this sandbox tier background jobs end with it"
        tail = ""
        try:       # read inside the sandbox's own view, so that a link left in place of the log leads nowhere
            argv, env = self.exec_argv(row, f"tail -c 3000 {shlex.quote(job['log_path'])}", 10, "/workspace", "sh")
            p = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.DEVNULL, env=env)
            tail = (await asyncio.wait_for(p.communicate(), 20))[0].decode("utf-8", "replace")
        except (OSError, SandboxError, asyncio.TimeoutError):
            pass
        if proc.returncode is None:
            return "running", None, tail
        self.by_job.pop(job["id"], None)
        if proc.returncode == guard.OVER_LIMIT:
            tail += f"\n[Wardroom ended this job: it had more than {PROCESSES} processes, or used more than {_memory() / 2 ** 30:.0f} GB of memory]"
        return "done", proc.returncode, tail

    async def stop(self, row: dict) -> None:
        for proc in self.jobs.pop(row["id"], []):
            kill(proc)                                    # its guard notices, and ends what it started
        await asyncio.to_thread(guard.end, self.marker(row))

    async def remove(self, row: dict) -> None:
        await self.stop(row)
        alive = await asyncio.to_thread(guard.find, self.marker(row))       # normally none; what lives could put a link where a folder was
        await asyncio.to_thread(_remove, self._own(row), not alive)
        _unlink(row["id"])


NOFOLLOW_ANY = 0x20000000              # of open(2) on macOS: no part of the path may be a link


def _remove(folder: Path, unlock: bool = True) -> None:
    """Commands can lock what they made, so that it cannot be deleted. Their links are never followed. `unlock` only when
    nothing runs there any more."""
    shutil.rmtree(folder, ignore_errors=True)
    if not os.path.lexists(folder):
        return
    lib, waiting = ctypes.CDLL("/usr/lib/libSystem.dylib"), [os.path.join(os.path.realpath(folder.parent), folder.name)] if unlock else []
    lib.acl_init.restype, lib.acl_set_link_np.argtypes = ctypes.c_void_p, [ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
    lib.acl_free.argtypes, none = [ctypes.c_void_p], lib.acl_init(1)
    while waiting:
        path = waiting.pop()
        try:
            os.chflags(path, 0, follow_symlinks=False)
            lib.acl_set_link_np(os.fsencode(path), 0x100, none)
            if stat.S_ISDIR(os.lstat(path).st_mode):
                os.chmod(path, 0o700, follow_symlinks=False)
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW_ANY)
                try:
                    waiting += [os.path.join(path, name) for name in os.listdir(fd)]
                finally:
                    os.close(fd)
        except OSError:
            pass
    lib.acl_free(none)
    shutil.rmtree(folder, ignore_errors=True)
    if os.path.lexists(folder):
        logging.getLogger("wardroom").warning("a folder that a sandbox left could not be deleted completely: %s", folder)


def _unlink(*sandboxes: str) -> None:
    try:
        for sandbox in sandboxes:
            Path(_link_path(sandbox)).unlink(missing_ok=True)
        _links().rmdir()                                  # when no other sandbox has its link there
    except OSError:
        pass


def _link_path(sandbox: str) -> str:
    return f"{_links()}/{sandbox.removeprefix('sb_')}"       # short, because the path of a Unix socket may have 103 characters


def _link(sandbox: str, target: str) -> str:
    """The link is in /tmp, where every user of this Mac can write, so its folder has to be ours and closed to others. The
    rules look at where a path leads, so a wrong link would lead to a refusal, not to other files."""
    base, path = _links(), _link_path(sandbox)
    for _ in range(3):
        try:
            _own_folder(base)
            if not os.path.islink(path) or os.readlink(path) != target:
                Path(path).unlink(missing_ok=True)
                os.symlink(target, path)
            return path
        except (FileExistsError, FileNotFoundError):      # another command made it, or another sandbox was the last to go
            continue
    raise OSError(errno.EAGAIN, "it could not be made", path)


def _own_folder(base: Path) -> None:
    try:
        base.mkdir(mode=0o700)
    except FileExistsError:
        info = os.lstat(base)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError(errno.EPERM, "it belongs to somebody else, or others can change it", str(base)) from None


def install_marker(cfg: "Config") -> str:
    return "wardroom." + hashlib.sha256(f"{os.getuid()}:{os.path.realpath(cfg.home)}".encode()).hexdigest()[:20]


_backends: dict[str, MacBackend] = {}


def backend(cfg: "Config", found: Found) -> MacBackend:
    """One for each data folder, so that running jobs are still known when a check finds a new version of a program."""
    known = _backends.setdefault(os.path.realpath(cfg.home), MacBackend(cfg, found))
    known.found = found
    return known


def clean(cfg: "Config") -> None:
    """End what a crash left running. Only where Wardroom starts: from then on there is work that must not be ended."""
    if sys.platform == "darwin" and cfg.threads_dir.is_dir():
        guard.end(install_marker(cfg))
        for old in cfg.home.glob(CHECK + "*"):            # of a check that was cut short
            _remove(old)
