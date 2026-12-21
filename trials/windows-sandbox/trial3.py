"""Trial only (round 3): the two gates that decide whether native-Windows basic protection is safe enough to ship.
  A. the real desktop  -- can sandboxed code read it, or switch a thread back to it, despite a private desktop and the
     job's UI limits? and does an UNNAMED window station of its own close that off without administrator rights?
  B. the user's registry -- can sandboxed code read HKCU\\Environment and HKCU\\Software secrets (where API keys and
     tokens live)? is there any configuration that both runs the interpreters AND blocks those reads, without admin?
Plus C, a DPAPI dummy-blob fact. Every target is made and read OUTSIDE first (the control) so a failure inside is real.
Everything is set up and run as the current user. Nothing is changed in the user's real settings beyond dummy keys it
writes under HKCU and deletes again. usage: trial3.py            (parent)   /   trial3.py _station JOBS.json  (child)."""
from __future__ import annotations

import ctypes as C
import getpass
import json
import os
import shutil
import subprocess
import sys
import traceback
import winreg
from pathlib import Path

from acbox import Box, Result, capability, grant, revoke, sid_text, unnamed_station, private_desktop, private_station

SRC = Path(__file__).resolve().parent
LOCAL = Path(os.environ["LOCALAPPDATA"])
BASE = LOCAL / "WardroomTrial3"
WS = BASE / "workspace"
PYDIR = LOCAL / "Programs" / "Py3"
PY = PYDIR / "python.exe"
NODEDIR = BASE / "node"
DRIVE = "W:"
TOOLS_CAP = "wardroomTrial3Tools"
LPAC_MORE = ("registryRead", "lpacCom", "lpacInstrumentation", "lpacAppExperience", "lpacServicesManagement", "lpacCryptoServices")
USER_SID = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout.strip().split(",")[-1].strip('"')
HKCU_KEYS = ["Environment", r"Software\WardroomTrial", r"Software\Microsoft\Windows\CurrentVersion\Run",
             r"Software\Microsoft\Windows\CurrentVersion\Internet Settings", r"Software\Classes",
             r"Software\Microsoft\Office", r"Software\Google\Chrome", r"Keyboard Layout", r"Console", r"Network"]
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


