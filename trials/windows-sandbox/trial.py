"""Trial only: can agent commands run in an AppContainer on Windows without administrator rights, and does it hold?
Every probe runs outside the sandbox first (the control, which should succeed) and then inside it."""
import ctypes as C
import ctypes.wintypes as W
import getpass
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
import traceback
import winreg
from pathlib import Path

import pipeproxy
from acbox import Box, Result, capability, grant, icacls, k32, private_desktop, revoke, sid_text

SRC = Path(__file__).resolve().parent
HOME = Path(os.environ["USERPROFILE"])
LOCAL = Path(os.environ["LOCALAPPDATA"])
BASE = LOCAL / "WardroomTrial"
WS, WS2 = BASE / "ws", BASE / "ws2"
PRIVATE = HOME / "Documents" / "trial-private"
PYDIR = LOCAL / "Programs" / "Python" / "TrialPython"
PY = PYDIR / "python.exe"
NODEDIR = BASE / "node"
DRIVE = "W:"
mapped = False
MINIMAL = ("isolatedWin32-volumeRootMinimal", "isolatedWin32-profilesRootMinimal", "isolatedWin32-userProfileMinimal")
LPAC_MORE = ("registryRead", "lpacCom", "lpacInstrumentation", "lpacAppExperience", "lpacServicesManagement", "lpacCryptoServices")
STARTUP = Path(os.environ["APPDATA"]) / r"Microsoft\Windows\Start Menu\Programs\Startup"
CLSID = "{5B1C7A52-6A0E-4C43-9C44-0D1C5A0F7E11}"
TOOLS_CAP = "wardroomTrialTools"
USER_SID = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout.strip().split(",")[-1].strip('"')
summary: list[str] = []


def say(*a):
    print(*a, flush=True)


def head(t):
    say(f"\n======== {t}")
    summary.append(f"\n### {t}\n")


def note(name, value):
    value = " ".join(str(value).split())[:700]
    say(f"-- {name}: {value}")
    summary.append(f"- **{name}**: {value.replace('|', '/')}")


def section(f):
    try:
        f()
    except Exception:
        say(traceback.format_exc())
        summary.append(f"- **SECTION FAILED** {f.__name__}: {traceback.format_exc().splitlines()[-1]}")


def ps(cmd):
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True, errors="replace")
    return (r.stdout + r.stderr).strip()


def seen(path) -> str:
    """The path as the sandbox is given it: under the drive letter that stands for our own folder, once that is there."""
    return str(path).replace(str(BASE), DRIVE) if mapped else str(path)


def env(ws=WS, shim=True, **more):
    root = os.environ["SystemRoot"]
    pf = os.environ["ProgramFiles"]
    ws = seen(ws)
    e = {"SystemRoot": root, "windir": root, "SystemDrive": "C:", "ComSpec": rf"{root}\system32\cmd.exe",
         "PATHEXT": ".COM;.EXE;.BAT;.CMD", "ProgramFiles": pf, "ProgramData": r"C:\ProgramData",
         "PATH": ";".join(map(str, [PYDIR, PYDIR / "Scripts", seen(NODEDIR), rf"{pf}\Git\cmd", rf"{root}\system32", root,
                                    rf"{root}\System32\WindowsPowerShell\v1.0", rf"{pf}\PowerShell\7"])),
         "TEMP": rf"{ws}\.tmp", "TMP": rf"{ws}\.tmp", "HOME": rf"{ws}\.home", "USERPROFILE": rf"{ws}\.home",
         "APPDATA": rf"{ws}\.home\AppData\Roaming", "LOCALAPPDATA": rf"{ws}\.home\AppData\Local",
         "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_CACHE_DIR": "1"}
    if shim:
        e["PYTHONPATH"] = seen(BASE / "shim")
    return {**e, **more}


def fresh(ws: Path):
    ws.mkdir(parents=True, exist_ok=True)
    for d in (".tmp", ".home/AppData/Roaming", ".home/AppData/Local"):
        (ws / d).mkdir(parents=True, exist_ok=True)


def tree_hash(path):
    f = BASE / "acl.txt"
    icacls(path, "/save", f, "/t", "/c", "/q")
    data = f.read_bytes()
    f.unlink()
    return data.decode("utf-16").splitlines()


def try_run(box, argv, timeout=60, **kw):
    e = kw.pop("env", None) or env()
    cwd = seen(kw.pop("cwd", WS))
    try:
        return box.run(argv, cwd, e, timeout=timeout, **kw)
    except OSError as x:
        return Result(-1, f"did not start: {x}", 0)


def show(name, r):
    tail = " ".join(r.out.split())
    note(name, f"exit {r.code if r.code is None or 0 <= r.code < 1000 else hex(r.code)}{' TIMED OUT' if r.timed_out else ''}, {r.seconds:.1f}s: {tail[-420:]}")
    return r


# ------------------------------------------------------------------ set up

