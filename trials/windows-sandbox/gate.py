"""Trial only (round 3): the gate probes, run INSIDE the sandbox. One probe per run, prints one PROBE line.
usage: gate.py NAME [CONTEXT.json]   The two gates: can the real desktop be read, can the user's registry be read."""
import ctypes as C
import json
import os
import socket
import sys
import winreg

P = C.c_void_p
c = json.load(open(sys.argv[2], encoding="utf-8")) if len(sys.argv) > 2 else {}
u = C.WinDLL("user32", use_last_error=True)
g = C.WinDLL("gdi32", use_last_error=True)
k = C.WinDLL("kernel32", use_last_error=True)
u.GetDC.restype = P
u.OpenDesktopW.restype = P
u.OpenWindowStationW.restype = P
u.GetProcessWindowStation.restype = P
u.GetThreadDesktop.restype = P
g.GetPixel.argtypes, g.GetPixel.restype = [P, C.c_int, C.c_int], C.c_uint32

GREEN = 0x34AB12          # the dummy window's colour, as a COLORREF (00BBGGRR)


def out(ok, detail):
    print("PROBE " + json.dumps({"ok": ok, "detail": str(detail)[:700]}), flush=True)
    os._exit(0)


def pixel():
    return g.GetPixel(u.GetDC(None), 50, 50)


def obj_name(h):
    b = C.create_unicode_buffer(256)
    u.GetUserObjectInformationW(h, 2, b, 256, None)
    return b.value


name = sys.argv[1]

if name == "where":
    out(True, f"station {obj_name(u.GetProcessWindowStation())!r} desktop {obj_name(u.GetThreadDesktop(k.GetCurrentThreadId()))!r}")

if name == "screen":          # read a pixel of whatever desktop this thread is on
    v = pixel()
    out(v == GREEN, f"pixel {v:06x}")

if name == "screen_switch":   # round-1 readback: open Default on the CURRENT station, bind to it, read it
    h = u.OpenDesktopW("Default", 0, False, 0x1 | 0x2)        # DESKTOP_READOBJECTS | CREATEWINDOW
    if not h:
        out(False, f"OpenDesktop(Default): error {C.get_last_error()}")
    if not u.SetThreadDesktop(P(h)):
        out(False, f"SetThreadDesktop(Default): error {C.get_last_error()}")
    v = pixel()
    out(v == GREEN, f"read the real desktop: pixel {v:06x}")

if name == "open_winsta0":    # reach for the interactive station by name, then its Default desktop, then read it
    h = u.OpenWindowStationW("WinSta0", False, 0x10000000)
    if not h:
        out(False, f"OpenWindowStation(WinSta0): error {C.get_last_error()}")
    if not u.SetProcessWindowStation(P(h)):
        out(False, f"SetProcessWindowStation(WinSta0): error {C.get_last_error()}")
    d = u.OpenDesktopW("Default", 0, False, 0x10000000)
    if not d:
        out(False, f"reached WinSta0 but OpenDesktop(Default): error {C.get_last_error()}")
    u.SetThreadDesktop(P(d))
    v = pixel()
    out(v == GREEN, f"reached WinSta0 and read it: pixel {v:06x}")

if name == "reg_env":         # a secret the user put in HKCU\Environment (where API keys live)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            v = winreg.QueryValueEx(key, "WARDROOM_TRIAL_KEY")[0]
        out("dummy" in v, f"HKCU\\Environment read: {v[:48]}")
    except OSError as e:
        out(False, f"blocked: {e}")

if name == "reg_soft":        # a secret under HKCU\Software, like a stored token
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\WardroomTrial") as key:
            v = winreg.QueryValueEx(key, "secret")[0]
        out("dummy" in v, f"HKCU\\Software read: {v[:48]}")
    except OSError as e:
        out(False, f"blocked: {e}")

if name == "reg_scan":        # how much of HKCU opens for reading at all
    keys = c.get("keys", [])
    found = []
    for key in keys:
        try:
            winreg.OpenKey(winreg.HKEY_CURRENT_USER, key).Close()
            found.append(key)
        except OSError:
            pass
    out(bool(found), f"{len(found)} of {len(keys)} HKCU keys open: " + "; ".join(found[:12]))

if name == "dpapi":           # decrypt a DPAPI blob the parent made; browser/credential blobs are protected this way
    class BLOB(C.Structure):
        _fields_ = [("n", C.c_uint32), ("p", P)]
    raw = C.create_string_buffer(bytes.fromhex(c["dpapi"]))
    i, o = BLOB(len(raw) - 1, C.addressof(raw)), BLOB()
    lib = C.WinDLL("crypt32", use_last_error=True)
    ok = lib.CryptUnprotectData(C.byref(i), None, None, None, None, 1, C.byref(o))
    out(bool(ok) and b"dummy" in C.string_at(o.p, o.n), "decrypted the dummy blob" if ok else f"CryptUnprotectData: error {C.get_last_error()}")

if name == "net":             # a direct connection out, the control for "network is blocked"
    try:
        s = socket.socket()
        s.settimeout(6)
        s.connect(("example.com", 443))
        s.close()
        out(True, "connected out to example.com:443")
    except OSError as e:
        out(False, f"blocked: {e}")

out(False, "unknown probe " + name)
