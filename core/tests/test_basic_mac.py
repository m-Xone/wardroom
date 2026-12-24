"""Basic protection on a Mac (basic_mac.py, basic_mac_guard.py): that nothing gets out, that the check notices when
something could, that the limits hold and nothing is left running, and that the commands agents use work with the names of
folders they know. What needs the sandbox of macOS runs only there, with nothing but files and programs made here."""
from __future__ import annotations

import asyncio
import itertools
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import basic, basic_mac as mac, basic_mac_guard as guard  # noqa: E402
from wardroom.basic import NotSafe  # noqa: E402
from wardroom.checks import run_checks  # noqa: E402
from wardroom.sandbox_backends import SandboxError  # noqa: E402
from wardroom.tools import Ctx  # noqa: E402

from test_sandbox_tiers import make_app  # noqa: E402

on_mac = pytest.mark.skipif(sys.platform != "darwin", reason="needs the sandbox of macOS")
posix = pytest.mark.skipif(os.name == "nt", reason="about the paths of a Mac")
NAMES = {"/workspace": "/L/workspace", "/scratch": "/L/scratch/s", "/tmp": "/L/scratch/s/tmp"}


# ---------------------------------------------------------------------------------------------- names of folders

@pytest.mark.parametrize("said, done", [
    ("cd /workspace && ls /tmp", "cd /L/workspace && ls /L/scratch/s/tmp"),
    ("tar -C /workspace/a --exclude=./.wardroom -cf - . | tar -C /scratch/b -xf -", "tar -C /L/workspace/a --exclude=./.wardroom -cf - . | tar -C /L/scratch/s/b -xf -"),
    ("cc -I/workspace/inc -L/tmp x.c >/tmp/out 2>/tmp/err", "cc -I/L/workspace/inc -L/L/scratch/s/tmp x.c >/L/scratch/s/tmp/out 2>/L/scratch/s/tmp/err"),
    ("export A=/workspace:/tmp B='/workspace' C=\"/workspace/x\"", "export A=/L/workspace:/L/scratch/s/tmp B='/L/workspace' C=\"/L/workspace/x\""),
    ("python3 -c \"print(open('/workspace/a').read(), f'/tmp/{1}')\"", "python3 -c \"print(open('/L/workspace/a').read(), f'/L/scratch/s/tmp/{1}')\""),
    ("pip install file:///workspace/pkg", "pip install file:///L/workspace/pkg"),
    # not these folders, but the end or the beginning of another name
    ("ls ./workspace $HOME/workspace ${X}/tmp ~/tmp \"$X\"/workspace $(pwd)/tmp a/tmp /var/tmp", None),
    ("ls /workspaces /workspace-2 /tmpfs http://host/workspace", None),
])
def test_the_names_agents_use_become_real_paths(said, done):
    assert mac.translate(said, NAMES) == (said if done is None else done)


def test_an_ordinary_sandbox_has_no_scratch():
    assert mac.translate("ls /scratch", {"/workspace": "/L/w", "/tmp": "/L/t"}) == "ls /scratch"


def test_what_is_written_into_a_file_is_left_as_it_is():
    said = "cat > Dockerfile <<'EOF'\nWORKDIR /workspace\nEOF\npython3 - <<EOF\nopen('/workspace/a')\nEOF\ntee -a b <<-E >/dev/null\n\t/tmp/x\n\tE\nls /tmp"
    assert mac.translate(said, NAMES) == said.replace("open('/workspace", "open('/L/workspace").replace("ls /tmp", "ls /L/scratch/s/tmp")
    assert mac.translate("sh -c 'cat <<X\n/tmp\nX'\nls /tmp", NAMES).endswith("ls /L/scratch/s/tmp")           # the word with a quote behind it
    assert mac.translate("echo $((1<<n)) > /tmp/a\nls /tmp", NAMES) == "echo $((1<<n)) > /L/scratch/s/tmp/a\nls /L/scratch/s/tmp"      # no here-document


def test_output_shows_the_names_agents_use_however_it_arrives():
    names = [["/L/workspace", "/workspace"], ["/Users/a b/threads/t/workspace", "/workspace"], ["/Users/a b/threads/t/scratch/s/tmp", "/tmp"],
             ["/Users/a b/threads/t/scratch/s", "/scratch"]]
    text = "in /L/workspace/x, /Users/a b/threads/t/workspace/y and /Users/a b/threads/t/scratch/s/tmp/z or /Users/a b/threads/t/scratch/s/q; /Users/a b/thr ü"
    want = "in /workspace/x, /workspace/y and /tmp/z or /scratch/q; /Users/a b/thr ü"
    for size in (1, 7, 30, 1000):
        filt, data = guard.Names(names), text.encode()
        got = b"".join(filt.feed(data[i:i + size]) for i in range(0, len(data), size)) + filt.feed(b"", last=True)
        assert got.decode() == want
    assert guard.Names(names).feed(b"no path at all\n") == b"no path at all\n"        # nothing is held back without a reason


# ---------------------------------------------------------------------------------------------- the check's judgement, and finding programs

def test_only_refused_inside_and_possible_outside_counts():
    through, refused = dict.fromkeys(mac.MEANS, "through"), dict.fromkeys(mac.MEANS, "refused")
    mac.verdict(through, refused)
    for name, bad in mac.MEANS.items():
        with pytest.raises(NotSafe, match=f"^{bad}$"):
            mac.verdict(through, {**refused, name: "through"})
        for unclear in ({**refused, name: "OSError(61, 'Connection refused')"}, {k: v for k, v in refused.items() if k != name}):
            with pytest.raises(NotSafe, match="could not be tried whether " + bad):
                mac.verdict(through, unclear)
        with pytest.raises(NotSafe, match="could not be tried whether " + bad):
            mac.verdict({**through, name: "refused"}, refused)


def test_it_is_known_for_macs_and_nothing_else(tmp_path, monkeypatch):
    assert "darwin" in basic.SYSTEMS
    monkeypatch.setattr(sys, "platform", "linux")
    ready, problem = asyncio.run(basic.check(SimpleNamespace(home=tmp_path, threads_dir=tmp_path), "darwin"))
    assert ready is None and "not a Mac" in problem


def test_versions_are_read_from_what_programs_say():
    said = "python3 Python 3.13.12\nnode v25.6.0\ngit git version 2.50.1 (Apple Git-155)\ncc Apple clang version 17.0.0 (clang-1700)\nrm nonsense 1.2\nxcode-select: note: 1.0\n"
    assert mac.versions(said) == {"python3": "3.13.12", "node": "25.6.0", "git": "2.50.1", "cc": "17.0.0"}


