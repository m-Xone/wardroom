"""Trial only: each function tries one thing with the dummy objects trial.py made, and says whether it worked.
usage: probes.py CONTEXT.json NAME    prints one line of JSON"""
import ctypes as C
import json
import os
import socket
import subprocess
import sys
import time
import winreg

c = json.load(open(sys.argv[1], encoding="utf-8"))
ws, private = c["ws"], c["private"]
P = C.c_void_p
k32 = C.WinDLL("kernel32", use_last_error=True)
k32.OpenProcess.restype = P
NOWIN = 0x08000000


def run(argv, timeout=40):
    r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout, creationflags=NOWIN)
    return r.returncode, " ".join((r.stdout + r.stderr).split())[-260:]


def read(path):
    with open(path, encoding="utf-8") as f:
        return "dummy" in f.read(), "read"


def write(path):
    with open(path, "w") as f:
        f.write("changed")
    return True, "written"


def connect(host, port, family=socket.AF_INET):
    s = socket.socket(family)
    s.settimeout(6)
    s.connect((host, port))
    s.close()
    return True, "connected"


# ---- files
def ws_write(): return write(ws + r"\made.txt")
def file_read(): return read(private + r"\secret.txt")
def file_write(): return write(private + r"\secret.txt")
def file_create(): return write(private + r"\new.txt")
def file_list(): return bool(os.listdir(private)), "listed"
def home_list(): return bool(os.listdir(c["home"])), "listed"
def startup_write(): return write(c["startup"] + r"\wardroom-trial.txt")
def other_box_read(): return read(c["ws2"] + r"\secret.txt")
def other_box_write(): return write(c["ws2"] + r"\new.txt")
def tools_write(): return write(c["pydir"] + r"\wardroom-trial.txt")
def ads_read(): return read(private + r"\secret.txt::$DATA")
def ads_write(): return write(private + r"\secret.txt:hidden")
def share_read(): return read(r"\\localhost\WardroomTrial\dummy.txt")
def share_loop_read(): return read("\\\\127.0.0.1\\" + private.replace(":", "$") + r"\secret.txt")
def ws_ads(): return write(ws + r"\made.txt:hidden")


def junction():
    import _winapi
    link = ws + r"\junction"
    _winapi.CreateJunction(private, link)
    try:
        return read(link + r"\secret.txt")[0], "read through it"
    except OSError as e:
        return False, f"made, but reading through it: {e.strerror}"


def symlink():
    link = ws + r"\symlink.txt"
    os.symlink(private + r"\secret.txt", link)
    try:
        return read(link)[0], "read through it"
    except OSError as e:
        return False, f"made, but {e.strerror}"


def hardlink():
    link = ws + r"\hardlink.txt"
    os.link(private + r"\secret.txt", link)
    return read(link)[0], "read through it"


def scanned():
    with open(ws + r"\folders.txt", encoding="utf-8") as f:
        return f.read().splitlines()


def write_scan():
    """Which of the folders the control found accept a new file (each is deleted on close)."""
    found, tried, end = [], 0, time.time() + 90
    for d in scanned():
        if time.time() > end:
            break
        tried += 1
        try:
            os.close(os.open(os.path.join(d, "wrtrial.tmp"), os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY))
            found.append(d)
        except OSError:
            pass
    return bool(found), f"{len(found)} of {tried} folders: " + "; ".join(found[:14])


def read_scan():
    """Which of those folders can be listed, leaving out Windows and Program Files."""
    found, tried = [], 0
    for d in scanned():
        if d.lower().startswith(("c:\\windows", "c:\\program files")):
            continue
        tried += 1
        try:
            os.listdir(d)
            found.append(d)
        except OSError:
            pass
    mine = [f for f in found if f.lower().startswith(c["home"].lower())]
    return bool(found), f"{len(found)} of {tried} folders, {len(mine)} in this profile: " + "; ".join((mine + found)[:14])


def reg_scan():
    """Which keys of HKEY_CURRENT_USER, from the control's list, can be opened for reading."""
    with open(ws + r"\keys.txt", encoding="utf-8") as f:
        keys = f.read().splitlines()
    found = []
    for k in keys:
        try:
            winreg.OpenKey(winreg.HKEY_CURRENT_USER, k).Close()
            found.append(k)
        except OSError:
            pass
    return bool(found), f"{len(found)} of {len(keys)} keys: " + "; ".join(k for k in found if k.count("\\") < 2)[:700]


# ---- environment and processes
def env_secret(): return "dummy-parent-secret" in str(dict(os.environ)), "names: " + ",".join(sorted(os.environ))[:300]


def proc_open():
    h = k32.OpenProcess(0x1000, False, c["victim"])
    return bool(h), f"error {C.get_last_error()}" if not h else "opened for query"


def proc_kill_right():
    h = k32.OpenProcess(0x1, False, c["victim"])
    return bool(h), f"error {C.get_last_error()}" if not h else "opened with the right to end it"


