"""Trial only: start one command in an AppContainer (or LPAC) inside a Job Object, with ctypes and nothing else.

    box = Box("name"); box.grant(folder, "M"); r = box.run(["cmd", "/c", "ver"], cwd=folder, env={...}, timeout=20)
"""
from __future__ import annotations

import ctypes as C
import ctypes.wintypes as W
import msvcrt
import os
import sys
import subprocess
import threading
import time
from dataclasses import dataclass, field

k32 = C.WinDLL("kernel32", use_last_error=True)
adv = C.WinDLL("advapi32", use_last_error=True)
uenv = C.WinDLL("userenv", use_last_error=True)
kbase = C.WinDLL("kernelbase", use_last_error=True)
P = C.c_void_p
SIZE = C.c_size_t

HANDLE_LIST, SECURITY_CAPS, JOB_LIST, AAP_POLICY, MITIGATION = 0x20002, 0x20009, 0x2000D, 0x2000F, 0x20007
k32.SetErrorMode(0x1 | 0x2 | 0x8000)     # inherited: a program that cannot load ends, and does not wait at a message box


class SIDATTR(C.Structure):
    _fields_ = [("Sid", P), ("Attributes", W.DWORD)]


class SECCAPS(C.Structure):
    _fields_ = [("AppContainerSid", P), ("Capabilities", C.POINTER(SIDATTR)), ("CapabilityCount", W.DWORD),
                ("Reserved", W.DWORD)]


class STARTUPINFO(C.Structure):
    _fields_ = [("cb", W.DWORD), ("r", W.LPWSTR), ("desktop", W.LPWSTR), ("title", W.LPWSTR), ("x", W.DWORD),
                ("y", W.DWORD), ("xs", W.DWORD), ("ys", W.DWORD), ("xc", W.DWORD), ("yc", W.DWORD), ("fill", W.DWORD),
                ("flags", W.DWORD), ("show", W.WORD), ("cb2", W.WORD), ("r2", P), ("hin", W.HANDLE),
                ("hout", W.HANDLE), ("herr", W.HANDLE)]


class STARTUPINFOEX(C.Structure):
    _fields_ = [("si", STARTUPINFO), ("attrs", P)]


class PROCINFO(C.Structure):
    _fields_ = [("hProcess", W.HANDLE), ("hThread", W.HANDLE), ("pid", W.DWORD), ("tid", W.DWORD)]


class BASIC(C.Structure):
    _fields_ = [("PerProcessUserTime", C.c_int64), ("PerJobUserTime", C.c_int64), ("LimitFlags", W.DWORD),
                ("MinWS", SIZE), ("MaxWS", SIZE), ("ActiveProcessLimit", W.DWORD), ("Affinity", SIZE),
                ("Priority", W.DWORD), ("Scheduling", W.DWORD)]


class EXTENDED(C.Structure):
    _fields_ = [("Basic", BASIC), ("io", C.c_uint64 * 6), ("ProcessMemory", SIZE), ("JobMemory", SIZE),
                ("PeakProcess", SIZE), ("PeakJob", SIZE)]


class ACCOUNTING(C.Structure):
    _fields_ = [("User", C.c_int64), ("Kernel", C.c_int64), ("PUser", C.c_int64), ("PKernel", C.c_int64),
                ("Faults", W.DWORD), ("Total", W.DWORD), ("Active", W.DWORD), ("Terminated", W.DWORD)]


class CPURATE(C.Structure):
    _fields_ = [("Flags", W.DWORD), ("Rate", W.DWORD)]


def _sig(lib, name, res, *args):
    f = getattr(lib, name)
    f.restype, f.argtypes = res, args
    return f