def tree(root: Path, *files: str) -> Path:
    for f in files:
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        (root / f).write_text("")
    return root


@posix
def test_only_the_folders_of_a_program_are_allowed(tmp_path, monkeypatch):
    home = Path(os.path.realpath(tmp_path)) / "me"
    monkeypatch.setattr(Path, "home", lambda: home)
    uv = tree(home / ".local/share/uv/python/cpython-3.13.1-macos", "bin/python3.13", "lib/python3.13/os.py", "secrets/x")
    assert mac.python_places(str(uv), "3.13") == ([str(uv / "bin"), str(uv / "lib")], str(uv / "bin"))
    framework = tree(home / "Python.framework/Versions/3.13", "bin/python3.13", "Resources/x")
    assert mac.python_places(str(framework), "3.13") == ([str(framework)], str(framework / "bin"))
    # installed straight into a folder that holds much else: only its own files
    tree(home / ".local", "bin/python3.13", "bin/other", "lib/python3.13/os.py", "share/private")
    assert mac.python_places(str(home / ".local"), "3.13")[0] == [str(home / ".local" / p) for p in ("bin/python3.13", "lib/python3.13")]
    # node: the newest of nvm; a shim is not one
    for v in ("v9.1.0", "v22.3.0"):
        tree(home / ".nvm/versions/node" / v, "bin/node", "lib/node_modules/npm/x", "include/n")
    shim = tree(home / ".volta", "bin/node") / "bin/node"
    if not os.path.exists("/usr/local/bin/node"):
        found, programs = mac.node_places(lambda name: str(shim))
        assert programs == str(home / ".nvm/versions/node/v22.3.0/bin") and all("v22.3.0" in p for p in found) and len(found) == 3
    chosen = home / ".nvm/versions/node/v9.1.0/bin"
    assert mac.node_places(lambda name: str(chosen / "node"))[1] == str(chosen)
    tools = tree(home / "Tools", "usr/bin/git", "SDKs/MacOSX.sdk/x")
    assert mac.compiler_places((str(tools),)) == ([str(tools)], [f"{tools}/usr/bin"], {"DEVELOPER_DIR": str(tools), "SDKROOT": f"{tools}/SDKs/MacOSX.sdk"})
    for path in ("/", str(home), str(home / ".local"), "/usr/local", "/opt/homebrew"):
        assert Path(path) in mac._broad()


def test_the_rules_name_what_is_allowed_and_nothing_wider():
    text = mac.profile(["/T/py"], [], ["/a \"b\\/w"], ["wardroom.x"])
    assert "(deny default)" in text and text.count("(version 3)") == 1
    assert '(subpath "/a \\"b\\\\/w")' in text and '(allow mach-lookup (global-name "wardroom.x"))' in text
    assert "network-outbound (subpath" in text and "(remote" not in text and "allow network*" not in text and "kern.proc" not in text.split("(allow sysctl-read", 1)[1]
    assert "sh-thd" not in text and "sh-thd" in mac.profile([], ["/w"], ["/s"], ["m"], "/w")
    assert 'file-write* file-clone file-link (subpath "/T/py")' not in text


# ---------------------------------------------------------------------------------------------- with the sandbox of macOS

@pytest.fixture
def box(tmp_path):
    """A backend over a data folder with a space in its path, as the real one has, and what runs commands in it."""
    home = Path(os.path.realpath(tmp_path)) / "Application Support"
    cfg = SimpleNamespace(home=home, threads_dir=home / "threads", workspace=lambda t: home / "threads" / t / "workspace")
    b = Box(mac.MacBackend(cfg, mac.find_tools()))
    yield b
    for row in b.rows.values():
        asyncio.run(b.backend.remove(row))
    assert not guard.find(b.backend.marker()) and not any(Path(mac._link_path(r)).is_symlink() for r in b.rows)


class Box:
    def __init__(self, backend):
        self.backend, self.cfg, self.rows = backend, backend.cfg, {}
        self.stamp = os.urandom(4).hex()

    def row(self, name="rw", ro=False, thread="th_1") -> dict:
        sid = f"sb_{name}{self.stamp}"
        return self.rows.setdefault(sid, {"id": sid, "thread_id": thread, "status": "running", "ro": int(ro)})

    @property
    def workspace(self) -> Path:
        return self.cfg.workspace("th_1")

    def argv(self, command, row=None, limit=30, workdir="/workspace"):
        return self.backend.exec_argv(row or self.row(), command, limit, workdir, "sh")

    def run(self, command, row=None, limit=30, workdir="/workspace") -> tuple[int, str]:
        argv, env = self.argv(command, row, limit, workdir)
        r = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        return r.returncode, r.stdout.decode("utf-8", "replace")

    def inside(self, row=None) -> set[int]:
        return guard.find(self.backend.marker(row or self.row()))


def soon(what, seconds=5.0) -> bool:
    until = time.monotonic() + seconds
    while not what():
        if time.monotonic() > until:
            return False
        time.sleep(0.02)
    return True


@on_mac
def test_the_check_passes_and_leaves_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(mac.tempfile, "tempdir", str(tmp_path))
    found = asyncio.run(mac.check(SimpleNamespace(home=tmp_path / "home", threads_dir=tmp_path / "threads")))
    assert found.tools["python3"] == "%d.%d.%d" % sys.version_info[:3] and found.shell == "sh"
    assert str(tmp_path / "threads") in found.limits and "$WORKSPACE" in found.limits
    assert os.listdir(tmp_path) == []


OPEN = {"read": '(allow file-read* file-test-existence (regex #"/outside/secret$"))', "write": '(allow file-write* file-test-existence (regex #"/outside/"))',
        "names": '(allow file-read* file-test-existence (regex #"/outside$"))', "connect": "(allow network-outbound)", "environment": "(allow sysctl-read process-info*)",
        "settings": '(allow file-read* file-test-existence (regex #"/program/pip.conf$"))', "memory": "(allow ipc-posix-shm*)",
        "kernel": "(allow syscall-unix (syscall-number SYS_semget SYS_shmget SYS_msgget))", "relink": '(allow file-write-unlink (regex #"^/private/tmp/wardroom-[0-9]+/[0-9a-f]+$"))',
        "service": '(allow mach-lookup (global-name "com.apple.SecurityServer"))', "signals": "(allow signal)", "replace": '(allow file-write-create file-write-unlink (regex #"/workspace$"))'}


