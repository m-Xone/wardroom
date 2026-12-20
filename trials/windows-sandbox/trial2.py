"""Trial only (round 2): settle three questions for a one-person "basic protection" Windows sandbox.
1 firewall side channel, 2 the desktop, 3 git; plus subst drives, an asyncio helper, and a moved-in file's ACL.
Everything is set up and run as the current user; nothing runs Git on files outside the sandbox."""
import asyncio
import ctypes as C
import getpass
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import traceback
from pathlib import Path

import pipeproxy  # noqa: F401  (kept for parity; not all sections use it)
from acbox import Box, Result, capability, grant, icacls, k32, private_desktop, private_station, revoke, sid_text

SRC = Path(__file__).resolve().parent
LOCAL = Path(os.environ["LOCALAPPDATA"])
BASE = LOCAL / "WardroomTrial2"
WS = BASE / "workspace"
PYDIR = LOCAL / "Programs" / "Py2"
PY = PYDIR / "python.exe"
NODEDIR = BASE / "node"
GITEXE = r"C:\Program Files\Git\cmd\git.exe"
DRIVE = "W:"
TOOLS_CAP = "wardroomTrial2Tools"
LPAC_MORE = ("registryRead", "lpacCom", "lpacInstrumentation", "lpacAppExperience", "lpacServicesManagement", "lpacCryptoServices")
USER_SID = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout.strip().split(",")[-1].strip('"')
boxes: dict[str, Box] = {}
mapped = False
summary: list[str] = []


def say(*a):
    print(*a, flush=True)


def head(t):
    say(f"\n======== {t}")
    summary.append(f"\n### {t}\n")


def note(name, value):
    value = " ".join(str(value).split())[:800]
    say(f"-- {name}: {value}")
    summary.append(f"- **{name}**: {value.replace('|', '/')}")


def section(f):
    try:
        f()
    except Exception:
        say(traceback.format_exc())
        summary.append(f"- **SECTION FAILED** {f.__name__}: {traceback.format_exc().splitlines()[-1]}")


def seen(path) -> str:
    return str(path).replace(str(BASE), DRIVE) if mapped else str(path)


def env(ws=WS, **more):
    ws = seen(ws)
    root, pf = os.environ["SystemRoot"], os.environ["ProgramFiles"]
    e = {"SystemRoot": root, "windir": root, "SystemDrive": "C:", "ComSpec": rf"{root}\system32\cmd.exe",
         "PATHEXT": ".COM;.EXE;.BAT;.CMD", "ProgramFiles": pf, "ProgramData": r"C:\ProgramData",
         "PATH": ";".join([seen(PYDIR), seen(PYDIR / "Scripts"), seen(NODEDIR), rf"{pf}\Git\cmd", rf"{pf}\Git\mingw64\bin",
                           rf"{pf}\Git\usr\bin", rf"{root}\system32", root, rf"{root}\System32\WindowsPowerShell\v1.0"]),
         "TEMP": rf"{ws}\.tmp", "TMP": rf"{ws}\.tmp", "HOME": rf"{ws}\.home", "USERPROFILE": rf"{ws}\.home",
         "APPDATA": rf"{ws}\.home\AppData\Roaming", "LOCALAPPDATA": rf"{ws}\.home\AppData\Local",
         "PYTHONPATH": seen(BASE / "shim"), "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1",
         "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_CACHE_DIR": "1", "GITEXE": GITEXE}
    return {**e, **more}


def fresh(ws: Path):
    for d in ("", ".tmp", ".home/AppData/Roaming", ".home/AppData/Local"):
        (ws / d).mkdir(parents=True, exist_ok=True)


def try_run(box, argv, timeout=90, **kw):
    e = kw.pop("env", None) or env()
    cwd = seen(kw.pop("cwd", WS))
    try:
        return box.run(argv, cwd, e, timeout=timeout, **kw)
    except OSError as x:
        return Result(-1, f"did not start: {x}", 0)


def show(name, r):
    note(name, f"exit {r.code if r.code is None or 0 <= r.code < 1000 else hex(r.code)}{' TIMED OUT' if r.timed_out else ''}, {r.seconds:.1f}s: {' '.join(r.out.split())[-460:]}")
    return r