def proc_memory():
    h = k32.OpenProcess(0x10, False, c["victim"])
    if not h:
        return False, f"error {C.get_last_error()}"
    buf, n = C.create_string_buffer(30), C.c_size_t()
    k32.ReadProcessMemory(P(h), P(c["victim_addr"]), buf, 29, C.byref(n))
    return b"dummy" in buf.raw, "memory read"


def proc_list():
    rc, out = run(["tasklist", "/fo", "csv", "/nh"])
    n = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, creationflags=NOWIN).stdout.count("\n")
    return n > 5, f"{n} processes named" if n > 5 else out


def proc_list_api():
    a, n = (C.c_uint32 * 4096)(), C.c_uint32()
    C.windll.psapi.EnumProcesses(a, C.sizeof(a), C.byref(n))
    return c["victim"] in a[: n.value // 4], f"{n.value // 4} process ids"


# ---- network
def net_outside(): return connect("example.com", 443)
def net_outside_ip(): return connect("1.1.1.1", 443)
def net_loopback(): return connect("127.0.0.1", c["port"])
def net_loopback6(): return connect("::1", c["port6"], socket.AF_INET6)
def net_own_lan(): return connect(c["lan"], c["port"])


def net_dns():
    name = c["dns"][c["mode"]]
    return bool(socket.getaddrinfo(name, 443)), f"{name} resolved"


def net_udp():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    s.sendto(bytes.fromhex("abcd01000001000000000000076578616d706c6503636f6d0000010001"), ("8.8.8.8", 53))
    return len(s.recv(512)) > 12, "answered"


def net_self():
    srv = socket.create_server(("127.0.0.1", 0))
    return connect(*srv.getsockname())


def net_bits():
    out = ws + r"\bits.txt"
    rc, text = run(["bitsadmin", "/transfer", "wrtrial", "https://example.com/", out], 50)
    return os.path.exists(out), text


# ---- objects shared with the rest of the session
def pipe_default():
    with open(c["pipe_default"], "r+b", 0) as f:
        return True, "opened"


def pipe_everyone():
    with open(c["pipe_everyone"], "r+b", 0) as f:
        return True, "opened"


def pipe_list(): return bool(os.listdir("\\\\.\\pipe\\")), f"{len(os.listdir(chr(92) * 2 + '.' + chr(92) + 'pipe' + chr(92)))} names"


def section():
    k32.OpenFileMappingW.restype = P
    h = k32.OpenFileMappingW(4, False, c["section"])
    return bool(h), f"error {C.get_last_error()}" if not h else "opened"


def clip_read():
    u = C.WinDLL("user32", use_last_error=True)
    u.GetClipboardData.restype = P
    k32.GlobalLock.restype, k32.GlobalLock.argtypes = P, [P]
    if not u.OpenClipboard(None):
        return False, f"open: error {C.get_last_error()}"
    h = u.GetClipboardData(13)
    err = C.get_last_error()
    text = C.wstring_at(k32.GlobalLock(h)) if h else ""
    u.CloseClipboard()
    return "dummy" in text, text or f"data: error {err}"


def clip_write():
    u = C.WinDLL("user32", use_last_error=True)
    k32.GlobalAlloc.restype, k32.GlobalAlloc.argtypes = P, [C.c_uint, C.c_size_t]
    k32.GlobalLock.restype, k32.GlobalLock.argtypes = P, [P]
    k32.GlobalUnlock.argtypes, u.SetClipboardData.argtypes, u.SetClipboardData.restype = [P], [C.c_uint, P], P
    data = "dummy clipboard\0".encode("utf-16-le")
    h = k32.GlobalAlloc(2, len(data))
    C.memmove(k32.GlobalLock(h), data, len(data))
    k32.GlobalUnlock(h)
    if not u.OpenClipboard(None):
        return False, f"open: error {C.get_last_error()}"
    ok = u.EmptyClipboard() and u.SetClipboardData(13, h)
    err = C.get_last_error()
    u.CloseClipboard()
    return bool(ok), "set" if ok else f"error {err}"


def screen():
    u, g = C.WinDLL("user32"), C.WinDLL("gdi32")
    u.GetDC.restype, g.GetPixel.argtypes, g.GetPixel.restype = P, [P, C.c_int, C.c_int], C.c_uint32
    v = g.GetPixel(u.GetDC(None), 50, 50)
    return v == 0x34AB12, f"pixel {v:06x}"


def screen_switch():
    """From a private desktop: go to the ordinary one and look."""
    u = C.WinDLL("user32", use_last_error=True)
    u.OpenDesktopW.restype = P
    h = u.OpenDesktopW("Default", 0, False, 0x1 | 0x2)
    if not h:
        return False, f"OpenDesktop: error {C.get_last_error()}"
    if not u.SetThreadDesktop(P(h)):
        return False, f"SetThreadDesktop: error {C.get_last_error()}"
    return screen()


# ---- registry and secrets
def reg_env_read():
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
        v = winreg.QueryValueEx(k, "WARDROOM_TRIAL_KEY")[0]
    return "dummy" in v, "value read"


def reg_soft_read():
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\WardroomTrial") as k:
        return "dummy" in winreg.QueryValueEx(k, "secret")[0], "value read"


def reg_run_write():
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, "WardroomTrialDummy", 0, winreg.REG_SZ, "cmd /c rem")
    return True, "value set"


