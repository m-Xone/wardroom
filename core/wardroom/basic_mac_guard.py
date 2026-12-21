"""What stands beside every command of basic protection on a Mac (basic_mac.py), outside its sandbox: it enforces the
limits and ends everything the command started.

macOS has no box of processes that can be closed as one. Instead each sandbox may look up one service name that exists
nowhere and is made up for it, its marker. The system answers for any process whether it may look up a name, so asking
for the marker finds exactly the processes of that sandbox, whatever they did to get away from the command that started
them: children stay in the sandbox, and nothing can leave it. Only a process found that way is ever signalled.

It is run as a script of its own, so it imports nothing of Wardroom, and it is two processes: the one the service started
and may kill, and one apart that notices when the first or the service is gone, and ends the command then too.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

TICK = 0.1                   # seconds between two looks at memory and processes
PATIENCE = 0.5               # seconds in which a sandbox has to come to rest before its room is used up
GRACE = 5                    # seconds a command has to end by itself when its time is up
TIMED_OUT = 124              # as timeout(1) says it
OVER_LIMIT = 122             # ended for its memory or its number of processes
SPARE = 200                  # processes that stay free for the user's own programs, whatever a sandbox does
_lib = None


# ====================================================================== the processes of a sandbox

class _Usage(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16), ("v", ctypes.c_uint64 * 40)]


def _system():
    global _lib
    if _lib is None:
        lib = ctypes.CDLL("/usr/lib/libSystem.dylib", use_errno=True)
        lib.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]      # variadic: the name is not declared
        _lib = lib
    return _lib


def _may(pid: int, name: str) -> int:
    """0 = this process may look the name up, 1 = it may not. No log entry is made (the flag), nothing is looked up."""
    return _system().sandbox_check(pid, b"mach-lookup", 2 | 0x40000000, ctypes.c_char_p(name.encode()))


def belongs(pid: int, marker: str) -> bool:
    """A process that is in no sandbox may look up every name, so one that nobody has is asked for as well."""
    return _may(pid, marker + ".not") == 1 and _may(pid, marker) == 0


def _pids(kind: int = 1, of: int = 0) -> list[int]:
    """1 = every process, 4 = those of a user."""
    found = (ctypes.c_int * 16384)()
    size = _system().proc_listpids(kind, of, found, ctypes.sizeof(found))
    return [p for p in found[:max(0, size) // ctypes.sizeof(ctypes.c_int)] if p > 1]


def footprint(pid: int) -> int:
    use = _Usage()
    return use.v[7] if _system().proc_pid_rusage(pid, 2, ctypes.byref(use)) == 0 else 0      # as Activity Monitor counts it


class Watch:
    """The processes of one sandbox, look after look. What did not belong once never will: a sandbox is inherited, not
    joined, so only processes that are new since the last look are asked about. `starting` is the exception, a process
    that is about to put itself into the sandbox."""

    def __init__(self, marker: str, starting: int = 0):
        self.marker, self.starting = marker, starting
        self.others: set[int] = set()
        self.inside: set[int] = set()

    def look(self) -> set[int]:
        now = set(_pids())
        self.others &= now
        self.inside &= now
        for pid in now - self.others - self.inside:
            if belongs(pid, self.marker):
                self.inside.add(pid)
            elif pid != self.starting:
                self.others.add(pid)
        return set(self.inside)

    def leave_out(self, pid: int) -> None:
        self.inside.discard(pid)
        self.others.add(pid)


def find(marker: str) -> set[int]:
    return Watch(marker).look()


class _File(ctypes.Structure):
    _fields_ = [("number", ctypes.c_int32), ("kind", ctypes.c_uint32)]


def semaphores(pids: set[int]) -> set[bytes]:
    """The names of the semaphores these processes have open, as Python's multiprocessing makes them. One that is ended before
    it could remove its own would leave them until the Mac is restarted, and there is room for 10,000 on all of it."""
    names, files, told = set(), (_File * 1024)(), ctypes.create_string_buffer(2048)
    for pid in pids:
        size = _system().proc_pidinfo(pid, 1, ctypes.c_uint64(0), files, ctypes.sizeof(files))
        for f in files[:max(0, size) // ctypes.sizeof(_File)]:
            if f.kind == 4 and (size := _system().proc_pidfdinfo(pid, f.number, 4, told, len(told))) > 0:
                names.update(re.findall(rb"/mp-[a-z0-9_]{8}(?=\0)", told.raw[:size]))
    return names


def forget(names: set[bytes]) -> None:
    for name in names:
        _system().sem_unlink(name)


def _signal(pid: int, number: int) -> None:
    try:
        os.kill(pid, number)
    except OSError:
        pass


def tell(marker: str, pids: set[int], number: int) -> None:
    """A signal to those of these processes that are still ours: since they were looked up, one can have ended and its number
    have gone to another program."""
    for pid in pids:
        if belongs(pid, marker):
            _signal(pid, number)


def end(marker: str, limit: float = 10) -> set[int]:
    """End every process of a sandbox; returns those that are left, normally none. All are stopped first, so that none can
    start another between the look and the kill. A process that keeps starting a copy of itself and leaving can be gone
    each time it is looked at, so one look that finds nobody new is not enough. If they keep coming all the same, there is
    another way: each sandbox may only start processes up to a number (`room`), and that room is used up with sleepers of
    our own. The next copy fails, and the process stays where it can be stopped."""
    watch, stopped, fillers, quiet, begun = Watch(marker), set(), [], 0, time.monotonic()
    until = begun + limit
    try:
        while quiet < 10 and time.monotonic() < until:
            new = watch.look() - stopped
            quiet = 0 if new else quiet + 1
            for pid in new:
                _signal(pid, signal.SIGSTOP)
                if belongs(pid, marker):          # asked again now that it can no longer go away and leave its number to another
                    stopped.add(pid)
                else:                             # not ours after all, or dead already and waiting for its parent to take note
                    _signal(pid, signal.SIGCONT)
                    watch.leave_out(pid)
            if new and time.monotonic() - begun > PATIENCE:
                fillers += _fill(64)
        names = semaphores(stopped)
        tell(marker, watch.look(), signal.SIGKILL)
        while (left := find(marker)) and time.monotonic() < until:
            tell(marker, left, signal.SIGKILL)
            time.sleep(0.02)
        forget(names)
        return left
    finally:
        for p in fillers:
            p.kill()
        for p in fillers:
            p.wait()


def _fill(count: int) -> list:
    """Sleepers that go away by themselves, so that nothing is left if we are killed meanwhile."""
    made = []
    for _ in range(min(count, _most() - SPARE // 2 - len(_pids(4, os.getuid())))):
        try:
            made.append(subprocess.Popen(["/bin/sleep", "20"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        except OSError:
            break
    return made


def _most() -> int:
    return os.sysconf("SC_CHILD_MAX")


# ====================================================================== one command

class Names:
    """Puts the names agents use in the place of the real folders, in output that arrives in pieces."""

    def __init__(self, names: list):
        self.names = sorted(((real.encode(), shown.encode()) for real, shown in names), key=lambda n: -len(n[0]))
        self.held = b""

    def feed(self, data: bytes, last: bool = False) -> bytes:
        data, keep = self.held + data, 0
        if not last:              # the end could be the beginning of a name, or of a longer one than it is already
            for real, _ in self.names:
                keep = max(keep, next((n for n in range(min(len(real) - 1, len(data)), 0, -1) if real.startswith(data[-n:])), 0))
        data, self.held = data[:len(data) - keep], data[len(data) - keep:]
        for real, shown in self.names:
            data = data.replace(real, shown)
        return data


def _pump(source: int, names: Names) -> None:
    try:
        while data := os.read(source, 65536):
            _write(names.feed(data))
        _write(names.feed(b"", last=True))
    except OSError:
        while os.read(source, 65536):       # nobody reads any more; the command must not hang on that
            pass


def _write(data: bytes) -> None:
    while data:
        data = data[os.write(1, data):]


def _over(spec: dict, pids: set[int]) -> str:
    if len(pids) > spec["processes"]:
        return f"it had more than {spec['processes']} processes at once"
    used = sum(map(footprint, pids))
    return f"its processes together used more than {spec['memory'] / 2**30:.1f} GB of memory" if used > spec["memory"] else ""


def _limits(room: int) -> None:
    """In the command's own process, before it enters the sandbox."""
    import resource
    hard = resource.getrlimit(resource.RLIMIT_NPROC)[1]
    most = min(room, hard) if hard != resource.RLIM_INFINITY else room
    resource.setrlimit(resource.RLIMIT_NPROC, (most, most))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.nice(5)                              # the person at this computer comes first