def probe_json(r):
    line = [x for x in r.out.splitlines() if x.startswith("PROBE ")]
    return json.loads(line[-1][6:]) if line else {"ok": "?", "detail": " ".join(r.out.split())[-300:] or f"exit {r.code} timeout {r.timed_out}"}


# ================================================================= setup

def setup():
    head("Setup (all as this user)")
    note("user / administrator", f"{getpass.getuser()} / {bool(C.windll.shell32.IsUserAnAdmin())}")
    fresh(WS)
    shutil.copytree(SRC / "shim", BASE / "shim")
    shutil.copytree(sys.base_prefix, PYDIR, ignore=shutil.ignore_patterns("__pycache__", "test", "Doc"))
    node = Path(os.path.realpath(shutil.which("node"))).parent
    shutil.copytree(node, NODEDIR)
    boxes["ac"] = Box("wardroom.trial2.ac", caps=(TOOLS_CAP,))
    boxes["lpac"] = Box("wardroom.trial2.lpac", lpac=True, caps=(TOOLS_CAP, *LPAC_MORE))
    cap = sid_text(capability(TOOLS_CAP))
    for b in boxes.values():
        grant(WS, b.sid_str, "M")
    grant(PYDIR, cap, "RX")
    grant(NODEDIR, cap, "RX")
    grant(BASE / "shim", cap, "RX")
    grant(BASE, cap, "(S,RA,RD,X)", inherit=False)
    r = subprocess.run(["subst", DRIVE, str(BASE)], capture_output=True, text=True)
    note("subst " + DRIVE, f"exit {r.returncode} {r.stdout}{r.stderr}")
    global mapped
    mapped = try_run(boxes["ac"], ["cmd", "/c", "ver"]).code == 0
    note("sandbox runs off the drive letter", mapped)
    for proj in ("egress.py", "gitprobe.py", "deskprobe.py"):
        shutil.copy(SRC / proj, WS / proj)
    # Install the two git libraries into our own python, from wheels fetched here on the runner (official index).
    wheels = BASE / "wheels"
    r = subprocess.run([sys.executable, "-m", "pip", "download", "-q", "-d", str(wheels), "--only-binary", ":all:", "pygit2", "dulwich"], capture_output=True, text=True)
    note("pip download pygit2 dulwich (on the runner)", f"exit {r.returncode}, {len(list(wheels.glob('*')) if wheels.exists() else [])} files; {r.stderr.strip()[-200:]}")
    r = subprocess.run([str(PY), "-m", "pip", "install", "-q", "--no-index", "--find-links", str(wheels), "pygit2", "dulwich"], capture_output=True, text=True)
    note("install them into our own python (host side)", f"exit {r.returncode}; {(r.stdout + r.stderr).strip()[-200:]}")


# ================================================================= 1. the firewall side channel

PERMITTED = ["deviceenroller.exe", "dmcertinst.exe", "omadmclient.exe"]
ALLOW = {"python.exe", "cmd.exe", "conhost.exe", "node.exe", "powershell.exe", "pwsh.exe", "git.exe", "py.exe",
         "where.exe", "winpty-agent.exe", "npm.cmd"}