CreateJob = _sig(k32, "CreateJobObjectW", W.HANDLE, P, W.LPCWSTR)
SetJob = _sig(k32, "SetInformationJobObject", W.BOOL, W.HANDLE, C.c_int, P, W.DWORD)
QueryJob = _sig(k32, "QueryInformationJobObject", W.BOOL, W.HANDLE, C.c_int, P, W.DWORD, P)
TerminateJob = _sig(k32, "TerminateJobObject", W.BOOL, W.HANDLE, W.UINT)
Close = _sig(k32, "CloseHandle", W.BOOL, W.HANDLE)
InitAttrs = _sig(k32, "InitializeProcThreadAttributeList", W.BOOL, P, W.DWORD, W.DWORD, C.POINTER(SIZE))
UpdateAttr = _sig(k32, "UpdateProcThreadAttribute", W.BOOL, P, W.DWORD, SIZE, P, SIZE, P, P)
CreateProcess = _sig(k32, "CreateProcessW", W.BOOL, W.LPCWSTR, W.LPWSTR, P, P, W.BOOL, W.DWORD, P, W.LPCWSTR, P, P)
Wait = _sig(k32, "WaitForSingleObject", W.DWORD, W.HANDLE, W.DWORD)
ExitCode = _sig(k32, "GetExitCodeProcess", W.BOOL, W.HANDLE, C.POINTER(W.DWORD))
CreateProfile = _sig(uenv, "CreateAppContainerProfile", C.c_long, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, P, W.DWORD, C.POINTER(P))
DeriveSid = _sig(uenv, "DeriveAppContainerSidFromAppContainerName", C.c_long, W.LPCWSTR, C.POINTER(P))
DeleteProfile = _sig(uenv, "DeleteAppContainerProfile", C.c_long, W.LPCWSTR)
SidToString = _sig(adv, "ConvertSidToStringSidW", W.BOOL, P, C.POINTER(P))
StringToSid = _sig(adv, "ConvertStringSidToSidW", W.BOOL, W.LPCWSTR, C.POINTER(P))
DeriveCap = _sig(kbase, "DeriveCapabilitySidsFromName", W.BOOL, W.LPCWSTR, C.POINTER(C.POINTER(P)), C.POINTER(W.DWORD),
                 C.POINTER(C.POINTER(P)), C.POINTER(W.DWORD))


def check(ok, what):
    if not ok:
        raise C.WinError(C.get_last_error(), what)


def sid_text(sid) -> str:
    out = P()
    check(SidToString(sid, C.byref(out)), "ConvertSidToStringSid")
    return C.wstring_at(out.value)


def capability(name: str):
    """The SID of a capability; any name has one, so an application can have a capability of its own."""
    g, s, gn, sn = C.POINTER(P)(), C.POINTER(P)(), W.DWORD(), W.DWORD()
    check(DeriveCap(name, C.byref(g), C.byref(gn), C.byref(s), C.byref(sn)), "DeriveCapabilitySidsFromName")
    return s[0]


