"""Reading and writing trees that agents can change at the same time.

Code in a sandbox can replace any directory or file of a workspace with a symbolic link at any moment. Everything here
therefore opens each path component without following links, relative to the directory already open, so the host never
reads or writes outside the tree it was given. Where the platform has no directory descriptors (Windows), each
component is checked instead.
"""
from __future__ import annotations

import os
import secrets
import shutil
import stat
from pathlib import Path
from typing import BinaryIO, Iterator

NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIRECTORY = getattr(os, "O_DIRECTORY", 0)
BINARY = getattr(os, "O_BINARY", 0)
NONBLOCK = getattr(os, "O_NONBLOCK", 0)
HAS_DIR_FD = {os.open, os.mkdir, os.unlink, os.stat, os.rename} <= os.supports_dir_fd and os.scandir in os.supports_fd


class Unsafe(OSError):
    pass


def _parts(rel: str) -> list[str]:
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." or ":" in p and os.name == "nt" for p in parts):
        raise Unsafe(f"not a path inside the tree: {rel}")
    return parts


NAME_SURROGATE = 0x20000000


def _is_link(path: Path) -> bool:
    """A link, which is never followed. On Windows there are more kinds than `is_symlink` knows, junctions among them. All that
    stand for something elsewhere have one bit in their tag; files that OneDrive or deduplication mark do not."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True                      # what cannot be looked at is not followed either
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_reparse_tag", 0) & NAME_SURROGATE)


class Tree:
    def __init__(self, root: Path):
        self.root = root

    # ---- directory descriptors
    def _dir(self, parts: list[str], create: bool) -> int:
        fd = os.open(self.root, os.O_RDONLY | DIRECTORY)        # the root itself is the host's, not the agents'
        try:
            for p in parts:
                try:
                    nxt = os.open(p, os.O_RDONLY | DIRECTORY | NOFOLLOW, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(p, 0o777, dir_fd=fd)
                    except FileExistsError:
                        pass
                    nxt = os.open(p, os.O_RDONLY | DIRECTORY | NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = nxt
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _plain(self, parts: list[str], create: bool) -> Path:
        path = self.root
        for p in parts:
            path = path / p
            if create and not os.path.lexists(path):
                path.mkdir(exist_ok=True)
            if _is_link(path) or not path.is_dir():
                raise Unsafe(f"not a plain directory: {path}")
        return path

    # ---- files
    def open(self, rel: str) -> BinaryIO:
        """A regular file, open for reading."""
        parts = _parts(rel)
        flags = os.O_RDONLY | NOFOLLOW | NONBLOCK | BINARY
        if HAS_DIR_FD:
            d = self._dir(parts[:-1], False)
            try:
                fd = os.open(parts[-1], flags, dir_fd=d)
            finally:
                os.close(d)
        else:
            path = self._plain(parts[:-1], False) / parts[-1]
            if _is_link(path):
                raise Unsafe(f"a link: {rel}")
            fd = os.open(path, flags)
        f = os.fdopen(fd, "rb")
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            f.close()
            raise Unsafe(f"not a regular file: {rel}")
        return f

    def read(self, rel: str, limit: int | None = None) -> tuple[bytes, int]:
        """(content, permission bits) of a regular file."""
        with self.open(rel) as f:
            st = os.fstat(f.fileno())
            if limit is not None and st.st_size > limit:
                raise Unsafe(f"too large: {rel}")
            return f.read(), stat.S_IMODE(st.st_mode)

    def rewrite(self, rel: str, data: bytes) -> None:
        """`write`, keeping the permissions of the file that is there."""
        try:
            with self.open(rel) as f:
                mode = stat.S_IMODE(os.fstat(f.fileno()).st_mode)
        except OSError:
            mode = 0o644
        self.write(rel, data, mode)

    def entries(self, rel: str = "") -> list[tuple[str, os.stat_result]]:
        """What is in one directory, as (name, stat of the entry itself)."""
        if HAS_DIR_FD:
            d = self._dir(_parts(rel) if rel else [], False)
            try:
                out = []
                for name in os.listdir(d):
                    try:
                        out.append((name, os.stat(name, dir_fd=d, follow_symlinks=False)))
                    except OSError:
                        continue
                return out
            finally:
                os.close(d)
        return [(p.name, p.lstat()) for p in (self._plain(_parts(rel), False) if rel else self.root).iterdir()]

    def link(self, rel: str) -> str:
        """Where a symbolic link points, as written."""
        parts = _parts(rel)
        if HAS_DIR_FD and os.readlink in os.supports_dir_fd:
            d = self._dir(parts[:-1], False)
            try:
                return os.readlink(parts[-1], dir_fd=d)
            finally:
                os.close(d)
        return os.readlink(self._plain(parts[:-1], False) / parts[-1])

    def write(self, rel: str, data: bytes, mode: int = 0o644) -> None:
        """Replace or create a file in one step: it is never seen half written."""
        parts = _parts(rel)
        tmp = f".{secrets.token_hex(6)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | BINARY
        if HAS_DIR_FD:
            d = self._dir(parts[:-1], True)
            try:
                fd = os.open(tmp, flags, mode & 0o777, dir_fd=d)
                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(data)
                        os.fchmod(f.fileno(), mode & 0o777)
                    os.rename(tmp, parts[-1], src_dir_fd=d, dst_dir_fd=d)
                except BaseException:
                    os.unlink(tmp, dir_fd=d)
                    raise
            finally:
                os.close(d)
            return
        folder = self._plain(parts[:-1], True)
        fd = os.open(folder / tmp, flags, mode & 0o777)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(folder / tmp, folder / parts[-1])

    def delete(self, rel: str) -> None:
        parts = _parts(rel)
        try:
            if HAS_DIR_FD:
                d = self._dir(parts[:-1], False)
                try:
                    os.unlink(parts[-1], dir_fd=d)
                finally:
                    os.close(d)
            else:
                (self._plain(parts[:-1], False) / parts[-1]).unlink()
        except FileNotFoundError:
            pass

    def is_dir(self, rel: str) -> bool:
        """Whether this is a directory reached without following a link."""
        try:
            if HAS_DIR_FD:
                os.close(self._dir(_parts(rel), False))
            else:
                self._plain(_parts(rel), False)
            return True
        except OSError:
            return False

    def is_file(self, rel: str) -> bool:
        try:
            self.read(rel, 0)
            return True
        except Unsafe as e:
            return "too large" in str(e)
        except OSError:
            return False

    def remove(self, rel: str) -> None:
        """Delete a directory and all in it, never through a link. A link in its place is itself removed."""
        parts = _parts(rel)
        try:
            if HAS_DIR_FD:
                d = self._dir(parts[:-1], False)
                try:
                    try:
                        os.unlink(parts[-1], dir_fd=d)
                    except OSError:
                        shutil.rmtree(parts[-1], ignore_errors=True, dir_fd=d)
                finally:
                    os.close(d)
            else:
                target = self._plain(parts[:-1], False) / parts[-1]
                if _is_link(target):                            # a link in its place is removed, never followed into
                    (os.rmdir if target.is_dir() else os.unlink)(target)
                else:
                    shutil.rmtree(target, ignore_errors=True)
        except OSError:
            pass

    def names(self, rel: str) -> list[str]:
        try:
            if HAS_DIR_FD:
                d = self._dir(_parts(rel), False)
                try:
                    return sorted(os.listdir(d))
                finally:
                    os.close(d)
            return sorted(p.name for p in self._plain(_parts(rel), False).iterdir())
        except OSError:
            return []

    def files(self, skip: set[str], under: str = "") -> Iterator[tuple[str, os.stat_result]]:
        """Every regular file below `under`, as (path relative to it, stat). Links, and directories named in `skip`,
        are left out."""
        if not HAS_DIR_FD:
            yield from self._files_plain(self._plain(_parts(under), False) if under else self.root, "", skip)
            return
        yield from self._files_fd(self._dir(_parts(under) if under else [], False), "", skip)

    def _files_fd(self, fd: int, prefix: str, skip: set[str]) -> Iterator[tuple[str, os.stat_result]]:
        try:
            with os.scandir(fd) as it:
                names = sorted(e.name for e in it)
            for name in names:
                try:
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode):
                        yield prefix + name, st
                    elif stat.S_ISDIR(st.st_mode) and name not in skip:
                        yield from self._files_fd(os.open(name, os.O_RDONLY | DIRECTORY | NOFOLLOW, dir_fd=fd), f"{prefix}{name}/", skip)
                except OSError:
                    continue
        finally:
            os.close(fd)

    def _files_plain(self, folder: Path, prefix: str, skip: set[str]) -> Iterator[tuple[str, os.stat_result]]:
        for p in sorted(folder.iterdir()):
            st = p.lstat()
            if stat.S_ISREG(st.st_mode):
                yield prefix + p.name, st
            elif stat.S_ISDIR(st.st_mode) and not _is_link(p) and p.name not in skip:
                yield from self._files_plain(p, f"{prefix}{p.name}/", skip)