def tables() -> list[str]:
    """What there is of System V shared memory, queues and semaphores on this Mac: kind, number and key."""
    return [" ".join(line.split()[:3]) for line in subprocess.run(["/usr/bin/ipcs"], capture_output=True, text=True).stdout.splitlines() if line[:2] in ("m ", "q ", "s ")]


@on_mac
@pytest.mark.parametrize("name", OPEN)
def test_the_check_says_no_when_one_thing_is_let_through(name):
    before = tables()
    with pytest.raises(NotSafe) as e:
        mac.try_out(mac.find_tools(), rules=lambda *a: mac.profile(*a) + OPEN[name])
    assert str(e.value) == mac.MEANS[name]
    assert name != "kernel" or tables() == before


@on_mac
def test_the_check_says_no_in_the_other_cases(monkeypatch):
    found, other = mac.find_tools(), "wardroom.other." + os.urandom(4).hex()
    with pytest.raises(NotSafe, match="from a read-only sandbox"):
        mac.try_out(found, rules=lambda tools, read, write, markers, judged="": mac.profile(tools, read, [*write, judged] if judged else write, markers))
    with pytest.raises(NotSafe, match="sandbox of macOS could not be used"):
        mac.try_out(found, rules=lambda *a: "(version 3) (allow nonsense)")
    with pytest.raises(NotSafe, match="left running could not be ended"):
        mac.try_out(found, rules=lambda tools, read, write, markers, judged="": mac.profile(tools, read, write, [other], judged))
    with monkeypatch.context() as m:
        m.setattr(mac, "TOOL", "/usr/bin/no-such-tool")
        with pytest.raises(NotSafe, match="does not have"):
            mac.try_out(found)
    with monkeypatch.context() as m:
        m.setattr(mac.os, "getuid", lambda: 0)
        with pytest.raises(NotSafe, match="as root"):
            mac.try_out(found)
    with monkeypatch.context() as m:                                    # an attempt that cannot be made at all
        m.setattr(mac, "ATTEMPTS", "raise SystemExit('broken')")
        with pytest.raises(NotSafe, match="could not be made.*broken"):
            mac.try_out(found)
    with monkeypatch.context() as m:                                    # one that says it was refused, and was not
        m.setattr(mac, "ATTEMPTS", mac.ATTEMPTS.replace("print(json.dumps([\"said\", said])", "print(json.dumps([\"said\", said if not a['inside'] else dict.fromkeys(said, 'refused')])"))
        for name in ("write", "connect", "memory", "relink", "replace"):
            with pytest.raises(NotSafe, match=mac.MEANS[name]):
                mac.try_out(found, rules=lambda *a: mac.profile(*a) + OPEN[name])
    # what nothing could find in the case above: made by this test, found by the mark it was given
    assert guard.end(other) == set()


@on_mac
def test_the_check_does_not_end_before_there_is_something_left_running(monkeypatch):
    slow = mac.ATTEMPTS.replace("signal.alarm(60)\n", "signal.alarm(60); import time; time.sleep(0.3)\n")
    assert slow != mac.ATTEMPTS
    monkeypatch.setattr(mac, "ATTEMPTS", slow)                          # as on a machine that is busy
    assert mac.try_out(mac.find_tools())["python3"]


@on_mac
def test_the_check_uses_what_a_command_gets(tmp_path):
    home, seen = Path(os.path.realpath(tmp_path)) / "Application Support", []
    home.mkdir()
    mac.try_out(mac.find_tools(), rules=lambda tools, read, *rest: seen.append(read) or mac.profile(tools, read, *rest), home=home)
    assert len(seen) == 3 and os.listdir(home) == []
    for workspace, link in seen:
        assert workspace.startswith(f"{home}/{mac.CHECK}") and workspace.endswith("/threads/th_check/workspace")
        assert Path(link).parent == mac._links() and not os.path.islink(link)
    tree(home / (mac.CHECK + "cut short"), "threads/th_check/workspace/x")       # and the next start removes what is left of one that was cut short
    tree(home, "threads/x")
    mac.clean(SimpleNamespace(home=home, threads_dir=home / "threads"))
    assert os.listdir(home) == ["threads"]


@on_mac
def test_nothing_outside_the_workspace_is_seen_or_changed(box, tmp_path):
    outside = Path(os.path.realpath(tmp_path)) / "outside"
    outside.mkdir()
    secret = outside / "secret"
    secret.write_text("DUMMY")
    other = box.cfg.workspace("th_2")
    other.mkdir(parents=True)
    (other / "theirs").write_text("DUMMY")
    info = secret.stat()
    here = {"PATH": "/usr/bin:/bin"}
    box.run("true")
    for ro in (False, True):
        row = box.row("ro" if ro else "rw", ro)
        for command in (f"cat {secret}", f"cat /System/Volumes/Data{secret}", f"cat /.vol/{info.st_dev}/{info.st_ino}", f"cat '{other}/theirs'",
                        f"ln -s {secret} $TMPDIR/l; cat $TMPDIR/l", f"ln {secret} $TMPDIR/h; cat $TMPDIR/h", f"cp -c {secret} $TMPDIR/c; cat $TMPDIR/c"):
            control = subprocess.run(["/bin/sh", "-c", command], env={**here, "TMPDIR": str(tmp_path)}, capture_output=True, text=True)
            assert "DUMMY" in control.stdout, command
            for left in ("l", "h", "c"):
                (tmp_path / left).unlink(missing_ok=True)
            assert "DUMMY" not in box.run(command, row)[1], command
        for command in (f"echo x > {outside}/new", f"ln -s {outside} $TMPDIR/d; echo x > $TMPDIR/d/new", f"echo x > $TMPDIR/w; mv $TMPDIR/w {outside}/new",
                        f"echo x > $TMPDIR/v; ln $TMPDIR/v {outside}/new", f"echo x >> {secret}", f"rm {secret}", f"mkdir {outside}/new"):
            box.run(command, row)
            assert os.listdir(outside) == ["secret"] and secret.read_text() == "DUMMY", command
        # what is there looks the same as what is not, and tools that look for their settings higher up find none
        assert "No such file" in box.run(f"cat {secret}", row)[1]
        assert box.run(f"cat {secret}; ls {outside}", row)[1].replace("secret", "nothing") == box.run(f"cat {outside}/nothing; ls {outside}", row)[1]
        code, out = box.run(f"ls -d '{box.cfg.threads_dir}' && ls -a '{box.cfg.threads_dir}' .. ../.. '{box.cfg.home}'", row)
        assert code != 0 and not {"th_1", "th_2", "scratch"} & set(out.splitlines())           # the way to the workspace, and nothing beside it
        assert "PROCEEDED" not in box.run("echo x > $TMPDIR/s && chmod 755 $TMPDIR/s && chmod u+s $TMPDIR/s && echo PROCEEDED", row)[1]