def env(**more):
    ws, root, pf = seen(WS), os.environ["SystemRoot"], os.environ["ProgramFiles"]
    e = {"SystemRoot": root, "windir": root, "SystemDrive": "C:", "ComSpec": rf"{root}\system32\cmd.exe",
         "PATHEXT": ".COM;.EXE;.BAT;.CMD", "ProgramFiles": pf, "ProgramData": r"C:\ProgramData",
         "PATH": ";".join([seen(PYDIR), seen(PYDIR / "Scripts"), seen(NODEDIR), rf"{root}\system32", root,
                           rf"{root}\System32\WindowsPowerShell\v1.0"]),
         "TEMP": rf"{ws}\.tmp", "TMP": rf"{ws}\.tmp", "HOME": rf"{ws}\.home", "USERPROFILE": rf"{ws}\.home",
         "APPDATA": rf"{ws}\.home\AppData\Roaming", "LOCALAPPDATA": rf"{ws}\.home\AppData\Local",
         "PYTHONPATH": seen(BASE / "shim"), "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    return {**e, **more}


def try_run(box, argv, timeout=60, cwd=WS, **kw):
    try:
        return box.run(argv, seen(cwd), kw.pop("env", None) or env(), timeout=timeout, **kw)
    except OSError as x:
        return Result(-1, f"did not start: {x}", 0)


def probe(r) -> dict:
    line = [x for x in r.out.splitlines() if x.startswith("PROBE ")]
    return json.loads(line[-1][6:]) if line else {"ok": "?", "detail": " ".join(r.out.split())[-300:] or f"exit {r.code} timeout {r.timed_out}"}


def gate_argv(name, ctx=True):
    a = [str(PY), seen(WS / "gate.py"), name]
    return a + [seen(WS / "ctx.json")] if ctx else a


# ======================================================= the unnamed-station child (one process, one private station)

def station_child():
    jobs = json.load(open(sys.argv[2], encoding="utf-8"))
    boxname, caps, envd, cwd = jobs["box"], tuple(jobs["caps"]), jobs["env"], jobs["cwd"]
    try:
        desk, keep = unnamed_station(USER_SID, [sid_text(Box(boxname, profile=False, caps=caps).sid)])
    except OSError as e:
        print("STATION " + json.dumps({"made": False, "error": str(e)}), flush=True)
        os._exit(0)
    print("STATION " + json.dumps({"made": True, "desktop": desk}), flush=True)
    box = Box(boxname, profile=False, caps=caps)
    for label, argv in jobs["runs"]:
        try:
            r = box.run(argv, cwd, envd, timeout=40, desktop="d")        # "d" on the current (private) station
            p = [x for x in r.out.splitlines() if x.startswith("PROBE ")]
            detail = p[-1][6:] if p else json.dumps({"ok": "?", "detail": f"exit {r.code}: " + ' '.join(r.out.split())[-200:]})
        except OSError as x:
            detail = json.dumps({"ok": "?", "detail": f"did not start: {x}"})
        print(f"RUN {label} {detail}", flush=True)
    os._exit(0)


# ======================================================= setup

def write_secrets():
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
        winreg.SetValueEx(k, "WARDROOM_TRIAL_KEY", 0, winreg.REG_SZ, "dummy-api-key-value")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\WardroomTrial") as k:
        winreg.SetValueEx(k, "secret", 0, winreg.REG_SZ, "dummy-stored-token")

    class BLOB(C.Structure):
        _fields_ = [("n", C.c_uint32), ("p", C.c_void_p)]
    data = C.create_string_buffer(b"dummy-protected-content")
    i, o = BLOB(len(data) - 1, C.addressof(data)), BLOB()
    C.WinDLL("crypt32").CryptProtectData(C.byref(i), None, None, None, None, 1, C.byref(o))
    blob = bytes(C.string_at(o.p, o.n)).hex()
    (WS / "ctx.json").write_text(json.dumps({"dpapi": blob, "keys": HKCU_KEYS}), encoding="utf-8")
    note("dummy secrets written under HKCU and a DPAPI blob made", f"blob {len(blob)//2} bytes")


def setup():
    head("Setup (all as this user)")
    note("user / administrator", f"{getpass.getuser()} / {bool(C.windll.shell32.IsUserAnAdmin())}")
    for d in ("", ".tmp", ".home/AppData/Roaming", ".home/AppData/Local"):
        (WS / d).mkdir(parents=True, exist_ok=True)
    shutil.copytree(SRC / "shim", BASE / "shim")
    shutil.copytree(sys.base_prefix, PYDIR, ignore=shutil.ignore_patterns("__pycache__", "test", "Doc"))
    shutil.copytree(Path(os.path.realpath(shutil.which("node"))).parent, NODEDIR)
    for f in ("gate.py",):
        shutil.copy(SRC / f, WS / f)
    cap = sid_text(capability(TOOLS_CAP))
    boxes["ac"] = Box("wardroom.trial3.ac", caps=(TOOLS_CAP,))
    boxes["lpac_full"] = Box("wardroom.trial3.lpacfull", lpac=True, caps=(TOOLS_CAP, *LPAC_MORE))
    boxes["lpac_min"] = Box("wardroom.trial3.lpacmin", lpac=True, caps=(TOOLS_CAP,))
    for b in boxes.values():
        grant(WS, b.sid_str, "M")
    for d in (PYDIR, NODEDIR, BASE / "shim"):
        grant(d, cap, "RX")
    grant(BASE, cap, "(S,RA,RD,X)", inherit=False)
    r = subprocess.run(["subst", DRIVE, str(BASE)], capture_output=True, text=True)
    note("subst " + DRIVE, f"exit {r.returncode} {r.stdout}{r.stderr}")
    global mapped
    mapped = try_run(boxes["ac"], ["cmd", "/c", "ver"]).code == 0
    note("sandbox runs off the drive letter", mapped)
    write_secrets()


# ======================================================= controls (outside the sandbox)

def controls():
    head("Controls: each target made and reached from OUTSIDE (must succeed, or the inside result means nothing)")
    for name in ("where", "screen", "screen_switch", "reg_env", "reg_soft", "reg_scan", "dpapi", "net"):
        note(f"outside: {name}", probe(try_run(boxes["ac"], gate_argv(name), container=False, in_job=False)))


# ======================================================= Gate A: the desktop

def gate_desktop():
    head("Gate A -- the real desktop")
    helper = subprocess.Popen([sys.executable, str(SRC / "helper.py"), "window"], stdout=subprocess.PIPE, text=True)
    note("dummy green window on the interactive desktop", (helper.stdout.readline() or "").strip() or "none")

    note("--- plain AppContainer on the ordinary station, NO job (baseline)", "")
    for name in ("where", "screen", "screen_switch"):
        note(f"ac {name}", probe(try_run(boxes["ac"], gate_argv(name), container=True, in_job=False)))

    note("--- plain AppContainer, FULL job UI limits (0xFF: desktop, handles, clipboard, ...)", "")
    for name in ("where", "screen", "screen_switch", "open_winsta0"):
        note(f"ac {name} +jobUI", probe(try_run(boxes["ac"], gate_argv(name), container=True, in_job=True)))

    note("--- plain AppContainer on a PRIVATE DESKTOP (round-1 mechanism) + full job UI; can it switch back to Default?", "")
    try:
        desk = private_desktop("wrtrial3d", USER_SID, [boxes["ac"].sid_str])
        for name in ("where", "screen", "screen_switch", "open_winsta0"):
            note(f"ac {name} +privDesk", probe(try_run(boxes["ac"], gate_argv(name), container=True, in_job=True, desktop=desk)))
    except OSError as e:
        note("private desktop", repr(e))

    note("--- a NAMED private window station (expected to need admin)", "")
    try:
        d, keep = private_station("wrtrial3s", USER_SID, [boxes["ac"].sid_str])
        note("named station made", d)
    except OSError as e:
        note("named station", repr(e))

    note("--- an UNNAMED private window station of its own (the untested closer); do interpreters even run there?", "")
    jobs = {"box": "wardroom.trial3.ac", "caps": [TOOLS_CAP], "env": env(), "cwd": seen(WS),
            "runs": [["where", gate_argv("where")], ["screen", gate_argv("screen")],
                     ["screen_switch", gate_argv("screen_switch")], ["open_winsta0", gate_argv("open_winsta0")],
                     ["python-starts", [str(PY), "-c", "print('py-ok')"]],
                     ["node-starts", ["node", "-e", "console.log('node-ok')"]],
                     ["powershell-starts", ["powershell", "-NoProfile", "-Command", "'ps-ok'"]]]}
    jf = WS / "station_jobs.json"
    jf.write_text(json.dumps(jobs), encoding="utf-8")
    r = subprocess.run([sys.executable, str(SRC / "trial3.py"), "_station", str(jf)], capture_output=True, text=True, timeout=400)
    for line in r.stdout.splitlines():
        if line.startswith("STATION "):
            note("unnamed station created?", json.loads(line[8:]))
        elif line.startswith("RUN "):
            _, label, rest = line.split(" ", 2)
            try:
                note(f"unnamed station: {label}", json.loads(rest))
            except json.JSONDecodeError:
                note(f"unnamed station: {label}", rest)
    if r.stderr.strip():
        note("unnamed-station child stderr", r.stderr.strip()[-300:])
    helper.kill()


# ======================================================= Gate B: the user's registry

def gate_registry():
    head("Gate B -- the user's registry (HKCU secrets)")
    for b in ("ac", "lpac_full", "lpac_min"):
        starts = try_run(boxes[b], [str(PY), "-c", "print('py-ok')"], timeout=40)
        note(f"{b}: does python even start", f"exit {starts.code}: {' '.join(starts.out.split())[-120:]}")
        for name in ("reg_env", "reg_soft", "reg_scan"):
            note(f"{b}: {name}", probe(try_run(boxes[b], gate_argv(name), timeout=40)))


# ======================================================= Gate C: DPAPI

def gate_dpapi():
    head("Gate C -- DPAPI (a protected blob, as browsers and the credential store use)")
    for b in ("ac", "lpac_full"):
        note(f"{b}: decrypt the dummy blob", probe(try_run(boxes[b], gate_argv("dpapi"), timeout=40)))


# ======================================================= cleanup

def cleanup():
    head("Undo")
    cap = sid_text(capability(TOOLS_CAP))
    for d in (PYDIR, NODEDIR, BASE):
        try:
            revoke(d, cap)
        except OSError:
            pass
    subprocess.run(["subst", DRIVE, "/d"], capture_output=True)
    for n, b in boxes.items():
        note(f"delete {n}", f"0x{b.delete():08x}")
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, "WARDROOM_TRIAL_KEY")
    except OSError:
        pass
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, r"Software\WardroomTrial")
    except OSError:
        pass


boxes: dict[str, Box] = {}

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "_station":
        station_child()
    for part in (setup, controls, gate_desktop, gate_registry, gate_dpapi, cleanup):
        section(part)
    out = Path(r"C:\Users\Public\trial\summary.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(f"## trial3 (gates) as {getpass.getuser()}\n" + "\n".join(summary) + "\n", encoding="utf-8")
    say("SUMMARY WRITTEN")
    os._exit(0)