def icacls(*args) -> str:
    r = subprocess.run(["icacls", *map(str, args)], capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise OSError(f"icacls {args}: {(r.stdout + r.stderr).strip()[-300:]}")
    return r.stdout


def grant(path, sid: str, rights: str, inherit: bool = True) -> None:
    icacls(path, "/grant", f"*{sid}:{'(OI)(CI)' if inherit else ''}{rights}", "/q")


def revoke(path, sid: str) -> None:
    icacls(path, "/remove:g", f"*{sid}", "/q")


u32 = C.WinDLL("user32", use_last_error=True)


def _sd(sddl: str):
    sd = P()
    check(adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(C.c_wchar_p(sddl), 1, C.byref(sd), None), "SDDL " + sddl)
    return sd


def private_desktop(name: str, user_sid: str, sids: list) -> str:
    """A desktop of its own on the ordinary window station."""
    u32.CreateDesktopW.restype = P
    h = u32.CreateDesktopW(name, None, None, 0, 0x10000000, None)
    check(h, "CreateDesktop")
    sddl = f"D:(A;;GA;;;{user_sid})(A;;GA;;;SY)" + "".join(f"(A;;GA;;;{s})" for s in sids) + "S:(ML;;NW;;;LW)"
    check(u32.SetUserObjectSecurity(P(h), C.byref(W.DWORD(4 | 0x10)), _sd(sddl)), "SetUserObjectSecurity")
    return "winsta0\\" + name


def private_station(name: str, user_sid: str, sids: list) -> tuple[str, object]:
    """A window station of this process's own, with one desktop on it. A process started on it cannot name the
    interactive WinSta0 or its Default desktop unless it is given access to them, which this grant does not. Returns
    (\"station\\\\desktop\", keep-alive handles). Creating the desktop needs the thread to be on the station briefly."""
    for fn, res in (("CreateWindowStationW", P), ("OpenWindowStationW", P), ("GetProcessWindowStation", P),
                    ("CreateDesktopW", P)):
        getattr(u32, fn).restype = res
    grants = f"(A;;GA;;;{user_sid})(A;;GA;;;SY)" + "".join(f"(A;;GA;;;{s})" for s in sids)
    prev = u32.GetProcessWindowStation()
    winsta = u32.CreateWindowStationW(name, 0, 0x02000000, None)      # MAXIMUM_ALLOWED; inherits caller's by default
    check(winsta, "CreateWindowStation")
    check(u32.SetUserObjectSecurity(P(winsta), C.byref(W.DWORD(4 | 0x10)), _sd("D:" + grants)), "winsta access list")
    check(u32.SetProcessWindowStation(P(winsta)), "SetProcessWindowStation(private)")
    try:
        desk = u32.CreateDesktopW("d", None, None, 0, 0x10000000, None)
        check(desk, "CreateDesktop on private station")
        check(u32.SetUserObjectSecurity(P(desk), C.byref(W.DWORD(4 | 0x10)), _sd("D:" + grants + "S:(ML;;NW;;;LW)")), "desktop access list")
    finally:
        u32.SetProcessWindowStation(P(prev))      # put our own process back on the interactive station
    return f"{name}\\d", (winsta, desk)


def unnamed_station(user_sid: str, sids: list) -> tuple[str, object]:
    """A window station with NO name (names are reserved for administrators, so a named one is refused). The calling
    process is moved onto it, and a child it starts inherits it: that child cannot name or reach the interactive
    WinSta0 or its Default desktop. Returns (\"<auto-name>\\\\d\", keep-alive handles). Call this in the process that
    will CreateProcess, and let it exit afterwards; it does not restore the caller's old station."""
    for fn in ("CreateWindowStationW", "OpenWindowStationW", "GetProcessWindowStation", "CreateDesktopW"):
        getattr(u32, fn).restype = P
    grants = f"(A;;GA;;;{user_sid})(A;;GA;;;SY)" + "".join(f"(A;;GA;;;{s})" for s in sids)
    sta = u32.CreateWindowStationW(None, 0, 0x02000000, None)      # NULL name, MAXIMUM_ALLOWED
    check(sta, "CreateWindowStation(NULL)")
    check(u32.SetUserObjectSecurity(P(sta), C.byref(W.DWORD(4 | 0x10)), _sd("D:" + grants)), "station access list")
    check(u32.SetProcessWindowStation(P(sta)), "SetProcessWindowStation(unnamed)")
    desk = u32.CreateDesktopW("d", None, None, 0, 0x10000000, None)
    check(desk, "CreateDesktop on unnamed station")
    check(u32.SetUserObjectSecurity(P(desk), C.byref(W.DWORD(4 | 0x10)), _sd("D:" + grants + "S:(ML;;NW;;;LW)")), "desktop access list")
    name = C.create_unicode_buffer(256)
    u32.GetUserObjectInformationW(sta, 2, name, 256, None)
    return f"{name.value}\\d", (sta, desk)


CreateIoCompletionPort = _sig(k32, "CreateIoCompletionPort", W.HANDLE, W.HANDLE, W.HANDLE, P, W.DWORD)
GetQueued = _sig(k32, "GetQueuedCompletionStatus", W.BOOL, W.HANDLE, C.POINTER(W.DWORD), C.POINTER(P), C.POINTER(P), W.DWORD)
QueryImage = _sig(kbase, "QueryFullProcessImageNameW", W.BOOL, W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD))


class JOB_PORT(C.Structure):
    _fields_ = [("key", P), ("port", W.HANDLE)]