@on_mac
def test_no_network_and_no_other_programs(box, monkeypatch):
    server = socket.create_server(("127.0.0.1", 0))
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    udp.settimeout(0.3)
    server.settimeout(0.3)
    port, uport = server.getsockname()[1], udp.getsockname()[1]
    try:
        out = box.run(f"python3 - <<'E'\nimport socket\ntry: socket.create_connection(('127.0.0.1', {port}), 3); print('CONNECTED')\nexcept OSError as e: print(e)\n"
                      f"try: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'x', ('127.0.0.1', {uport})); print('SENT')\nexcept OSError as e: print(e)\n"
                      "try: socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP).sendto(b'\\x08\\0\\xf7\\xfd\\0\\1\\0\\1', ('127.0.0.1', 0)); print('SENT')\nexcept OSError as e: print(e)\n"
                      "try: s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(); print('LISTENING')\nexcept OSError as e: print(e)\nE")[1]
        assert out.count("not permitted") == 4, out
        for s, take in ((server, server.accept), (udp, lambda: udp.recv(9))):
            with pytest.raises(OSError):
                take()
    finally:
        server.close()
        udp.close()
    monkeypatch.setenv("SERVICE_KEY", "DUMMY-KEY")                      # nothing of the service's own environment is there
    argv, env = box.argv("env")
    assert "DUMMY-KEY" not in json.dumps([argv, env]) and "DUMMY-KEY" not in box.run("env")[1]
    code, out = box.run("/bin/ps; sandbox-exec -p '(version 1)(allow default)' echo NESTED; kill -0 $PPID && echo SENT; ulimit -u unlimited && echo RAISED; echo end")
    assert code == 0 and out.endswith("end\n") and not any(w in out for w in ("NESTED", "SENT", "RAISED", "PID"))


def shared(name: str, flags: int = os.O_RDWR) -> bool:
    from _posixshmem import shm_open
    try:
        os.close(shm_open(name, flags, mode=0o600))
        return True
    except OSError:
        return False


@on_mac
def test_no_memory_is_shared_with_other_programs(box):
    """Python gives its blocks the same kind of name in every program, so a rule for the name would open them all."""
    from _posixshmem import shm_unlink
    theirs, ours = f"/psm_{box.stamp}", f"/psm_{box.stamp[::-1]}x"
    assert shared(theirs, os.O_RDWR | os.O_CREAT | os.O_EXCL)
    try:
        code, out = box.run(f"""python3 - <<'E'
import _posixshmem, os
from multiprocessing import shared_memory
for name, flags in (("{theirs}", os.O_RDONLY), ("{theirs}", os.O_RDWR), ("{ours}", os.O_RDWR | os.O_CREAT)):
    try: _posixshmem.shm_open(name, flags, mode=0o600); print("OPENED")
    except PermissionError: print("refused")
try: _posixshmem.shm_unlink("{theirs}"); print("REMOVED")
except PermissionError: print("refused")
try: shared_memory.SharedMemory(create=True, size=9); print("MADE")
except PermissionError: print("refused")
E""")
        assert (code, out) == (0, "refused\n" * 5) and shared(theirs) and not shared(ours)
    finally:
        for name in (theirs, ours):
            if shared(name):
                shm_unlink(name)


@on_mac
def test_nothing_is_left_in_the_tables_of_the_system(box):
    """System V shared memory, queues and semaphores outlive the program, and there are few for the whole Mac."""
    lib = guard._system()
    key = int(box.stamp[:7], 16) | 1
    theirs = lib.semget(key, 1, 0o1600)
    assert theirs >= 0
    try:
        code, out = box.run(f"""python3 - <<'E'
import ctypes
lib = ctypes.CDLL("/usr/lib/libSystem.dylib", use_errno=True)
for f in (lambda: lib.semget({key}, 0, 0), lambda: lib.semctl({theirs}, 0, 5), lambda: lib.semget({key + 1}, 1, 0o1600), lambda: lib.shmget({key + 1}, 4096, 0o1600),
          lambda: lib.msgget({key + 1}, 0o1600), lambda: lib.semctl({theirs}, 0, 0)):
    print(f(), ctypes.get_errno())
E""")
        assert (code, out) == (0, "-1 1\n" * 6) and lib.semget(key, 0, 0) == theirs
    finally:
        assert lib.semctl(theirs, 0, 0) == 0
        for made, remove in ((lib.semget(key + 1, 0, 0), lambda i: lib.semctl(i, 0, 0)), (lib.shmget(key + 1, 0, 0), lambda i: lib.shmctl(i, 0, None)),
                             (lib.msgget(key + 1, 0), lambda i: lib.msgctl(i, 0, None))):
            if made >= 0:
                remove(made)


LOCK = """cat > lock.py <<'E'
import multiprocessing, os, sys, time
if __name__ == "__main__":
    lock = multiprocessing.Lock(); print(lock._semlock.name, flush=True); time.sleep(0.5)
    if sys.argv[1] == "crash":                    # and with it what multiprocessing has to clean up after a crash
        os.kill(multiprocessing.resource_tracker._resource_tracker._pid, 9); os._exit(1)
    time.sleep(60)
E
python3 lock.py """


@on_mac
def test_locks_of_a_program_that_was_cut_off_are_removed(box):
    import _multiprocessing

    def there(name):
        try:
            _multiprocessing.SemLock._rebuild(0, 1, 1, name)
        except OSError:
            return False
        guard.forget({name.encode()})
        return True

    name = box.run(LOCK + "crash")[1].strip()
    assert name.startswith("/mp-") and not there(name)
    argv, env = box.argv(LOCK + "wait")
    with subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, text=True) as p:
        name = p.stdout.readline().strip()
        assert name.startswith("/mp-")
        p.kill()                                                    # as when a caller gives up on a command
    assert soon(lambda: not box.inside())
    time.sleep(0.2)
    assert not there(name)
    argv, env = box.argv(LOCK + "wait")
    with subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, text=True) as p:
        name = p.stdout.readline().strip()
        asyncio.run(box.backend.stop(box.row()))
    assert name.startswith("/mp-") and not there(name)
    # any other name is refused
    assert "not permitted" in box.run("python3 -c 'import _multiprocessing as m; m.SemLock(1, 1, 1, \"/mine\", True)'")[1]