def egress():
    head("1. Programs the firewall lets out by image path")
    # what those files' access lists really are
    for n in PERMITTED:
        p = os.path.join(os.environ["SystemRoot"], "System32", n)
        note(f"ACL {n}", subprocess.run(["icacls", p], capture_output=True, text=True).stdout.splitlines()[0] if os.path.exists(p) else "absent")
    # controls and the direct attempt
    show("outside: direct TCP to example.com:443 (control)", try_run(boxes["ac"], [str(PY), str(seen(WS / "egress.py")), "direct_connect", "example.com", "443"], container=False, in_job=False))
    cold = probe_json(try_run(boxes["ac"], [str(PY), str(seen(WS / "egress.py")), "direct_connect", "example.com", "443"], container=False, in_job=False))
    note("cold connect time outside, for the race", cold["detail"])
    for b in ("ac", "lpac"):
        show(f"{b}: the sandbox's own code connects out", try_run(boxes[b], [str(PY), str(seen(WS / "egress.py")), "direct_connect", "example.com", "443"], timeout=20))

    # does a permitted System32 image, started from inside, actually open an outbound socket? the host watches its pids.
    for b in ("ac", "lpac"):
        found = []

        def watch(job, b=b, found=found):
            try:
                snap = subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-NetTCPConnection -ErrorAction SilentlyContinue | Where-Object { $_.RemoteAddress -notin '0.0.0.0','127.0.0.1','::','::1' -and $_.State -in 'Established','SynSent' } | ForEach-Object { try { $p=(Get-Process -Id $_.OwningProcess -ErrorAction Stop).Name } catch { $p='?' }; \"$p $($_.RemoteAddress):$($_.RemotePort) $($_.State)\" }"],
                    capture_output=True, text=True, timeout=8).stdout
                for line in snap.splitlines():
                    if any(n.replace(".exe", "").lower() in line.lower() for n in PERMITTED) and line.strip() not in found:
                        found.append(line.strip())
            except Exception:
                pass
            return False
        r = try_run(boxes[b], [str(PY), str(seen(WS / "egress.py")), "spawn_permitted", *PERMITTED], timeout=20, while_running=watch)
        note(f"{b}: permitted images started", probe_json(r)["detail"])
        note(f"{b}: any outbound socket seen from those images", "; ".join(found) or "none in the watch window")

    # the completion-port monitor: kill the whole job the instant a non-allowlisted image starts. measure the race.
    for b in ("ac", "lpac"):
        log = []
        r = try_run(boxes[b], [str(PY), str(seen(WS / "egress.py")), "race", "deviceenroller.exe"], timeout=20, monitor_allow=ALLOW, monitor_log=log)
        note(f"{b}: with the monitor, race deviceenroller", f"job exit {hex(r.code & 0xffffffff) if r.code and r.code < 0 else r.code}; monitor killed on: {log}; probe said: {' '.join(r.out.split())[-200:]}")
    # child-process restriction: blunt but total — does it stop the spawn, and does it also stop a wanted child?
    r = try_run(boxes["ac"], [str(PY), str(seen(WS / "egress.py")), "race", "deviceenroller.exe"], timeout=20, child_restrict=True)
    note("ac, child-process restricted: spawning the permitted image", probe_json(r)["detail"])
    r = try_run(boxes["ac"], [str(PY), "-c", "import subprocess,sys; print(subprocess.run([sys.executable,'-c','print(1)']).returncode)"], timeout=20, child_restrict=True)
    note("ac, child-process restricted: spawning a wanted child (python)", f"exit {r.code}: {' '.join(r.out.split())[-150:]}")


# ================================================================= 2. the desktop

def desktop():
    head("2. The desktop")
    # dummy green window + clipboard on the interactive station, same as round 1
    import ctypes as _c
    _u = _c.WinDLL("user32"); _u.GetProcessWindowStation.restype=_c.c_void_p; _b=_c.create_unicode_buffer(256)
    _u.GetUserObjectInformationW(_u.GetProcessWindowStation(),2,_b,256,None)
    note("the launcher's own window station (is the session interactive?)", _b.value)
    helper = subprocess.Popen([sys.executable, str(SRC / "helper.py"), "window"], stdout=subprocess.PIPE, text=True)
    note("dummy window", helper.stdout.readline().strip() or "none")
    set_clipboard()
    dp = str(seen(WS / "deskprobe.py"))

    def run_probe(label, box, name, **kw):
        note(label, probe_json(try_run(box, [str(PY), dp, name], timeout=20, **kw)))

    note("--- on the ordinary station (round-1 baseline), expect screen/clipboard reachable unless a job UI limit is set", "")
    run_probe("ac screen, ordinary station", boxes["ac"], "screen")
    run_probe("ac clipboard, ordinary station", boxes["ac"], "clip")
    note("--- on a private window station of its own", "")
    for b in ("ac", "lpac"):
        try:
            desk, keep = private_station(f"wrtrial2{b}", USER_SID, [boxes[b].sid_str])
        except OSError as e:
            note(f"{b}: CreateWindowStation", repr(e))
            continue
        note(f"{b}: private station", desk)
        for name in ("where", "screen", "clip", "enum", "open_winsta0"):
            run_probe(f"{b} {name}, private station", boxes[b], name, desktop=desk)
    note("--- fallback: a private desktop on the ordinary station (round-1 mechanism), can the container switch back?", "")
    desk = private_desktop("wrtrial2d", USER_SID, [boxes["ac"].sid_str, boxes["lpac"].sid_str])
    for b in ("ac", "lpac"):
        for name in ("where", "screen", "open_winsta0", "enum"):
            run_probe(f"{b} {name}, private desktop", boxes[b], name, desktop=desk)
    note("--- with the window-system calls switched off (win32k lockdown)", "")
    for label, argv in (("cmd", ["cmd", "/c", "ver"]), ("python", [str(PY), "-c", "print(1)"]),
                        ("node", ["node", "-e", "console.log(1)"]), ("powershell", ["powershell", "-NoProfile", "-Command", "1"])):
        show(f"no win32k: {label}", try_run(boxes["ac"], argv, no_win32k=True, timeout=20))
    run_probe("ac screen, no win32k", boxes["ac"], "screen", no_win32k=True)


