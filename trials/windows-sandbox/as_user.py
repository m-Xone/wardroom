"""Trial only: run a command line as another local user, with that user's own profile and environment (secondary logon).
usage: as_user.py USER LOG SECONDS COMMAND...   (the password is in TRIAL_PASSWORD)"""
import ctypes as C
import ctypes.wintypes as W
import os
import subprocess
import sys
import time

from acbox import PROCINFO, STARTUPINFO, ExitCode, Wait, k32

user, log, seconds, *argv = sys.argv[1:]
adv = C.WinDLL("advapi32", use_last_error=True)
logon = adv.CreateProcessWithLogonW
logon.argtypes = [W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, W.DWORD, W.LPCWSTR, W.LPWSTR, W.DWORD, C.c_void_p, W.LPCWSTR, C.c_void_p, C.c_void_p]
si, pi = STARTUPINFO(), PROCINFO()
si.cb = C.sizeof(si)
line = C.create_unicode_buffer(f'cmd.exe /s /c "{subprocess.list2cmdline(argv)} > "{log}" 2>&1"')
if not logon(user, ".", os.environ["TRIAL_PASSWORD"], 1, None, line, 0x08000000 | 0x400, None, "C:\\", C.byref(si), C.byref(pi)):
    raise C.WinError(C.get_last_error())
end, code, seen = time.time() + int(seconds), W.DWORD(259), 0


def tail():
    global seen
    try:
        with open(log, "rb") as f:
            f.seek(seen)
            data = f.read()
    except OSError:
        return
    seen += len(data)
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


while Wait(pi.hProcess, 1000) == 0x102:
    tail()
    if time.time() > end:
        print("== out of time")
        k32.TerminateProcess(pi.hProcess, 9)
        break
ExitCode(pi.hProcess, C.byref(code))
tail()
sys.exit(code.value)