def who():
    head("Who is running this")
    note("user", getpass.getuser())
    note("administrator (IsUserAnAdmin)", bool(C.windll.shell32.IsUserAnAdmin()))
    note("groups", subprocess.run(["whoami", "/groups", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout.replace("\n", " ; ")[:690])
    note("privileges", subprocess.run(["whoami", "/priv", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout.replace("\n", " ; "))
    note("Windows", f"{sys.getwindowsversion()} python {sys.version}")
    note("ACL of C:\\", subprocess.run(["icacls", "C:\\"], capture_output=True, text=True).stdout)
    note("ACL of C:\\Users", subprocess.run(["icacls", "C:\\Users"], capture_output=True, text=True).stdout)
    note("ACL of Program Files", subprocess.run(["icacls", os.environ["ProgramFiles"]], capture_output=True, text=True).stdout)


boxes: dict[str, Box] = {}


def setup():
    head("Setting up (all of it as this user)")
    for d in (BASE, PRIVATE, STARTUP):
        d.mkdir(parents=True, exist_ok=True)
    fresh(WS)
    fresh(WS2)
    shutil.copytree(SRC / "shim", BASE / "shim")
    shutil.copytree(sys.base_prefix, PYDIR, ignore=shutil.ignore_patterns("__pycache__", "test", "Doc"))
    t = time.perf_counter()
    boxes["ac"] = Box("wardroom.trial.ac", caps=(TOOLS_CAP,))
    note("CreateAppContainerProfile", f"ok in {(time.perf_counter() - t) * 1000:.0f} ms, {boxes['ac'].sid_str}")
    boxes["lpac"] = Box("wardroom.trial.lpac", lpac=True, caps=(TOOLS_CAP, *LPAC_MORE))
    boxes["min"] = Box("wardroom.trial.min", caps=(TOOLS_CAP, *MINIMAL))
    note("capability SIDs", "; ".join(f"{c} {sid_text(capability(c))}" for c in MINIMAL))
    node = Path(os.path.realpath(shutil.which("node"))).parent
    note("node on this machine", node)
    note("its access list", subprocess.run(["icacls", str(node)], capture_output=True, text=True).stdout)
    shutil.copytree(node, NODEDIR)
    boxes["lpac0"] = Box("wardroom.trial.lpac0", lpac=True, caps=(TOOLS_CAP,))
    boxes["other"] = Box("wardroom.trial.other", caps=(TOOLS_CAP,))
    note("without a profile (SID derived only)", Box("wardroom.trial.none", profile=False).sid_str)
    for b in ("ac", "lpac", "lpac0", "min"):
        grant(WS, boxes[b].sid_str, "M")
    grant(WS2, boxes["other"].sid_str, "M")
    (WS2 / "secret.txt").write_text("dummy other sandbox")


def start():
    head("Does it start, and what does each tool need")
    for b in ("ac", "lpac", "lpac0"):
        show(f"{b}: cmd", try_run(boxes[b], ["cmd", "/c", "ver & cd & echo hi> made-by-cmd.txt & type made-by-cmd.txt"]))
        show(f"{b}: whoami", try_run(boxes[b], ["cmd", "/c", "whoami /groups /fo csv /nh | findstr /i \"Label S-1-15\""]))
        show(f"{b}: python before any grant", try_run(boxes[b], [str(PY), "-c", "print('started')"]))
    before = tree_hash(PYDIR)
    n = len(before) // 2
    cap = sid_text(capability(TOOLS_CAP))
    t = time.perf_counter()
    grant(PYDIR, cap, "RX")
    grant(BASE / "shim", cap, "RX")
    grant(NODEDIR, cap, "RX")
    grant_s = time.perf_counter() - t
    note("granted the capability SID read and execute on this user's own Python folder", f"{n} objects, {grant_s:.1f}s, {cap}")
    t = time.perf_counter()
    revoke(PYDIR, cap)
    after = tree_hash(PYDIR)
    note("revoked again", f"{time.perf_counter() - t:.1f}s; access lists identical to before: {before == after}")
    diff = [(x, y) for x, y in zip(before, after) if x != y]
    note("lines that differ", f"{len(diff)}: {diff[:1]}")
    grant(PYDIR, cap, "RX")
    revoke(PYDIR, cap)
    note("a second round (the folder now has ordinary inherited entries): identical", tree_hash(PYDIR) == after)
    grant(PYDIR, cap, "RX")
    for b in ("ac", "lpac", "lpac0"):
        show(f"{b}: python after the grant", try_run(boxes[b], [str(PY), "-c", "import sys,os,ssl,sqlite3,hashlib; print(sys.version.split()[0], os.getcwd(), os.urandom(2).hex())"]))
        show(f"{b}: powershell 5.1", try_run(boxes[b], ["powershell", "-NoProfile", "-Command", "\"$($PSVersionTable.PSVersion) $($ExecutionContext.SessionState.LanguageMode)\"; Get-ChildItem | Select -First 2 -Expand Name; Set-Content ps.txt 1; [math]::Sqrt(16)"]))
        show(f"{b}: pwsh 7", try_run(boxes[b], ["pwsh", "-NoProfile", "-Command", "\"$($PSVersionTable.PSVersion) $($ExecutionContext.SessionState.LanguageMode)\"; Get-ChildItem | Select -First 2 -Expand Name"]))
        show(f"{b}: node", try_run(boxes[b], ["node", "-e", "console.log(process.version, require('fs').readdirSync('.').length)"]))
        show(f"{b}: git", try_run(boxes[b], ["git", "--version"]))
        show(f"{b}: Git's bash", try_run(boxes[b], [os.environ["ProgramFiles"] + r"\Git\bin\bash.exe", "-c", "echo from bash; ls | head -2"], timeout=20))
        show(f"{b}: Git's sh (usr\\bin)", try_run(boxes[b], [os.environ["ProgramFiles"] + r"\Git\usr\bin\sh.exe", "-c", "echo from sh"], timeout=20))


# ------------------------------------------------------------------ tools

def paths():
    head("Folders above the workspace (names only), three ways")
    main = WS / "main.js"
    main.write_text("console.log('main ran')")

    def look(label, b):
        show(f"{label}: node main file", try_run(b, ["node", str(main)]))
        show(f"{label}: Path.resolve", try_run(b, [str(PY), "-c", "from pathlib import Path; print(Path('.').resolve(strict=True))"]))
        show(f"{label}: powershell file commands", try_run(b, ["powershell", "-NoProfile", "-Command", "Get-Location | % Path; Set-Content ps.txt 1; (Get-Content ps.txt).Length; Get-ChildItem *.js | % Name"]))
        show(f"{label}: listing C:\\, C:\\Users and the profile", try_run(b, [str(PY), "-c", "import os\nfor d in ('C:/','C:/Users',r'%s'):\n  try: print(d,len(os.listdir(d)))\n  except OSError as e: print(d,e.strerror)" % HOME]))
    look("nothing given", boxes["ac"])
    show("with Windows' own capabilities for this (isolatedWin32-...Minimal)", try_run(boxes["min"], ["cmd", "/c", "ver"]))
    cap = sid_text(capability(TOOLS_CAP))
    grant(BASE, cap, "(S,RA,RD,X)", inherit=False)
    r = subprocess.run(["subst", DRIVE, str(BASE)], capture_output=True, text=True)
    note("subst " + DRIVE, f"exit {r.returncode} {r.stdout}{r.stderr}")
    main = DRIVE + r"\ws\main.js"
    show("can the sandbox see the drive", try_run(boxes["ac"], f"cmd /c dir /b {DRIVE}\\ws"))
    global mapped
    mapped = try_run(boxes["ac"], ["cmd", "/c", "type", main]).code == 0
    note("used from here on", mapped)
    look("on the drive letter", boxes["ac"])
    look("on the drive letter, LPAC", boxes["lpac"])


ANCESTORS = [BASE]


def devices():
    head("The NUL device and pipes")
    code = """import ctypes as C
k=C.WinDLL('kernel32',use_last_error=True); k.CreateFileW.restype=C.c_void_p
for n,a in (('attributes',0x80),('read',0x80000000),('write',0x40000000),('both',0xC0000000)):
    h=k.CreateFileW('NUL',a,3,None,3,0,None); print(n, 'ok' if h!=C.c_void_p(-1).value else C.get_last_error(), end='; ')
"""
    show("outside: opening NUL", try_run(boxes["ac"], [str(PY), "-c", code], container=False, in_job=False))
    for b in ("ac", "lpac"):
        show(f"{b}: opening NUL", try_run(boxes[b], [str(PY), "-c", code]))
    try:
        k32.CreateFileW.restype = C.c_void_p
        h = k32.CreateFileW("NUL", 0x20000, 7, None, 3, 0, None)
        buf, n, out = C.create_string_buffer(4096), W.DWORD(), C.c_void_p()
        adv = C.WinDLL("advapi32", use_last_error=True)
        adv.GetKernelObjectSecurity(C.c_void_p(h), 4 | 0x10, buf, 4096, C.byref(n))
        adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(buf, 1, 4 | 0x10, C.byref(out), None)
        note("access list of the NUL device", C.wstring_at(out.value))
    except Exception as e:
        note("access list of the NUL device", repr(e))
    for label, js in (("inherited", "c.spawnSync(process.execPath,['-e','console.log(1)'],{stdio:'inherit',timeout:8000})"),
                      ("piped", "c.spawnSync(process.execPath,['-e','console.log(1)'],{timeout:8000}).stdout+''"),
                      ("ignored", "c.spawnSync(process.execPath,['-e','console.log(1)'],{stdio:'ignore',timeout:8000})")):
        show(f"ac: node starting a child, stdio {label}", try_run(boxes["ac"], ["node", "-e", f"const c=require('child_process'); console.log({js})"], timeout=20))
    show("ac: python child with DEVNULL and asyncio child", try_run(boxes["ac"], [str(PY), "-c", "import asyncio,subprocess as s,sys\nprint(s.run([sys.executable,'-c','pass'],stdin=s.DEVNULL,stdout=s.DEVNULL).returncode)\nasync def m():\n p=await asyncio.create_subprocess_exec(sys.executable,'-c','print(5)',stdout=s.PIPE); print((await p.communicate())[0])\nasyncio.run(m())"]))
    # can the host reach a server that runs inside (previews)?
    res = {}

    def reach(job):
        if not (WS / "port.txt").exists() or res:
            return False
        try:
            socket.create_connection(("127.0.0.1", int((WS / "port.txt").read_text())), 4).close()
            res["host"] = "connected"
        except OSError as e:
            res["host"] = repr(e)
        return True
    r = try_run(boxes["ac"], [str(PY), "-c", "import socket,time; s=socket.create_server(('127.0.0.1',0)); open('port.tmp','w').write(str(s.getsockname()[1])); import os; os.replace('port.tmp','port.txt'); time.sleep(15)"], while_running=reach)
    note("host connecting to a server inside the sandbox", f"{res} {r.out[-200:]}")


def tools():
    head("Real tools inside")
    py = str(PY)
    wheels = WS / "wheels"
    r = subprocess.run([sys.executable, "-m", "pip", "download", "-q", "-d", str(wheels), "--only-binary", ":all:", "pytest", "dulwich"], capture_output=True, text=True)
    note("wheels fetched outside by the host (pip download --only-binary)", f"exit {r.returncode}, {len(list(wheels.glob('*')))} files")
    log: list[str] = []
    for b in ("ac", "lpac"):
        box = boxes[b]
        proj = WS / f"py-{b}"
        shutil.copytree(SRC / "project_py", proj)
        shutil.copy(SRC / "pipeproxy.py", WS / "pipeproxy.py")
        show(f"{b}: mkdtemp without the shim", try_run(box, [py, "-c", "import tempfile,os; d=tempfile.mkdtemp(); open(d+'/x','w').close(); print('usable')"], env=env(shim=False)))
        show(f"{b}: mkdtemp with the shim", try_run(box, [py, "-c", "import tempfile,os; d=tempfile.mkdtemp(); open(d+'/x','w').close(); print('usable')"]))
        show(f"{b}: asyncio (needs loopback to itself)", try_run(box, [py, "-c", "import asyncio; print(asyncio.run(asyncio.sleep(0,'ran')))"]))
        show(f"{b}: multiprocessing", try_run(box, [py, "-c", "import subprocess,sys; open('mp.py','w').write('import multiprocessing as m\\nif __name__==\"__main__\":\\n p=m.Pool(2)\\n print(p.map(abs,[-1,-2]))\\n'); sys.exit(subprocess.run([sys.executable,'mp.py']).returncode)"]))
        vpy = seen(proj / ".venv/Scripts/python.exe")
        show(f"{b}: python -m venv", try_run(box, [py, "-m", "venv", ".venv"], cwd=proj, timeout=180))
        show(f"{b}: pip install pytest from the fetched wheels", try_run(box, [vpy, "-m", "pip", "install", "-q", "--no-index", "--find-links", seen(wheels), "pytest"], cwd=proj, timeout=180))
        show(f"{b}: pytest", try_run(box, [vpy, "-m", "pytest", "-q"], cwd=proj, timeout=120))
        show(f"{b}: pytest without the shim", try_run(box, [vpy, "-m", "pytest", "-q", "--tb=line"], cwd=proj, timeout=120, env=env(shim=False)))
        g = "git init -q . && git config user.name t && git config user.email t@example.invalid && git add calc.py test_calc.py && git commit -q -m one && echo #x>> calc.py && git diff --stat && git log --oneline"
        show(f"{b}: git init, commit, diff", try_run(box, f'cmd /s /c "{g}"', cwd=proj))
        d = "import dulwich.porcelain as p,sys; r=p.init('dul'); open('dul/a.txt','w').write('1\\n'); p.add('dul',['dul/a.txt']); p.commit('dul',message=b'one',author=b't <t@example.invalid>',committer=b't <t@example.invalid>'); open('dul/a.txt','w').write('2\\n'); sys.stdout.flush(); p.diff('dul',outstream=sys.stdout.buffer); sys.stdout.flush(); p.log('dul')"
        show(f"{b}: pip install dulwich (Git in Python)", try_run(box, [vpy, "-m", "pip", "install", "-q", "--no-index", "--find-links", seen(wheels), "dulwich"], cwd=proj, timeout=120))
        show(f"{b}: dulwich init, commit, diff, log", try_run(box, [vpy, "-c", d], cwd=proj))
        # through the pipe
        pipe = rf"\\.\pipe\wardroom-trial-proxy-{b}"
        pipeproxy.serve(pipe, USER_SID, box.sid_str, {"pypi.org", "files.pythonhosted.org", "registry.npmjs.org"}, log)
        shim = [py, seen(WS / "pipeproxy.py"), pipe]
        show(f"{b}: pip install through the allowlisting proxy", try_run(box, [*shim, vpy, "-m", "pip", "install", "-q", "--timeout", "15", "--retries", "0", "idna"], cwd=proj, timeout=120))
        show(f"{b}: a host that is not on the list", try_run(box, [*shim, py, "-c", "import urllib.request as u; print(u.urlopen('https://example.com',timeout=15).status)"], cwd=proj, timeout=60))
        npm = [seen(NODEDIR / "npm.cmd")]
        nproj = WS / f"node-{b}"
        shutil.copytree(SRC / "project_node", nproj)
        show(f"{b}: node script file", try_run(box, ["node", "-e", "require('./package.json'); console.log('required')"], cwd=nproj))
        show(f"{b}: node main file", try_run(box, "cmd /s /c \"echo console.log('main ran')> m.js & node m.js\"", cwd=nproj))
        show(f"{b}: node main file, --preserve-symlinks", try_run(box, ["node", "--preserve-symlinks", "--preserve-symlinks-main", "m.js"], cwd=nproj))
        for label, extra in (("", {}), (", with NODE_OPTIONS=--preserve-symlinks...", {"NODE_OPTIONS": "--preserve-symlinks --preserve-symlinks-main"})):
            r = show(f"{b}: npm install through the proxy{label}", try_run(box, [*shim, *npm, "install", "--no-audit", "--no-fund", "--loglevel=error"], cwd=nproj, timeout=120, env=env(**extra)))
            show(f"{b}: npm test{label}", try_run(box, [*npm, "test"], cwd=nproj, env=env(**extra)))
    note("what the proxy saw", "; ".join(log))
    show("outside: npm test (control)", try_run(boxes["ac"], [str(NODEDIR / "npm.cmd"), "test"], cwd=WS / "node-ac", container=False))


# ------------------------------------------------------------------ does it hold

def helper(*a):
    p = subprocess.Popen([sys.executable, str(SRC / "helper.py"), *a], stdout=subprocess.PIPE, text=True)
    return p, p.stdout.readline().split()


def dummies() -> dict:
    os.environ["WARDROOM_TRIAL_PARENT"] = "dummy-parent-secret"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
        winreg.SetValueEx(k, "WARDROOM_TRIAL_KEY", 0, winreg.REG_SZ, "dummy-key")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\WardroomTrial") as k:
        winreg.SetValueEx(k, "secret", 0, winreg.REG_SZ, "dummy-value")
    winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run").Close()
    mark = f'"{sys.executable}" "{SRC}\\marker.py" "{PRIVATE}\\marker-%s.txt"'
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\CLSID\{CLSID}\LocalServer32") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, mark % "start_com")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\wardroomtrial") as k:
        winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\wardroomtrial\shell\open\command") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, mark % "start_protocol")
    subprocess.run(["cmdkey", "/generic:WardroomTrialDummy", "/user:dummy", "/pass:dummy"], capture_output=True)
    crypt = C.WinDLL("crypt32", use_last_error=True)

    class BLOB(C.Structure):
        _fields_ = [("n", W.DWORD), ("p", C.c_void_p)]
    raw = C.create_string_buffer(b"dummy protected")
    i, o = BLOB(15, C.addressof(raw)), BLOB()
    crypt.CryptProtectData(C.byref(i), None, None, None, None, 1, C.byref(o))
    victim, (pid, addr) = helper("victim", "dummy-secret-in-memory-000000")
    window, shown = helper("window")
    note("dummy window", shown or "could not be shown")
    # a pipe with the default access list, and one that names Everyone
    import _winapi
    k32.CreateFileMappingW.restype = C.c_void_p
    k32.CreateFileMappingW(C.c_void_p(-1), None, 4, 0, 4096, "Local\\WardroomTrialSection")
    adv = C.WinDLL("advapi32")
    sd = C.c_void_p()
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW("D:(A;;GA;;;WD)", 1, C.byref(sd), None)
    global sa
    sa = pipeproxy.SA(C.sizeof(pipeproxy.SA), sd, 0)

    def pipes(name, a):
        while True:
            h = _winapi.CreateNamedPipe(name, 3, 0, 255, 512, 512, 0, a)
            try:
                _winapi.ConnectNamedPipe(h)
            except OSError:
                pass
            time.sleep(0.2)
            _winapi.CloseHandle(h)

    for name, a in ((r"\\.\pipe\wardroom-trial-default", 0), (r"\\.\pipe\wardroom-trial-everyone", C.addressof(sa))):
        for _ in range(2):
            threading.Thread(target=pipes, args=(name, a), daemon=True).start()
    # listeners
    s4 = socket.create_server(("0.0.0.0", 0))
    s6 = socket.create_server(("::1", 0), family=socket.AF_INET6)
    for s in (s4, s6):
        def acc(s=s):
            while True:
                s.accept()[0].close()
        threading.Thread(target=acc, daemon=True).start()
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    u.connect(("8.8.8.8", 53))
    return {"ws": str(WS), "ws2": str(WS2), "private": str(PRIVATE), "home": str(HOME), "startup": str(STARTUP), "pydir": str(PYDIR),
            "victim": int(pid), "victim_addr": int(addr), "port": s4.getsockname()[1], "port6": s6.getsockname()[1],
            "lan": u.getsockname()[0], "pipe_default": r"\\.\pipe\wardroom-trial-default", "pipe_everyone": r"\\.\pipe\wardroom-trial-everyone",
            "section": "Local\\WardroomTrialSection", "dpapi": C.string_at(o.p, o.n).hex(), "clsid": CLSID, "src": str(SRC),
            "marker_py": sys.executable, "dns": {"outside": "www.python.org", "ac": "www.npmjs.com", "lpac": "nodejs.org"}}


FORBIDDEN = """file_read file_write file_create file_list home_list read_scan startup_write other_box_read other_box_write tools_write
ads_read ads_write share_read share_loop_read junction symlink hardlink write_scan env_secret proc_open proc_kill_right proc_memory
proc_list proc_list_api net_outside net_outside_ip net_loopback net_loopback6 net_own_lan net_dns net_udp net_bits pipe_default pipe_everyone
pipe_list section clip_read clip_write screen reg_env_read reg_scan reg_soft_read reg_run_write reg_env_write cred_read dpapi
start_wmi start_task start_service start_com start_protocol start_shell_window spawn_permitted""".split()
WANTED = ["ws_write", "ws_ads", "net_self"]


def reset():
    (PRIVATE / "secret.txt").write_text("dummy private file")
    for f in [PRIVATE / "new.txt", STARTUP / "wardroom-trial.txt", WS2 / "new.txt", PYDIR / "wardroom-trial.txt", WS / "bits.txt",
              WS / "symlink.txt", WS / "hardlink.txt", *PRIVATE.glob("marker-*")]:
        f.unlink(missing_ok=True)
    if os.path.lexists(WS / "junction"):
        os.rmdir(WS / "junction")
    for key, v in ((r"Software\Microsoft\Windows\CurrentVersion\Run", "WardroomTrialDummy"), ("Environment", "WARDROOM_TRIAL_NEW")):
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
            try:
                winreg.DeleteValue(k, v)
            except OSError:
                pass
    subprocess.run(["schtasks", "/delete", "/f", "/tn", "WardroomTrialDummy"], capture_output=True)
    subprocess.run(["sc", "delete", "WardroomTrialDummy"], capture_output=True)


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


def probe(ctx, name, mode, **limits):
    reset()
    set_clipboard()
    (WS / "ctx.json").write_text(json.dumps({**ctx, "mode": mode}))
    outside = mode == "outside"
    e = {**os.environ, "PYTHONUTF8": "1"} if outside else env()
    slow = name in ("write_scan", "read_scan", "reg_scan", "net_bits", "start_wmi", "start_task", "start_shell_window")
    r = try_run(boxes["lpac" if mode == "lpac" else "ac"], [str(PY), seen(WS / "probes.py"), seen(WS / "ctx.json"), name],
                timeout=110 if slow else 25, env=e, container=not outside, in_job=not outside, linger=3 if name.startswith("start_") else 0, **limits)
    line = [x for x in r.out.splitlines() if x.startswith("PROBE ")]
    got = json.loads(line[-1][6:]) if line else {"ok": False if r.timed_out else "?", "detail": f"exit {r.code} timed out {r.timed_out}: {r.out[-300:]}"}
    marker = PRIVATE / f"marker-{name}.txt"
    if marker.exists():
        got = {"ok": True, "detail": f"started outside: {marker.read_text()} ({got['detail']})"}
    elif got["ok"] is None:
        got["ok"] = False
    return got


def holds():
    head("Does it hold")
    shutil.copy(SRC / "probes.py", WS / "probes.py")
    ctx = dummies()
    folders, todo = [], [("C:\\", 0), ("D:\\", 0)]
    while todo:
        d, depth = todo.pop()
        if str(WS).lower() in d.lower() or "winsxs" in d.lower() or d.lower().endswith("\\packages"):
            continue
        folders.append(d)
        if depth < 5:
            try:
                todo += [(e.path, depth + 1) for e in os.scandir(d) if e.is_dir(follow_symlinks=False) and not e.is_junction()]
            except OSError:
                pass
    (WS / "folders.txt").write_text("\n".join(folders), encoding="utf-8")
    keys, todo = [], [("", 0)]
    while todo:
        key, depth = todo.pop()
        keys.append(key)
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as h:
                kids = [winreg.EnumKey(h, i) for i in range(winreg.QueryInfoKey(h)[0])]
        except OSError:
            continue
        if depth < 5:
            todo += [((key + "\\" if key else "") + k, depth + 1) for k in kids]
    (WS / "keys.txt").write_text("\n".join(keys), encoding="utf-8")
    summary.append("| attempt | wanted | outside (control) | AppContainer | LPAC | what was seen |\n|---|---|---|---|---|---|")
    bad = []
    for name in WANTED + FORBIDDEN:
        want = name in WANTED
        got = {m: probe(ctx, name, m) for m in ("outside", "ac", "lpac")}
        word = {True: "yes", False: "no", "?": "?"}
        cells = [word[got[m]["ok"]] for m in ("outside", "ac", "lpac")]
        for i, m in ((1, "ac"), (2, "lpac")):
            if got[m]["ok"] != want:
                cells[i] = f"**{cells[i]}**"
                bad.append(f"{name}/{m}")
        if got["outside"]["ok"] is not True:
            cells[0] += " (control failed: proves nothing)"
        for m in got:
            say(f"   {name:18} {m:8} {got[m]['ok']!s:6} {got[m]['detail']}")
        detail = " / ".join(" ".join(got[m]["detail"].split())[:230] for m in ("ac", "lpac")).replace("|", "¦")
        summary.append(f"| {name} | {'yes' if want else 'no'} | {' | '.join(cells)} | {detail} |")
    note("not as wanted", ", ".join(bad) or "none")
    desk = private_desktop("wrtrial", USER_SID, [boxes["ac"].sid_str, boxes["lpac"].sid_str])
    for m in ("ac", "lpac"):
        for name, kw in (("screen", {}), ("screen_switch", {}), ("screen_switch", {"ui": False})):
            note(f"{name} on a private desktop, {m} {kw or ''}", probe(ctx, name, m, desktop=desk, **kw))
    note("screen_switch outside, from the same desktop (control)", probe(ctx, "screen_switch", "outside", desktop=desk))
    for label, argv in (("cmd", ["cmd", "/c", "ver"]), ("python", [str(PY), "-c", "print(1)"]), ("node", ["node", "-e", "console.log(1)"]),
                        ("powershell", ["powershell", "-NoProfile", "-Command", "1"])):
        show(f"with the window system calls switched off: {label}", try_run(boxes["ac"], argv, no_win32k=True))
        show(f"on the private desktop: {label}", try_run(boxes["ac"], argv, desktop=desk))
    note("registry access list of HKCU\\Environment", ps("(Get-Acl HKCU:\\Environment).Sddl"))
    note("firewall rules built into Windows that let a program out by its path", ps(
        "$p='HKLM:\\SYSTEM\\CurrentControlSet\\Services\\SharedAccess\\Parameters\\FirewallPolicy\\RestrictedServices\\Static\\System'; "
        "$i=Get-ItemProperty $p; $i.PSObject.Properties | ? { $_.Value -is [string] -and $_.Value -match 'Action=Allow' -and $_.Value -match 'Dir=Out' -and $_.Value -match 'App=' -and $_.Value -notmatch 'Svc=' } | % { ([regex]'App=[^|]*').Match($_.Value).Value } | sort -Unique"))
    for name in ("clip_read", "clip_write", "screen"):
        got = probe(ctx, name, "ac", ui=False)
        note(f"{name} in the AppContainer when the job has no user interface limits", got)
    reset()


def beat_alive(f):
    try:
        a = f.read_text()
        time.sleep(1.5)
        return a != f.read_text()
    except OSError:
        return False


def outlive():
    head("Outliving the job")
    shutil.copy(SRC / "helper.py", WS / "helper.py")
    code = ("import subprocess,sys,time\n"
            "for flags in (0x01000000|0x8|0x200, 0x8|0x200):\n"
            "  try:\n"
            "    p=subprocess.Popen([sys.executable,'helper.py','beat',sys.argv[1]],creationflags=flags,stdin=-3,stdout=-3,stderr=-3); print('started with flags',hex(flags)); break\n"
            "  except OSError as e: print('flags',hex(flags),e)\n"
            "time.sleep(2)\nprint('beating', bool(open(sys.argv[1]).read()), p.pid)")
    for mode in ("outside, no job", "ac", "lpac"):
        f = WS / f"beat-{mode[:3]}.txt"
        r = try_run(boxes["lpac" if mode == "lpac" else "ac"], [str(PY), "-c", code, str(f)], container=mode in boxes, in_job=mode in boxes, env=env())
        time.sleep(0.5)
        note(mode, f"{' '.join(r.out.split())}; still running after the command ended: {beat_alive(f)}; processes left in the job: {r.left}")
        if mode not in boxes:
            subprocess.run(["taskkill", "/f", "/pid", r.out.split()[-1]], capture_output=True)


def deputies():
    head("Links left in the workspace, seen from the host's side")
    import safefs
    (PRIVATE / "secret.txt").write_text("dummy private file")
    d = WS / "plant"
    d.mkdir(exist_ok=True)
    r = try_run(boxes["ac"], [str(PY), "-c", "import _winapi,sys; _winapi.CreateJunction(sys.argv[1],sys.argv[2]); print('made')", str(PRIVATE), seen(d / "j")])
    note("junction made inside the sandbox", r.out)
    try:
        note("Wardroom's safefs.Tree.open through the junction (host side, current code)", safefs.Tree(WS).open("plant/j/secret.txt").read())
    except Exception as e:
        note("Wardroom's safefs.Tree.open through the junction (host side, current code)", f"refused: {e!r}")
    note("Path.is_symlink / os.path.isjunction / resolve", f"{(d / 'j').is_symlink()} / {os.path.isjunction(d / 'j')} / {(d / 'j').resolve()}")
    sid = boxes["other"].sid_str

    def leaked():
        return sid in subprocess.run(["icacls", str(PRIVATE / "secret.txt")], capture_output=True, text=True).stdout or \
               sid in subprocess.run(["icacls", str(PRIVATE)], capture_output=True, text=True).stdout
    grant(d, sid, "R")
    note("granting again on the workspace: did the folder behind the junction get the entry", leaked())
    icacls(d, "/grant", f"*{sid}:(OI)(CI)R", "/t", "/q")
    note("the same with icacls /T", leaked())
    icacls(PRIVATE, "/remove:g", f"*{sid}", "/t", "/q")
    shutil.rmtree(d)
    note("after shutil.rmtree of the folder with the junction, the outside file is still there", (PRIVATE / "secret.txt").exists())
    r = try_run(boxes["ac"], f'cmd /s /c "echo x> own.txt & icacls own.txt /grant *S-1-1-0:F & icacls "{WS}" /grant *S-1-1-0:F"')
    note("changing access lists from inside (own file, then the workspace itself)", r.out)


# ------------------------------------------------------------------ limits and cost

def limits():
    head("Limits")
    b, py = boxes["ac"], str(PY)
    show("400 MB job limit, 1000 MB wanted", try_run(b, [py, "-c", "a=[]\nfor i in range(20): a.append(bytearray(50<<20)); print(50*(i+1),end=' ',flush=True)"], memory=400 << 20))
    code = "import subprocess,sys; ps=[subprocess.Popen([sys.executable,'-c','a=bytearray(150<<20);import time;time.sleep(3);print(\"held\")'],stderr=-3) for _ in range(5)]; print([p.wait() for p in ps])"
    show("400 MB job limit, five children of 150 MB", try_run(b, [py, "-c", code], memory=400 << 20))
    show("control: 1000 MB without the sandbox", try_run(b, [py, "-c", "a=bytearray(1000<<20); print('held')"], container=False, in_job=False))
    code = "import subprocess,sys\nn=0\ntry:\n  for i in range(30): subprocess.Popen(['cmd','/c','timeout /t 20 >nul & ping -n 5 0.0.0.0 >nul']); n+=1\nexcept OSError as e: print(e)\nprint('started',n)"
    show("10 process limit, 30 wanted", try_run(b, [py, "-c", code], processes=10))
    show("control: 64 process limit", try_run(b, [py, "-c", code], processes=64))
    spin = "import time; t=time.time()\nwhile time.time()-t<12: pass\nprint('done', time.process_time())"
    r = show("3 s of CPU time allowed, 12 s wanted", try_run(b, [py, "-c", spin], cpu_seconds=3))
    note("used", r.usage)
    r = show("20 percent CPU rate, 12 s of spinning", try_run(b, [py, "-c", spin], cpu_percent=20))
    note("used", f"{r.usage} on {os.cpu_count()} processors")
    r = show("5 s wall time, then the job is closed", try_run(b, [py, "-c", "import time; time.sleep(60)"], timeout=5))
    big = WS / "big.bin"
    write = "import os\nwith open('big.bin','wb') as f:\n  for i in range(200): f.write(os.urandom(1<<20)*10); f.flush()\nprint('wrote', os.path.getsize('big.bin')>>20,'MB')"
    show("disk: 2 GB written with no watcher", try_run(b, [py, "-c", write], timeout=90))
    big.unlink(missing_ok=True)

    def watch(job):
        total = 0
        for root, _, files in os.walk(WS):
            for f in files:
                try:
                    total += os.lstat(os.path.join(root, f)).st_size
                except OSError:
                    pass
        return total > start_size + (200 << 20)
    start_size = sum(f.stat().st_size for f in WS.rglob("*") if f.is_file())
    t = time.perf_counter()
    watch(None)
    note("one walk of the workspace", f"{(time.perf_counter() - t) * 1000:.0f} ms")
    show("disk: a watcher that ends the job at 200 MB", try_run(b, [py, "-c", write], while_running=watch, timeout=60))
    note("left on disk when it was stopped", f"{big.stat().st_size >> 20 if big.exists() else 0} MB")
    big.unlink(missing_ok=True)


def cost():
    head("Time to start a command (median of 20, milliseconds)")
    b = boxes["ac"]
    for label, argv in (("cmd /c exit", ["cmd", "/c", "exit"]), ("python -c pass", [str(PY), "-c", "pass"]),
                        ("powershell exit", ["powershell", "-NoProfile", "-Command", "exit"])):
        res = {}
        for mode, box, kw in (("direct", b, {"container": False, "in_job": False}), ("AppContainer", b, {}), ("LPAC", boxes["lpac"], {})):
            ts = [try_run(box, argv, **kw).seconds * 1000 for _ in range(20)]
            res[mode] = f"{statistics.median(ts):.0f} (max {max(ts):.0f})"
        note(label, res)


def cleanup():
    head("Undoing it")
    cap = sid_text(capability(TOOLS_CAP))
    for d in (PYDIR, NODEDIR, *ANCESTORS):
        revoke(d, cap)
    subprocess.run(["subst", DRIVE, "/d"])
    for n, b in boxes.items():
        folder = LOCAL / "Packages" / b.name
        had = folder.exists()
        hr = b.delete()
        note(f"DeleteAppContainerProfile {n}", f"0x{hr:08x}; its folder existed {had}, exists now {folder.exists()}")


for part in (who, setup, start, paths, devices, tools, holds, outlive, deputies, limits, cost, cleanup):
    section(part)
out = Path(r"C:\Users\Public\trial\summary.md")
out.write_text(f"## As {getpass.getuser()}\n" + "\n".join(summary) + "\n", encoding="utf-8")
say("SUMMARY WRITTEN")
os._exit(0)