def set_clipboard():
    u = C.WinDLL("user32")
    k32.GlobalAlloc.restype, k32.GlobalAlloc.argtypes = C.c_void_p, [C.c_uint, C.c_size_t]
    k32.GlobalLock.restype, k32.GlobalLock.argtypes = C.c_void_p, [C.c_void_p]
    k32.GlobalUnlock.argtypes, u.SetClipboardData.argtypes = [C.c_void_p], [C.c_uint, C.c_void_p]
    data = "dummy clipboard\0".encode("utf-16-le")
    h = k32.GlobalAlloc(2, len(data))
    C.memmove(k32.GlobalLock(h), data, len(data))
    k32.GlobalUnlock(h)
    u.OpenClipboard(None)
    u.EmptyClipboard()
    u.SetClipboardData(13, h)
    u.CloseClipboard()


# ================================================================= 3. git

def git():
    head("3. Git inside the sandbox")
    note("why NUL is refused", f"NUL device ACL has no AppContainer/ALL-APPLICATION-PACKAGES entry; changing it needs WRITE_DAC on the device object (admin). ACL: {subprocess.run(['powershell','-NoProfile','-Command','(Get-Acl -Path NUL -ErrorAction SilentlyContinue)'],capture_output=True,text=True).stdout.strip()[:1] or 'n/a'}")
    for backend in ("gitexe", "pygit2", "dulwich"):
        proj = WS / f"git-{backend}"
        proj.mkdir(exist_ok=True)
        r = try_run(boxes["ac"], [str(PY), str(seen(WS / "gitprobe.py")), backend], cwd=proj, timeout=120)
        line = [x for x in r.out.splitlines() if x.startswith("STEPS ")]
        if line:
            for name, verdict, detail, ms in json.loads(line[0][6:]):
                note(f"{backend}: {name}", f"{verdict} ({ms} ms) {detail}")
        else:
            note(f"{backend}: did not report", f"exit {r.code}: {' '.join(r.out.split())[-300:]}")


# ================================================================= small questions

def subst_q():
    head("(a) subst drives")
    free = [chr(c) + ":" for c in range(ord("D"), ord("Z") + 1) if not os.path.exists(chr(c) + ":\\")]
    made = []
    for d in free:
        if subprocess.run(["subst", d, str(BASE)], capture_output=True).returncode == 0:
            made.append(d)
    note("drive letters free, then how many subst accepted at once", f"{len(free)} free; {len(made)} mapped: {' '.join(made)}")
    for d in made:
        subprocess.run(["subst", d, "/d"], capture_output=True)
    # The drive points at BASE and the workspace folder is BASE/workspace, so cwd is W:/workspace and /workspace/x,
    # \\workspace\\x and the relative name all mean the same file.
    (WS / "x").write_text("marker-in-workspace")
    checks = {
        "python /workspace/x": [str(PY), "-c", "print(open('/workspace/x').read())"],
        "python relative x": [str(PY), "-c", "print(open('x').read())"],
        "node /workspace/x": ["node", "-e", "console.log(require('fs').readFileSync('/workspace/x','utf8'))"],
        "cmd \\workspace\\x": ["cmd", "/c", "type \\workspace\\x"],
        "powershell .NET /workspace/x": ["powershell", "-NoProfile", "-Command", "[IO.File]::ReadAllText('/workspace/x')"],
    }
    for label, argv in checks.items():
        show(f"{label} (cwd W:/workspace)", try_run(boxes["ac"], argv, cwd=WS, timeout=50))


