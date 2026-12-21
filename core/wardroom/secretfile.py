"""Writing a file that holds a secret (a saved API key or token, the stored environment variables).

One helper, so that every such file is written the same way: created with mode 0600 (on Windows the file relies on
the permissions of the user's profile folder), in a directory made with mode 0700, and swapped into place in one
step, so a reader sees the old content or the new and never a half-written file.
"""
from __future__ import annotations

import errno
import os
import secrets
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def only_one(path: Path) -> Iterator[bool]:
    """Whether nobody else is in here with the same `path`, in this process or another. The operating system lets go of it when a
    process ends, however it does, so one that is left behind means nothing. Where files cannot be locked this is always yes."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            mine = True
        except OSError as e:
            mine = e.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
        yield mine
    finally:
        os.close(fd)


def settle(folder: Path) -> None:
    """Have the names in a folder on the disk too, and not only what is in its files: something that depends on them is next."""
    if os.name != "posix":           # Windows has no such call, and writes them itself
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:                  # some network file systems refuse it
        pass


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        settle(path.parent)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