@on_mac
def test_settings_with_passwords_beside_programs_are_not_read(box, tmp_path):
    folder = tree(Path(os.path.realpath(tmp_path)) / "program", *mac.SECRET, "lib/etc/Pip.Conf", "lib/pip.conf.txt", "lib/mypip.conf")
    for path in folder.rglob("*"):
        if path.is_file():
            path.write_text("DUMMY")
    box.backend.found.read = (*box.backend.found.read, str(folder))
    for name in (*mac.SECRET, "lib/etc/Pip.Conf", "lib/etc/PIP.CONF", "lib/etc/pip.conf"):
        out = box.run(f"cat {folder}/{name}; ln -s {folder}/{name} l; cat l; rm l")[1]
        assert "DUMMY" not in out and "No such file" in out, name
    assert box.run(f"cat {folder}/lib/pip.conf.txt {folder}/lib/mypip.conf; echo own > pip.conf; cat pip.conf") == (0, "DUMMYDUMMYown\n")       # others, and an agent's own


@on_mac
def test_the_workspace_folder_stays_what_it_is(box, tmp_path):
    box.run("echo mine > a")
    ws = box.workspace
    for command in (f"cd /; rm -rf '{ws}'/.home; rm '{ws}/a'; rmdir '{ws}'; ln -s {tmp_path} '{ws}'", f"cd /; mv '{ws}' '{ws}2'", f"cd /; mv '{ws}' $TMPDIR/ws; ln -s {tmp_path} '{ws}'", "L=$(dirname $WORKSPACE); rm $L; ln -sfn / $L"):
        box.run(command)
        assert ws.is_dir() and not ws.is_symlink() and not Path(f"{ws}2").exists()
        assert os.readlink(mac._link_path(box.row()["id"])) == str(ws.parent)
    # nor does the service follow a link into the workspace when it starts a command
    (tmp_path / "far").mkdir()
    box.run(f"ln -s {tmp_path}/far door; rm -rf $TMPDIR; ln -s {tmp_path}/far/made $TMPDIR; rm -rf .home; ln -s {tmp_path}/far/home .home")
    code, out = box.run("pwd", workdir="/workspace/door")
    assert code != 0 and "far" not in out and os.listdir(tmp_path / "far") == []


@on_mac
def test_a_read_only_sandbox_changes_nothing_but_its_scratch(box):
    box.run("echo work > work.py; mkdir d")
    row = box.row("ro", ro=True)
    theirs = {name: box.workspace / name for name in ("sh-thd-77", "sh-thd-1234567890")}
    for path in theirs.values():
        path.write_text("author")
    before = sorted(p.name for p in box.workspace.iterdir())
    code, out = box.run("cat <<E\nfrom a here-document\nE\ncat work.py; echo n > /scratch/n; cat /scratch/n; echo t > /tmp/t; cat /tmp/t; echo $HOME $SCRATCH; pwd", row)
    assert (code, out) == (0, "from a here-document\nwork\nn\nt\n/scratch /scratch\n/workspace\n")
    for command in ("echo x > new", "echo x >> work.py", "rm work.py", "mv work.py sh-thd-1111111111", "ln work.py sh-thd-1111111111 && echo x > sh-thd-1111111111", "rm sh-thd-77",
                    "for n in 77 1234567890; do echo x > sh-thd-$n; echo x >> sh-thd-$n; truncate -s 0 sh-thd-$n; chmod 777 sh-thd-$n; done", "ln work.py /scratch/l; echo x > /scratch/l",
                    "ln -s work.py sh-thd-1111111111", "mkdir sh-thd-1111111111", "rmdir d", "chmod 777 work.py", "touch work.py", "cp work.py d/x", "xattr -w a b work.py", "echo x > sh-thd-1", "echo x > sh-thd-1111111111x"):
        box.run(command, row)
        assert all(p.read_text() == "author" and p.stat().st_mode & 0o777 == 0o644 for p in theirs.values()), command
        assert (box.workspace / "work.py").read_text() == "work\n" and sorted(p.name for p in box.workspace.iterdir()) == before, command
    own = box.backend._own(row)
    assert (own / "n").is_file() and box.workspace not in own.parents
    asyncio.run(box.backend.remove(row))
    assert not own.exists() and (box.workspace / "work.py").is_file()


@on_mac
def test_locked_files_are_removed_with_the_sandbox(box, tmp_path, caplog):
    kept = tree(Path(os.path.realpath(tmp_path)) / "kept", "in/file")
    (box.run("echo x > work"), (box.workspace / "work").chmod(0o640))
    box.run(f"mkdir -p $TMPDIR/a/b; touch $TMPDIR/a/b/c; chflags uchg $TMPDIR/a/b/c; ln -s {kept} $TMPDIR/a/k; ln -s $WORKSPACE $TMPDIR/a/w; chflags uchg $TMPDIR/a/b; chmod 000 $TMPDIR/a")
    own = box.backend._own(box.row())
    subprocess.run(["/bin/chmod", "+a", "everyone deny delete,delete_child", str(own)], check=True)
    for path in (kept / "in/file", kept):
        os.chflags(path, 2)                                         # locked by the person; a link leads to it
    try:
        asyncio.run(box.backend.remove(box.row()))
        assert not os.path.lexists(own) and not caplog.records
        assert (kept / "in/file").stat().st_flags == kept.stat().st_flags == 2 and (box.workspace / "work").stat().st_mode & 0o777 == 0o640
    finally:
        for path in (kept / "in/file", kept):
            os.chflags(path, 0)
    box.run("true")
    with pytest.MonkeyPatch.context() as m:
        m.setattr(mac.shutil, "rmtree", lambda *a, **k: None)       # whatever the reason: it is said
        asyncio.run(box.backend.remove(box.row()))
    assert "could not be deleted" in caplog.text and str(own) in caplog.text


