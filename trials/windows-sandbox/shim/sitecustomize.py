"""Trial only: since 3.12.4 `os.mkdir(path, 0o700)` on Windows writes an access list with only the user, the
administrators and the system on it, which shuts an AppContainer out of the folder it has just made. The folder is
inside the sandbox's own workspace, so the access it inherits there is the right one."""
import os

_mkdir = os.mkdir


def mkdir(path, mode=0o777, *, dir_fd=None):
    return _mkdir(path, 0o777 if mode == 0o700 else mode, dir_fd=dir_fd)


os.mkdir = mkdir
