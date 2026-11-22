"""Safe extraction of an uploaded gzip tarball into a fresh release directory.

The archive is untrusted. Beyond ``tarfile``'s ``data`` filter, extraction here:

* accepts only regular files, directories and links; rejects absolute names, ``..`` and backslashes;
* bounds the decompressed stream, the total extracted bytes, the entry count and tar metadata records;
* writes all files *before* creating any link, so no write can ever travel through a symlink, then
  verifies that every link resolves to a path inside the release directory.
"""

from __future__ import annotations

import errno
import gzip
import os
import posixpath
import re
import tarfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from .errors import ApiError

_MAX_META_BYTES = 1024 * 1024
_MAX_NAME_CHARS = 1024
_META_TYPES = (
    tarfile.XHDTYPE,
    tarfile.XGLTYPE,
    tarfile.SOLARIS_XHDTYPE,
    tarfile.GNUTYPE_LONGNAME,
    tarfile.GNUTYPE_LONGLINK,
)
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_DISK_ERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS})


class ArchiveError(ApiError):
    def __init__(self, message: str) -> None:
        super().__init__(400, message)


@dataclass(frozen=True)
class Extracted:
    entries: int
    bytes: int


class _GuardedTarInfo(tarfile.TarInfo):
    """Refuses oversized pax / GNU long-name records, which ``tarfile`` would read into memory whole."""

    @classmethod
    def frombuf(cls, buf: bytes, encoding: str, errors: str) -> tarfile.TarInfo:
        info = super().frombuf(buf, encoding, errors)
        cls._guard(info)
        return info

    def _proc_member(self, tarfile_: tarfile.TarFile) -> tarfile.TarInfo:
        # Security-patched CPython builds (e.g. Ubuntu's 3.12.3) parse headers through a private path that
        # never calls `frombuf`, so the check is repeated here: this is the step that would read the record.
        self._guard(self)
        return super()._proc_member(tarfile_)  # type: ignore[misc]

    @staticmethod
    def _guard(info: tarfile.TarInfo) -> None:
        if info.type in _META_TYPES and info.size > _MAX_META_BYTES:
            raise ArchiveError("archive contains an oversized metadata record")


class _CappedReader:
    """Read-only stream wrapper that fails once more than `limit` bytes have been produced."""

    def __init__(self, raw: BinaryIO, limit: int) -> None:
        self._raw = raw
        self._left = limit

    def read(self, size: int = -1) -> bytes:
        data = self._raw.read(size)
        self._left -= len(data)
        if self._left < 0:
            raise ArchiveError("archive expands beyond the allowed size")
        return data


def extract_archive(archive: Path, dest: Path, *, max_bytes: int, max_files: int) -> Extracted:
    """Extract the gzip tarball `archive` into the new directory `dest`.

    Raises `ArchiveError` for anything unsafe or malformed. On failure `dest` may be left partially
    populated; the caller owns it and removes it.
    """
    dest.mkdir(parents=True)
    root = os.path.realpath(dest)
    stream_limit = max_bytes + max_files * 4096 + _MAX_META_BYTES
    links: list[tuple[tarfile.TarInfo, list[str]]] = []
    entries = 0
    total = 0
    try:
        with gzip.open(archive, "rb") as unzipped:
            reader = _CappedReader(unzipped, stream_limit)
            with tarfile.open(fileobj=reader, mode="r|", tarinfo=_GuardedTarInfo) as tar:
                for member in tar:
                    parts = _safe_parts(member.name)
                    if not parts:  # the "." entry for the archive root
                        continue
                    entries += 1
                    if entries > max_files:
                        raise ArchiveError(f"archive has more than {max_files} entries")
                    if member.issym() or member.islnk():
                        _check_link(member, parts)
                        links.append((member, parts))
                    elif member.isreg() or member.isdir():
                        total += member.size if member.isreg() else 0
                        if total > max_bytes:
                            raise ArchiveError(f"archive expands to more than {max_bytes} bytes")
                        tar.extract(member, root, filter="data")
                    else:
                        raise ArchiveError(f"unsupported entry type in archive: {member.name!r}")
        for member, parts in links:
            _make_link(root, member, parts)
        _verify_links(root, links)
    except ArchiveError:
        raise
    except tarfile.FilterError as exc:
        raise ArchiveError(f"unsafe entry in archive: {exc}") from exc
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise ArchiveError(f"upload is not a valid gzip tarball: {exc}") from exc
    except OSError as exc:
        if exc.errno in _DISK_ERRNOS:
            raise
        raise ArchiveError(f"archive could not be extracted: {exc.strerror or exc}") from exc
    if entries == 0:
        raise ArchiveError("archive is empty")
    return Extracted(entries=entries, bytes=total)


def _safe_parts(name: str) -> list[str]:
    """Split an archive member name into path components, rejecting anything that could escape."""
    if not name or len(name) > _MAX_NAME_CHARS or "\x00" in name or "\\" in name:
        raise ArchiveError(f"invalid path in archive: {name[:80]!r}")
    if name.startswith("/") or _DRIVE_RE.match(name):
        raise ArchiveError(f"absolute path in archive: {name[:80]!r}")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise ArchiveError(f"path escapes the archive root: {name[:80]!r}")
    return parts


def _check_link(member: tarfile.TarInfo, parts: list[str]) -> None:
    """Lexical check that a link target stays inside the archive root."""
    target = member.linkname
    if not target or len(target) > _MAX_NAME_CHARS or "\x00" in target or "\\" in target:
        raise ArchiveError(f"invalid link target in archive: {member.name[:80]!r}")
    if target.startswith("/") or _DRIVE_RE.match(target):
        raise ArchiveError(f"link with an absolute target in archive: {member.name[:80]!r}")
    # Symlink targets are relative to the link's directory, hard-link targets to the archive root.
    base = parts[:-1] if member.issym() else []
    resolved = posixpath.normpath(posixpath.join(*base, target))
    if resolved == ".." or resolved.startswith("../"):
        raise ArchiveError(f"link points outside the archive: {member.name[:80]!r}")


def _make_link(root: str, member: tarfile.TarInfo, parts: list[str]) -> None:
    # Resolve the parent first: it may run through a link created a moment ago.
    parent = os.path.realpath(os.path.join(root, *parts[:-1]))
    if not _inside(root, parent):
        raise ArchiveError(f"link points outside the archive: {member.name[:80]!r}")
    os.makedirs(parent, exist_ok=True)
    path = os.path.join(parent, parts[-1])
    if os.path.lexists(path):
        raise ArchiveError(f"conflicting entries in archive: {member.name[:80]!r}")
    if member.issym():
        os.symlink(member.linkname, path)
        return
    source = os.path.join(root, *_safe_parts(member.linkname))
    if os.path.islink(source) or not os.path.isfile(source) or not _inside(root, os.path.realpath(source)):
        raise ArchiveError(f"hard link target is not a file in the archive: {member.name[:80]!r}")
    os.link(source, path)


def _verify_links(root: str, links: list[tuple[tarfile.TarInfo, list[str]]]) -> None:
    """Every link must resolve (no dangling links, no loops) to a path inside the release directory."""
    for member, parts in links:
        if not member.issym():
            continue
        try:
            resolved = os.path.realpath(os.path.join(root, *parts), strict=True)
        except OSError:
            raise ArchiveError(f"symlink does not resolve inside the archive: {member.name[:80]!r}") from None
        if not _inside(root, resolved):
            raise ArchiveError(f"link points outside the archive: {member.name[:80]!r}")


def _inside(root: str, path: str) -> bool:
    return path == root or path.startswith(root + os.sep)