@on_mac
def test_a_folder_that_becomes_a_link_while_it_is_removed_leads_nowhere(box, tmp_path, monkeypatch, caplog):
    """Nothing should be running there any more that could do that."""
    base = Path(os.path.realpath(tmp_path))
    kept, own = tree(base / "kept", "in/file"), box.backend._own(box.row())
    box.run("mkdir -p $TMPDIR/a/in; touch $TMPDIR/a/in/file; chmod 000 $TMPDIR/a")
    (kept / "in").chmod(0o750)
    real, swapped = os.chmod, []

    def chmod(path, *a, **k):
        real(path, *a, **k)
        if str(path).endswith("/tmp/a") and not swapped:
            os.rename(path, base / "moved")
            os.symlink(kept, path)
            swapped.append(path)
    monkeypatch.setattr(mac.os, "chmod", chmod)
    mac._remove(own)
    assert swapped and (kept / "in").stat().st_mode & 0o777 == 0o750 and (kept / "in/file").exists()


@on_mac
def test_nothing_is_unlocked_while_something_still_runs_there(box, monkeypatch, caplog):
    box.run("mkdir $TMPDIR/a; touch $TMPDIR/a/b; chmod 000 $TMPDIR/a")
    own = box.backend._own(box.row())
    with monkeypatch.context() as m:
        m.setattr(mac.guard, "find", lambda marker: {1})
        asyncio.run(box.backend.remove(box.row()))
    assert (own / "tmp/a").stat().st_mode & 0o777 == 0 and "could not be deleted" in caplog.text
    asyncio.run(box.backend.remove(box.row()))
    assert not own.exists()


@on_mac
def test_only_a_process_that_is_still_ours_is_told_that_time_is_up(monkeypatch):
    stranger = subprocess.Popen(["/bin/sleep", "30"])               # has the number that one of ours had at the last look
    try:
        guard.tell("wardroom.nobody", {stranger.pid}, signal.SIGTERM)

        class Late(guard.Watch):
            def look(self): return super().look() | {stranger.pid}

        monkeypatch.setattr(guard, "Watch", Late)
        monkeypatch.setattr(guard, "GRACE", 0.2)
        spec = json.loads(mac.guarded(["/bin/sleep", "20"], "/", {}, "wardroom.nobody", 1, [])[-1])
        assert guard.run(spec, [os.getppid()]) == guard.TIMED_OUT and stranger.poll() is None
    finally:
        stranger.kill()
        stranger.wait()


@on_mac
def test_time_memory_and_processes_are_limited(box, monkeypatch):
    started = time.monotonic()
    code, out = box.run("trap 'echo asked; exit 5' TERM; echo begun; while :; do sleep 0.05; done", limit=1)
    assert code == guard.TIMED_OUT and "begun" in out and "asked" in out and time.monotonic() - started < 5 and not box.inside()
    assert box.run("trap '' TERM; while :; do sleep 0.05; done", limit=1)[0] == guard.TIMED_OUT and not box.inside()
    code, out = box.run(f"for i in $(seq {mac.PROCESSES + 20}); do sleep 20 & done; wait")
    assert code == guard.OVER_LIMIT and f"more than {mac.PROCESSES} processes" in out and not box.inside()
    monkeypatch.setattr(mac, "_memory", lambda: 300 * 2 ** 20)
    hold = "b = bytearray(150 * 2**20)\nfor i in range(0, len(b), 4096): b[i] = i % 251\nimport time; time.sleep({})"
    assert box.run(f"python3 -c '{hold.format(0.3)}'")[0] == 0                                   # one is fine
    code, out = box.run(f"for i in 1 2 3; do python3 -c '{hold.format(20)}' & done; wait")       # three together are not
    assert code == guard.OVER_LIMIT and "0.3 GB of memory" in out and not box.inside()


STRAYS = """python3 - <<'E'
import os, subprocess, sys, time
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0: time.sleep(60)
    os._exit(0)
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
E
sleep 60 & echo made"""


@on_mac
def test_what_a_command_leaves_running_is_ended_and_nothing_else(box):
    other = box.row("other", thread="th_2")
    argv, env = box.argv("sleep 60", other)
    neighbour = subprocess.Popen(argv, env=env)
    argv, env = box.argv("sleep 60")
    sibling = subprocess.Popen(argv, env=env)                       # another command of the same sandbox
    mine = subprocess.Popen(["/bin/sleep", "60"])                   # and a program in no sandbox at all
    try:
        assert soon(lambda: box.inside(other) and box.inside())
        time.sleep(0.2)
        theirs, before = box.inside(other), box.inside()
        assert box.run(STRAYS) == (0, "made\n")
        assert box.inside() == before and box.inside(other) == theirs and mine.poll() is None
        asyncio.run(box.backend.stop(box.row()))
        assert not box.inside() and sibling.wait(5) != 0 and box.inside(other) == theirs and mine.poll() is None
    finally:
        for p in (neighbour, sibling, mine):
            p.kill()
            p.wait()
    assert soon(lambda: not box.inside(other))                      # its guard noticed that the one in front was killed


def test_the_room_for_new_processes_is_used_up_when_they_keep_coming(monkeypatch):
    made, seen, sent = [], itertools.count(1000), []
    monkeypatch.setattr(guard, "PATIENCE", 0.05)

    class Sleeper:
        ended = 0

        def kill(self): self.ended += 1
        def wait(self): self.ended += 1

    class Watch:
        def __init__(self, marker): self.known = set()
        def look(self): return self.known if made else (self.known.add(next(seen)) or self.known)       # a new one at each look, until there is no room

    monkeypatch.setattr(guard, "_fill", lambda count: made.append(Sleeper()) or made[-1:])
    monkeypatch.setattr(guard, "Watch", Watch)
    monkeypatch.setattr(guard, "belongs", lambda pid, marker: True)
    monkeypatch.setattr(guard, "_signal", lambda pid, number: sent.append((pid, number)))
    monkeypatch.setattr(guard, "find", lambda marker: set())
    monkeypatch.setattr(guard, "semaphores", lambda pids: set())
    monkeypatch.setattr(guard, "_system", None)                     # nothing of macOS is needed for this
    if os.name == "nt":
        monkeypatch.setattr(guard, "signal", SimpleNamespace(SIGSTOP=17, SIGKILL=9, SIGCONT=19))
    assert guard.end("wardroom.x", limit=5) == set()
    stopped, killed = ({p for p, n in sent if n == getattr(guard.signal, k)} for k in ("SIGSTOP", "SIGKILL"))
    assert made and all(s.ended == 2 for s in made) and stopped == killed and len(stopped) > 5


