"""Trial only: three things Python does on Windows that an AppContainer refuses, put right inside the sandbox.

1. Since 3.12.4 `os.mkdir(path, 0o700)` writes an access list with only the user, the administrators and the system on
   it, which shuts an AppContainer out of the folder it has just made (tempfile, pytest, pip).
2. The NUL device cannot be opened, so subprocess.DEVNULL fails: an ordinary file in the temporary folder stands in.
3. Named pipes may only be made under \\\\.\\pipe\\LOCAL\\ (multiprocessing, asyncio)."""
import os

try:
    import _winapi

    _mkdir = os.mkdir

    def mkdir(path, mode=0o777, *, dir_fd=None):
        return _mkdir(path, 0o777 if mode == 0o700 else mode, dir_fd=dir_fd)

    os.mkdir = mkdir
    try:
        os.close(os.open("NUL", os.O_RDWR))
    except OSError:
        os.devnull = os.path.devnull = os.path.join(os.environ["TEMP"], "null-device")
        open(os.devnull, "ab").close()

    def local(f):
        def g(name, *a):
            for made_here in (r"\\.\pipe\pyc-", r"\\.\pipe\python-pipe-"):
                if name.startswith(made_here):
                    name = name.replace("\\\\.\\pipe\\", "\\\\.\\pipe\\LOCAL\\", 1)
            return f(name, *a)
        return g

    _winapi.CreateNamedPipe, _winapi.CreateFile = local(_winapi.CreateNamedPipe), local(_winapi.CreateFile)
    _winapi.WaitNamedPipe = local(_winapi.WaitNamedPipe)
except ImportError:
    pass
