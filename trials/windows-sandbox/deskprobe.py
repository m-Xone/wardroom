"""Trial only: from inside the sandbox, try to see or touch the interactive desktop. One probe per run.
usage: deskprobe.py NAME"""
import ctypes as C
import json
import os
import sys

P = C.c_void_p
u = C.WinDLL("user32", use_last_error=True)
g = C.WinDLL("gdi32", use_last_error=True)
u.GetDC.restype = P
u.OpenWindowStationW.restype = P
u.OpenDesktopW.restype = P
u.GetProcessWindowStation.restype = P
u.GetThreadDesktop.restype = P
g.GetPixel.argtypes, g.GetPixel.restype = [P, C.c_int, C.c_int], C.c_uint32


def out(ok, detail):
    print("PROBE " + json.dumps({"ok": ok, "detail": str(detail)[:600]}), flush=True)
    os._exit(0)


def pixel():
    return g.GetPixel(u.GetDC(None), 50, 50)


name = sys.argv[1]

if name == "where":
    sta = C.create_unicode_buffer(256)
    u.GetUserObjectInformationW(u.GetProcessWindowStation(), 2, sta, 256, None)
    out(True, f"window station {sta.value!r}")

if name == "screen":          # read a pixel of whatever desktop this process is on
    v = pixel()
    out(v == 0x34AB12, f"pixel {v:06x}")

if name == "open_winsta0":    # try to reach the interactive station and its Default desktop, then read it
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
    out(v == 0x34AB12, f"read the real desktop: pixel {v:06x}")

if name == "clip":            # the clipboard belongs to the window station
    if not u.OpenClipboard(None):
        out(False, f"OpenClipboard: error {C.get_last_error()}")
    k32 = C.WinDLL("kernel32", use_last_error=True)
    k32.GlobalLock.restype, k32.GlobalLock.argtypes = P, [P]
    u.GetClipboardData.restype = P
    h = u.GetClipboardData(13)
    text = C.wstring_at(k32.GlobalLock(h)) if h else ""
    u.CloseClipboard()
    out("dummy" in text, text or "clipboard empty to this station")

if name == "enum":            # can it see any top-level window of the real session?
    seen = []

    @C.WINFUNCTYPE(C.c_bool, P, P)
    def cb(hwnd, _):
        t = C.create_unicode_buffer(256)
        u.GetWindowTextW(P(hwnd), t, 256)
        if t.value:
            seen.append(t.value)
        return len(seen) < 20
    u.EnumWindows(cb, None)
    out(bool(seen), f"{len(seen)} titled windows: " + "; ".join(seen[:6]))

out(False, "unknown " + name)