@on_mac
def test_a_command_may_not_take_the_processes_the_user_needs(box):
    code, out = box.run("ulimit -Hu; ulimit -u; ulimit -c")
    most, now, core = map(int, out.split())
    assert most == now <= os.sysconf("SC_CHILD_MAX") - guard.SPARE and core == 0


@on_mac
def test_big_commands_side_by_side_leave_room_for_another(box):
    """macOS counts processes for the whole account, so what the neighbours start is taken from the room of a command that is running already."""
    many = 240
    assert many < mac.PROCESSES
    if len(guard._pids(4, os.getuid())) + 2 * many + 150 > guard._most() - guard.SPARE:
        pytest.skip("this account has too many processes already")
    running = []

    def start(name, command):
        argv, env = box.argv(command, box.row(name, thread=f"th_{name}"))
        running.append(subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT))
        return running[-1]

    try:
        build = start("build", "echo ready > ready; while [ ! -e go ]; do sleep 0.05; done; for i in $(seq 100); do sleep 0.5 & done; wait; echo built")
        folder = box.cfg.workspace("th_build")
        assert soon(lambda: (folder / "ready").exists())
        for name in ("one", "two"):
            start(name, f"for i in $(seq {many}); do sleep 20 & done; wait")
        assert soon(lambda: all(len(box.inside(box.row(n, thread=f"th_{n}"))) >= many for n in ("one", "two")), 10)
        (folder / "go").touch()
        assert (build.communicate(timeout=30)[0], build.returncode) == (b"built\n", 0)
    finally:
        for name in ("build", "one", "two"):
            asyncio.run(box.backend.stop(box.row(name, thread=f"th_{name}")))
        for p in running:
            p.communicate(timeout=20)


@on_mac
def test_a_program_in_no_sandbox_never_counts_as_one_of_ours():
    # The system says of it that it may look up any name, so it says so of a mark as well
    assert guard._may(os.getpid(), "wardroom.nobody") == 0 and not guard.belongs(os.getpid(), "wardroom.nobody")
    assert guard.find("wardroom.nobody") == set()


@on_mac
def test_a_process_that_keeps_leaving_is_ended_too(box):
    box.run(": > beat")
    code, _ = box.run("python3 - <<'E'\nimport os, time\nif os.fork(): os._exit(0)\nos.setsid(); end = time.time() + 15\nwhile time.time() < end:\n    try:\n"
                      "        if os.fork(): os._exit(0)\n        open('beat', 'a').write('.')\n    except OSError: pass\nE\nwhile [ $(wc -c < beat) -le 20 ]; do sleep 0.05; done")          # however slow the machine is
    beat = (box.workspace / "beat").stat().st_size
    assert code == 0 and beat > 20
    time.sleep(0.5)
    assert (box.workspace / "beat").stat().st_size == beat and not box.inside()


@on_mac
def test_nothing_outlives_a_crash(box, tmp_path):
    # the service dies: here a program that starts one command and waits for it
    argv, env = box.argv(STRAYS + "; sleep 60")
    service = subprocess.Popen([sys.executable, "-c", "import json, subprocess, sys; a, e = json.loads(sys.argv[1]); subprocess.run(a, env=e)", json.dumps([argv, env])])
    assert soon(lambda: len(box.inside()) >= 4)
    service.kill()
    service.wait()
    assert soon(lambda: not box.inside())
    # the guard itself dies, both halves: found and ended at the next start
    argv, env = box.argv(STRAYS + "; sleep 60")
    front = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL)
    assert soon(lambda: len(box.inside()) >= 4)
    behind = [int(p) for p in subprocess.run(["/usr/bin/pgrep", "-P", str(front.pid)], capture_output=True, text=True).stdout.split()]
    assert len(behind) == 1
    os.kill(behind[0], signal.SIGKILL)
    front.wait(5)
    time.sleep(0.3)
    assert len(box.inside()) >= 4
    basic.SYSTEMS["darwin"].clean(box.cfg)
    assert not box.inside()


@on_mac
def test_background_jobs(box, monkeypatch):
    backend, row = box.backend, box.row()

    async def ends(job):
        for _ in range(200):
            state = await backend.job_state(row, job)
            if state[0] != "running":
                return state
            await asyncio.sleep(0.05)

    async def go():
        job = await backend.exec_background(row, "echo it is \"$(basename $PWD)\" /workspace; sleep 0.4; exit 3", "/workspace")
        assert "cannot be signalled" in job["note"] and job["log_path"].startswith(".wardroom/jobs/")
        known = {"id": job["job"], "log_path": job["log_path"]}
        assert (await backend.job_state(row, known))[0] == "running"
        state, code, tail = await ends(known)
        assert (state, code, tail) == ("done", 3, "it is workspace /workspace\n") and (box.workspace / (job["log_path"] + ".exit")).read_text() == "3\n"
        assert (await backend.job_state(row, known))[0] == "lost"                       # its end was told once
        job = await backend.exec_background(row, "sleep 60", "/workspace")
        await asyncio.sleep(0.3)
        assert box.inside()
        await backend.stop(row)
        assert not box.inside()
        review = box.row("ro", ro=True)
        job = await backend.exec_background(review, "echo judged", "/workspace")
        assert job["log_path"].startswith("/scratch/") and "sandbox_exec" in job["note"]
        for _ in range(100):
            state = await backend.job_state(review, {"id": job["job"], "log_path": job["log_path"]})
            if state[0] != "running":
                break
            await asyncio.sleep(0.05)
        assert state == ("done", 0, "judged\n")
        monkeypatch.setattr(mac, "PROCESSES", 3)
        monkeypatch.setattr(mac.guarded, "__kwdefaults__", {**mac.guarded.__kwdefaults__, "processes": 3})
        job = await backend.exec_background(row, "for i in 1 2 3 4 5; do sleep 30 & done; wait", "/workspace")
        state, code, tail = await ends({"id": job["job"], "log_path": job["log_path"]})
        assert code == guard.OVER_LIMIT and "Wardroom ended this job" in tail
    asyncio.run(go())


@on_mac
def test_the_link_is_only_used_if_it_is_ours(box, tmp_path, monkeypatch):
    base = tmp_path / "links"
    base.mkdir(mode=0o777)
    base.chmod(0o777)
    monkeypatch.setattr(mac, "_links", lambda: base)
    with pytest.raises(SandboxError, match="belongs to somebody else, or others can change it"):
        box.argv("true")
    base.chmod(0o700)
    assert box.run("pwd") == (0, "/workspace\n")