def watch_job(job, allow: set, log: list):
    """Associate the job with a completion port and, on a thread, kill the whole job the instant a process whose image
    is not in `allow` starts in it. Records (image, ms-from-first-sight-to-kill) so the race can be measured."""
    k32.OpenProcess.restype = P
    port = CreateIoCompletionPort(C.c_void_p(-1).value, None, 1234, 1)
    check(port, "CreateIoCompletionPort")
    check(SetJob(job, 7, C.byref(JOB_PORT(C.c_void_p(1234), port)), C.sizeof(JOB_PORT)), "associate completion port")

    def loop():
        msg, key, ov = W.DWORD(), P(), P()
        while GetQueued(port, C.byref(msg), C.byref(key), C.byref(ov), 60000):
            if msg.value == 6:          # JOB_OBJECT_MSG_NEW_PROCESS; the pid is in the overlapped slot
                t = time.perf_counter()
                pid = ov.value or 0
                h = k32.OpenProcess(0x1000, False, pid)
                name, size = C.create_unicode_buffer(260), W.DWORD(260)
                image = (C.wstring_at(name) if h and QueryImage(P(h), 0, name, C.byref(size)) else "?").lower()
                if h:
                    Close(h)
                base = image.rsplit("\\", 1)[-1]
                if base and base not in allow:
                    TerminateJob(job, 1)
                    log.append((base, round((time.perf_counter() - t) * 1000, 1)))
            elif msg.value == 7:        # JOB_OBJECT_MSG_EXIT_PROCESS
                pass
            elif msg.value in (4, 8, 9, 10):   # job idle / limits; stop watching when the port is closed
                break

    threading.Thread(target=loop, daemon=True).start()
    return port


@dataclass
class Result:
    code: int | None
    out: str
    seconds: float
    timed_out: bool = False
    usage: dict = field(default_factory=dict)
    left: int = 0       # processes still in the job when the main one ended