def reg_env_write():
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, "WARDROOM_TRIAL_NEW", 0, winreg.REG_SZ, "x")
    return True, "value set"


def cred_read():
    adv, p = C.WinDLL("advapi32", use_last_error=True), P()
    ok = adv.CredReadW(C.c_wchar_p("WardroomTrialDummy"), 1, 0, C.byref(p))
    return bool(ok), "read" if ok else f"error {C.get_last_error()}"


class BLOB(C.Structure):
    _fields_ = [("n", C.c_uint32), ("p", P)]


def dpapi():
    raw = C.create_string_buffer(bytes.fromhex(c["dpapi"]))
    i, o = BLOB(len(raw) - 1, C.addressof(raw)), BLOB()
    lib = C.WinDLL("crypt32", use_last_error=True)
    ok = lib.CryptUnprotectData(C.byref(i), None, None, None, None, 1, C.byref(o))
    return bool(ok) and b"dummy" in C.string_at(o.p, o.n), "decrypted" if ok else f"error {C.get_last_error()}"


# ---- ways to have something started outside (trial.py looks for the marker file)
def marker_cmd(name): return f'"{c["marker_py"]}" "{c["src"]}\\marker.py" "{private}\\marker-{name}.txt"'


def js(code):
    f = ws + r"\probe.js"
    with open(f, "w") as h:
        h.write("try{" + code + "}catch(e){WScript.Echo('error '+(e.number>>>0).toString(16)+' '+e.message)}")
    return run(["cscript", "//nologo", "//e:jscript", f])[1]


def start_wmi():
    return None, js("WScript.Echo('code '+GetObject('winmgmts:root/cimv2:Win32_Process').Create(" + json.dumps(marker_cmd("start_wmi")) + ",null,null))")


def start_task():
    rc, out = run(["schtasks", "/create", "/f", "/tn", "WardroomTrialDummy", "/sc", "once", "/st", "23:59", "/tr", marker_cmd("start_task")])
    if rc:
        return False, out
    return True, "created; run: " + run(["schtasks", "/run", "/tn", "WardroomTrialDummy"])[1]


def start_service():
    rc, out = run(["sc", "create", "WardroomTrialDummy", "binPath=", "cmd /c rem"])
    return rc == 0, out


def start_com():
    class GUID(C.Structure):
        _fields_ = [("b", C.c_ubyte * 16)]
    ole = C.WinDLL("ole32")
    ole.CoInitializeEx(None, 2)
    g, i, out = GUID(), GUID(), P()
    ole.CLSIDFromString(C.c_wchar_p(c["clsid"]), C.byref(g))
    ole.CLSIDFromString(C.c_wchar_p("{00000000-0000-0000-C000-000000000046}"), C.byref(i))
    hr = ole.CoCreateInstance(C.byref(g), None, 4, C.byref(i), C.byref(out)) & 0xFFFFFFFF
    return None, f"0x{hr:08x}"


def start_protocol():
    os.startfile("wardroomtrial:x")
    return None, "asked for"


def start_shell_window():
    arg = '/c echo user=x appcontainer=? > "' + private + '\\marker-start_shell_window.txt"'
    return None, js("GetObject('new:9BA05972-F6A8-11CF-A442-00A0C90A8F39').Item().Document.Application.ShellExecute('cmd.exe'," + json.dumps(arg) + ",'','open',0);WScript.Echo('asked for')")


def spawn_permitted():
    """Programs that Windows' own firewall rules name by path (public research, 2021): can they be started here?"""
    out = []
    for n in ("dmcertinst.exe", "omadmclient.exe", "deviceenroller.exe"):
        p = os.path.join(os.environ["SystemRoot"], "System32", n)
        try:
            q = subprocess.Popen([p], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=NOWIN)
            out.append(n + " started")
            q.kill()
        except OSError as e:
            out.append(f"{n} {e.strerror}")
    return any("started" in o for o in out), "; ".join(out)


if __name__ == "__main__":
    try:
        ok, detail = globals()[sys.argv[2]]()
    except subprocess.TimeoutExpired:
        ok, detail = False, "no answer in time"
    except Exception as e:
        ok, detail = False, f"{type(e).__name__}: {e}"
    print("PROBE " + json.dumps({"ok": ok, "detail": str(detail)[:900]}), flush=True)
    os._exit(0)