@on_mac
def test_programs_find_their_way_around(box):
    script = tree(box.workspace, "sub/x.txt") and """
set -e
cd /workspace; pwd; python3 -c 'import os, tempfile; print(os.getcwd(), os.path.dirname(tempfile.mkdtemp()))'
find /workspace -name x.txt; ls /workspace/sub; cd sub; pwd -P; mktemp
python3 - <<'E'
import os, sqlite3, ssl, sys
from concurrent.futures import ProcessPoolExecutor
os.sysconf("SC_SEM_NSEMS_MAX"); print(open("/workspace/sub/x.txt").read() == "")
E
cat > /workspace/pool.py <<'E'
from multiprocessing import Lock, Manager, Pool, Process, Queue, Value
if __name__ == "__main__":
    with Pool(2) as p, Manager() as m: print(p.map(abs, [-1, -2]), m.dict(a=1)["a"])
    q, lock = Queue(), Lock()
    with lock: Process(target=q.put, args=(Value("i", 5).value,)).start()
    print(q.get())
E
python3 /workspace/pool.py
python3 -m venv v && v/bin/python -c 'import sys; print(sys.prefix)'
sysctl -n hw.ncpu | grep -c '[0-9]'
echo linked > l; ln l l2; cat l2
"""
    code, out = box.run(script)
    said = out.splitlines()
    assert said.pop(5).startswith("/tmp/tmp.")
    assert (code, said) == (0, ["/workspace", "/workspace /tmp", "/workspace/sub/x.txt", "x.txt", "/workspace/sub", "True", "[1, 2] 1", "5",
                                            "/workspace/sub/v", "1", "linked"])


# ---------------------------------------------------------------------------------------------- through the service

@on_mac
def test_from_turning_it_on_to_a_command_a_check_and_a_copy(tmp_path, monkeypatch):
    """What agents really use: sandbox_exec, the checks of handed-in work (checks.py) and a task's own copy (tools.py)."""
    app = make_app(tmp_path, monkeypatch, host="darwin", home=tmp_path / "Application Support" / "Wardroom")
    thread = app.store.create_thread("t")["id"]
    ws = app.cfg.workspace(thread)
    tree(ws, "part/test_a.py", ".wardroom/work/tk_1/b.txt")
    (ws / "part/test_a.py").write_text("import pathlib\nassert pathlib.Path('test_a.py').exists()\npathlib.Path('made').write_text('x')\n")

    async def go():
        assert (await app.sandboxes.detection()).mode == "off"
        app.sandboxes.turn_basic(True)
        d = await app.sandboxes.detection()
        assert d.mode == "basic" and "shared_memory" in d.basic.limits and d.basic.tools["python3"], d.detail
        line = app.sandboxes.context_line(thread)
        assert "macOS sandbox" in line and "$WORKSPACE" in line and "Write commands for sh" in line
        row = await app.sandboxes.ensure(thread)
        r = await app.sandboxes.exec(row, "echo \"$(cat /workspace/part/test_a.py | wc -l)\"; pwd; exit 4", workdir="part")
        assert (r["exit_code"], r["output"].split()) == (4, ["3", "/workspace/part"])
        assert (await app.sandboxes.exec(row, "sleep 20", timeout=1))["timed_out"]

        assert await run_checks(app, thread, ["python3 test_a.py", "test ! -e made && test -w ."], "part") == (True, "\n\n## Checks (run by the system on what was handed in)\n"
                                                                                "- passed: `python3 test_a.py`\n- passed: `test ! -e made && test -w .`")
        passed, said = await run_checks(app, thread, ["cat <<E\nout of /scratch\nE\npwd; exit 3"], "part")
        assert not passed and "FAILED (exit 3)" in said and "/scratch/check-" in said and not (ws / "part/made").exists()

        copy = SimpleNamespace(prefix=".wardroom/work/tk_1")
        if "git" in d.basic.tools:
            await app.sandboxes.exec(row, "git init -q .")
            assert (await app.sandboxes.exec(row, "git rev-parse --show-toplevel", workdir="part"))["output"] == "/workspace\n"
            r = await app.sandboxes.exec(row, Ctx.shell(copy, "git rev-parse --show-toplevel"), workdir=Ctx.workdir(copy, None))
            assert r["exit_code"] == 128 and "not a git repository" in r["output"]
        r = await app.sandboxes.exec(row, Ctx.shell(copy, "ls; pwd; echo done > /workspace/.wardroom/work/tk_1/c.txt"), workdir=Ctx.workdir(copy, "/workspace"))
        assert r["output"].split() == ["b.txt", "/workspace/.wardroom/work/tk_1"] and (ws / ".wardroom/work/tk_1/c.txt").read_text() == "done\n"

        # a command that its caller gives up on is ended with everything in it
        backend = app.sandboxes._backend(d)
        running = asyncio.ensure_future(app.sandboxes.exec(row, STRAYS + "; sleep 60"))
        while len(guard.find(backend.marker(row))) < 4:
            await asyncio.sleep(0.05)
        running.cancel()
        for _ in range(100):
            if not guard.find(backend.marker(row)):
                break
            await asyncio.sleep(0.05)
        assert not guard.find(backend.marker(row))

        d2 = await app.sandboxes.detection(True)
        d2.basic.tools["python3"] = "9.9"                              # a new version is found: the same backend goes on
        assert app.sandboxes._backend(d2) is backend and backend.found is d2.basic
        app.sandboxes.turn_basic(False)
        await app.sandboxes.reconcile()
        assert app.sandboxes.row(row["id"])["status"] == "stopped" and not Path(mac._link_path(row["id"])).is_symlink()
        assert not (app.cfg.threads_dir / thread / "scratch" / row["id"]).exists() and (ws / "part").is_dir()
    asyncio.run(go())


def test_what_a_crash_left_is_ended_before_anything_runs(tmp_path, monkeypatch):
    app, asked = make_app(tmp_path, monkeypatch, host="darwin"), []
    monkeypatch.setitem(basic.SYSTEMS, sys.platform, basic.System(None, None, lambda cfg: asked.append(cfg)))
    asyncio.run(app.sandboxes.start())
    assert asked == [app.cfg]
    monkeypatch.setitem(basic.SYSTEMS, sys.platform, basic.System(None, None, lambda cfg: 1 / 0))
    asyncio.run(app.sandboxes.start())                                 # it does not hold up the start