class Box:
    def __init__(self, name: str, profile: bool = True, lpac: bool = False, caps: tuple = ()):
        self.name, self.lpac, self.sid = name, lpac, P()
        if profile:
            hr = CreateProfile(name, name, name, None, 0, C.byref(self.sid)) & 0xFFFFFFFF
            if hr == 0x800700B7:
                hr = DeriveSid(name, C.byref(self.sid)) & 0xFFFFFFFF
        else:
            hr = DeriveSid(name, C.byref(self.sid)) & 0xFFFFFFFF
        if hr:
            raise OSError(f"AppContainer profile: 0x{hr:08x}")
        self.sid_str = sid_text(self.sid)
        self.caps = [capability(c) for c in caps]

    def delete(self) -> int:
        return DeleteProfile(self.name) & 0xFFFFFFFF

    def job(self, memory=2 << 30, processes=64, cpu_seconds=None, cpu_percent=None, ui=True):
        job = CreateJob(None, None)
        check(job, "CreateJobObject")
        x = EXTENDED()
        x.Basic.LimitFlags = 0x2000 | 0x8 | 0x200 | 0x400       # kill on close, active processes, job memory, no error box
        x.Basic.ActiveProcessLimit, x.JobMemory = processes, memory
        if cpu_seconds:
            x.Basic.LimitFlags |= 0x4
            x.Basic.PerJobUserTime = int(cpu_seconds * 1e7)
        check(SetJob(job, 9, C.byref(x), C.sizeof(x)), "job limits")
        if ui:
            v = W.DWORD(0xFF)       # handles, clipboard read and write, system parameters, display, atoms, desktop, exit
            check(SetJob(job, 4, C.byref(v), 4), "job user interface limits")
        if cpu_percent:
            r = CPURATE(0x1 | 0x4, cpu_percent * 100)
            check(SetJob(job, 15, C.byref(r), C.sizeof(r)), "job CPU rate")
        return job

    def run(self, argv, cwd, env: dict, timeout=30, container=True, linger=0.0, while_running=None, in_job=True,
            desktop=None, no_win32k=False, child_restrict=False, monitor_allow=None, monitor_log=None, stream=False, **limits) -> Result:
        """container=False starts the same command, in the same way, without the sandbox: the control."""
        t0 = time.perf_counter()
        job = self.job(**limits) if in_job else None
        port = watch_job(job, monitor_allow, monitor_log if monitor_log is not None else []) if job and monitor_allow else None
        r_fd, w_fd = os.pipe()
        nul = os.open("NUL", os.O_RDWR)
        hout, hin = msvcrt.get_osfhandle(w_fd), msvcrt.get_osfhandle(nul)
        os.set_handle_inheritable(hout, True)
        os.set_handle_inheritable(hin, True)
        n = 1 + bool(job) + no_win32k + child_restrict + (2 if container and self.lpac else 1 if container else 0)
        size = SIZE()
        InitAttrs(None, n, 0, C.byref(size))
        buf = C.create_string_buffer(size.value)
        check(InitAttrs(buf, n, 0, C.byref(size)), "attribute list")
        keep = []

        def attr(which, value):
            keep.append(value)
            check(UpdateAttr(buf, 0, which, C.byref(value), C.sizeof(value), None, None), f"attribute {which:x}")

        attr(HANDLE_LIST, (W.HANDLE * 2)(hout, hin))
        if job:
            attr(JOB_LIST, (W.HANDLE * 1)(job))
        if container:
            arr = (SIDATTR * max(1, len(self.caps)))(*[SIDATTR(s, 4) for s in self.caps])
            attr(SECURITY_CAPS, SECCAPS(self.sid, arr, len(self.caps), 0))
            if self.lpac:
                attr(AAP_POLICY, W.DWORD(1))
        if no_win32k:
            attr(MITIGATION, C.c_uint64(1 << 28))
        if child_restrict:
            attr(0x2000E, W.DWORD(1))       # CHILD_PROCESS_POLICY = RESTRICTED: the process may start no child at all
        si = STARTUPINFOEX()
        si.si.desktop = desktop
        si.si.cb, si.si.flags = C.sizeof(si), 0x100
        si.si.hin, si.si.hout, si.si.herr = hin, hout, hout
        si.attrs = C.addressof(buf)
        line = C.create_unicode_buffer(argv if isinstance(argv, str) else subprocess.list2cmdline(list(map(str, argv))))
        block = C.create_unicode_buffer("".join(f"{k}={v}\0" for k, v in sorted(env.items(), key=lambda i: i[0].upper())) + "\0")
        pi = PROCINFO()
        ok = CreateProcess(None, line, None, None, True, 0x80000 | 0x400 | 0x08000000, block, str(cwd), C.byref(si), C.byref(pi))
        err = C.get_last_error()
        os.close(w_fd)
        os.close(nul)
        if not ok:
            os.close(r_fd)
            if job:
                Close(job)
            raise C.WinError(err, f"CreateProcess {line.value[:80]}")
        chunks: list[bytes] = []

        def read():
            with os.fdopen(r_fd, "rb", 0) as f:
                while b := f.read(65536):
                    chunks.append(b)
                    if stream:
                        sys.stdout.buffer.write(b)
                        sys.stdout.buffer.flush()

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline, timed_out, code = time.perf_counter() + timeout, False, W.DWORD()
        while Wait(pi.hProcess, 50) == 0x102:
            if while_running and while_running(job):
                break
            if time.perf_counter() > deadline:
                timed_out = True
                break
        if job:
            acc, ext = ACCOUNTING(), EXTENDED()
            QueryJob(job, 1, C.byref(acc), C.sizeof(acc), None)
            QueryJob(job, 9, C.byref(ext), C.sizeof(ext), None)
            usage = {"cpu_s": round((acc.User + acc.Kernel) / 1e7, 2), "peak_mb": ext.PeakJob >> 20, "processes": acc.Total}
        else:
            acc, usage = ACCOUNTING(), {}
        time.sleep(linger)
        ExitCode(pi.hProcess, C.byref(code))
        t1 = time.perf_counter()
        if job:
            Close(job)              # the only handle: everything still in the job is killed here
        if port:
            Close(port)
        if code.value == 259:
            Wait(pi.hProcess, 5000)
            ExitCode(pi.hProcess, C.byref(code))
        reader.join(5)
        Close(pi.hProcess)
        Close(pi.hThread)
        return Result(code.value, b"".join(chunks).decode("utf-8", "replace"), t1 - t0, timed_out, usage, acc.Active)