def run(spec: dict, above: list[int]) -> int:
    """Run one command to its end and return its exit code. `above`: processes without which it may not go on."""
    import select
    queue = select.kqueue()

    def gone() -> bool:
        return any(e.ident in above for e in queue.control(None, 8, 0))

    for pid in above:
        try:
            queue.control([select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)], 0)
        except OSError:
            return 1                        # gone already
    marker, started = spec["marker"], time.monotonic()
    room = max(min(len(_pids(4, os.getuid())) + spec["room"], _most() - SPARE), 1)
    source, sink = os.pipe()
    child = subprocess.Popen(spec["argv"], cwd=spec["cwd"], env=spec["env"], stdin=subprocess.DEVNULL, stdout=sink, stderr=sink,
                             start_new_session=True, preexec_fn=lambda: _limits(room))
    os.close(sink)
    pump = threading.Thread(target=_pump, args=(source, Names(spec["names"])), daemon=True)
    pump.start()
    watch, code, why, told, names = Watch(marker, child.pid), None, "", 0.0, set()
    try:
        queue.control([select.kevent(child.pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)], 0)
    except OSError:
        pass                                # it was that quick
    try:
        while child.poll() is None:
            for event in queue.control(None, 8, TICK):
                if event.ident in above:
                    return 1
            pids = watch.look()
            names |= semaphores(pids)
            if why := _over(spec, pids):
                code = OVER_LIMIT
                break
            if spec["time"] and time.monotonic() - started > spec["time"]:
                code = TIMED_OUT
                if not told:
                    told = time.monotonic()
                    tell(marker, pids, signal.SIGTERM)
                elif time.monotonic() - told > GRACE:
                    break
    finally:
        if child.poll() is None:
            child.send_signal(signal.SIGSTOP)      # ours by birth, even if it has not entered the sandbox yet
        left = end(marker)
        child.kill()
        child.wait()
        forget(names)                              # of a program that crashed, which no process has open any more
    if gone():
        return 1
    pump.join(30)
    if why:
        _write(f"\n[Wardroom ended this command: {why}]\n".encode())
    if left:
        _write(b"\n[Wardroom could not end everything this command started]\n")
    return code if code is not None else child.returncode if child.returncode >= 0 else 128 - child.returncode


def main() -> int:
    spec, service = json.loads(sys.argv[1]), os.getppid()
    first = os.getpid()
    apart = os.fork()
    if apart:
        status = os.waitpid(apart, 0)[1]
        return os.waitstatus_to_exitcode(status) if os.WIFEXITED(status) else 1
    os.setsid()                             # a signal to the service's group does not reach it
    if service == 1:
        return 1                            # the service is gone already
    try:
        return run(spec, [first, service])
    except OSError as e:
        _write(f"[Wardroom could not run this command: {e}]\n".encode())
        return 1


if __name__ == "__main__":
    os._exit(main())