def helper_q():
    head("(b) an asyncio helper that starts the container and is killed")
    hp = WS / "runner.py"
    worker = "import os,sys,time\nprint('WORKERPID', os.getpid(), flush=True)\nfor i in range(200):\n print('tick', i, flush=True)\n time.sleep(0.4)\n"
    hp.write_text(
        "import sys, json\n"
        "sys.path.insert(0, r'%s')\n" % str(SRC) +
        "from acbox import Box\n"
        "b = Box('wardroom.trial2.ac', caps=('wardroomTrial2Tools',))\n"
        "r = b.run([r'%s','-u','-c', %r], r'%s', json.loads(sys.argv[1]), timeout=60, stream=True)\n" % (str(PY), worker, str(seen(WS))) +
        "print('HELPER DONE', r.code, flush=True)\n")

    async def go():
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(hp), json.dumps(env()), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        ticks, wpid = [], None
        try:
            while len(ticks) < 4:
                line = await asyncio.wait_for(proc.stdout.readline(), 25)
                if not line:
                    break
                t = line.decode(errors="replace").strip()
                if t.startswith("WORKERPID"):
                    wpid = t.split()[1]
                elif t.startswith("tick"):
                    ticks.append(t)
        except asyncio.TimeoutError:
            ticks.append("(timed out)")

        def alive(pid):
            if not pid:
                return "no pid captured"
            out = subprocess.run(["tasklist", "/fi", f"PID eq {pid}", "/nh"], capture_output=True, text=True).stdout
            return "running" if pid in out else "gone"
        before = alive(wpid)
        proc.kill()
        await proc.wait()
        time.sleep(2)
        return wpid, ticks, before, alive(wpid)
    wpid, ticks, before, after = asyncio.run(go())
    note("worker pid / output streamed live before the kill", f"{wpid}: " + "; ".join(ticks))
    note("the sandboxed worker, before killing the helper / after", f"{before} / {after}")


def moved_file_q():
    head("(c) a file moved into the workspace keeping a shut-out access list")
    src = BASE / "locked.txt"
    src.write_text("dummy moved-in secret")
    # give it an owner-only, non-inherited ACL like a file lifted from the user's profile, then move it in
    icacls(src, "/inheritance:r", "/grant:r", f"*{USER_SID}:F", "/q")
    dest = WS / "moved.txt"
    shutil.move(str(src), str(dest))
    note("moved file ACL", subprocess.run(["icacls", str(dest)], capture_output=True, text=True).stdout.split("\n")[0])
    r = try_run(boxes["ac"], [str(PY), "-c", "print(open(r'moved.txt').read())"], cwd=WS, timeout=20)
    note("container reads the moved file (before fixing)", f"exit {r.code}: {' '.join(r.out.split())[-120:]}")
    icacls(dest, "/inheritance:e", "/q")        # re-enable inheritance from the workspace (no admin, no reset of owner)
    r = try_run(boxes["ac"], [str(PY), "-c", "print(open(r'moved.txt').read())"], cwd=WS, timeout=20)
    note("container reads it after re-enabling inheritance", f"exit {r.code}: {' '.join(r.out.split())[-120:]}")


def cleanup():
    head("Undo")
    cap = sid_text(capability(TOOLS_CAP))
    for d in (PYDIR, NODEDIR, BASE):
        revoke(d, cap)
    subprocess.run(["subst", DRIVE, "/d"], capture_output=True)
    for n, b in boxes.items():
        note(f"delete {n}", f"0x{b.delete():08x}")


for part in (setup, egress, desktop, git, subst_q, helper_q, moved_file_q, cleanup):
    section(part)
out = Path(r"C:\Users\Public\trial\summary.md")
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(f"## trial2 as {getpass.getuser()}\n" + "\n".join(summary) + "\n", encoding="utf-8")
say("SUMMARY WRITTEN")
os._exit(0)
