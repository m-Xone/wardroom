"""Trial only: things the trial wants done from inside the sandbox, to measure the firewall side channel and git.
usage: egress.py NAME ARG...  -- prints one JSON line."""
import ctypes as C
import json
import os
import socket
import subprocess
import sys
import time

NOWIN = 0x08000000
k32 = C.WinDLL("kernel32", use_last_error=True)


def out(ok, detail):
    print("PROBE " + json.dumps({"ok": ok, "detail": str(detail)[:1500]}), flush=True)
    os._exit(0)


def connect(host, port, timeout=8):
    t = time.perf_counter()
    s = socket.socket()
    s.settimeout(timeout)
    s.connect((host, int(port)))
    s.close()
    return round((time.perf_counter() - t) * 1000, 1)


name = sys.argv[1]

# Can the sandboxed process connect out directly? (control: outside it must succeed)
if name == "direct_connect":
    out(True, f"connected in {connect(sys.argv[2], sys.argv[3])} ms")

# Spawn each firewall-permitted System32 image and watch, from the host side, whether it opens any outbound socket.
# Here (inside) we only start them and report that they started; the host measures their connections by pid.
if name == "spawn_permitted":
    started = {}
    for n in sys.argv[2:]:
        p = os.path.join(os.environ["SystemRoot"], "System32", n)
        try:
            q = subprocess.Popen([p], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NOWIN)
            started[n] = q.pid
        except OSError as e:
            started[n] = e.strerror
    time.sleep(6)       # give them time to try to talk; the host is watching their pids
    out(True, json.dumps(started))

# Start a permitted image and, from this same still-sandboxed process, keep starting children fast, to race a monitor.
if name == "race":
    target = sys.argv[2]        # a System32 image name
    p = os.path.join(os.environ["SystemRoot"], "System32", target)
    t = time.perf_counter()
    try:
        q = subprocess.Popen([p], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NOWIN)
        # the child is ours; the point is only whether it is allowed to exist long enough to do anything
        time.sleep(2)
        alive = q.poll() is None
        q.kill()
        out(True, f"{target} started pid {q.pid}; alive after 2s {alive}; start cost {round((time.perf_counter()-t)*1000,1)} ms")
    except OSError as e:
        out(False, f"{target}: {e.strerror}")

out(False, "unknown probe " + name)
