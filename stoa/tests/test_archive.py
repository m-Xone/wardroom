from __future__ import annotations

import gzip
import io
import os
import tarfile
from pathlib import Path
from typing import Callable

import pytest

from helpers import tarball
from stoa.archive import ArchiveError, extract_archive

LIMITS = {"max_bytes": 1_000_000, "max_files": 100}


def build(tmp_path: Path, populate: Callable[[tarfile.TarFile], None]) -> Path:
    path = tmp_path / "upload.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        populate(tar)
    return path


def add_file(tar: tarfile.TarFile, name: str, data: bytes = b"x") -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def add_link(tar: tarfile.TarFile, name: str, target: str, kind: bytes = tarfile.SYMTYPE) -> None:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = target
    tar.addfile(info)


def can_symlink(tmp_path: Path) -> bool:
    try:
        os.symlink("target", tmp_path / "probe-link")
    except (OSError, NotImplementedError):
        return False
    return True


def test_extracts_files_and_directories(tmp_path: Path) -> None:
    archive = tmp_path / "a.tar.gz"
    archive.write_bytes(tarball({"index.html": "<h1>hi</h1>", "assets/app.js": "console.log(1)"}))
    result = extract_archive(archive, tmp_path / "out", **LIMITS)
    assert (tmp_path / "out" / "index.html").read_text() == "<h1>hi</h1>"
    assert (tmp_path / "out" / "assets" / "app.js").read_text() == "console.log(1)"
    assert result.entries == 2 and result.bytes == len("<h1>hi</h1>") + len("console.log(1)")


@pytest.mark.parametrize("name", ["../evil.txt", "a/../../evil.txt", "/etc/evil.txt", "a\\..\\..\\evil.txt", "C:/evil.txt"])
def test_rejects_paths_that_escape(tmp_path: Path, name: str) -> None:
    archive = build(tmp_path, lambda tar: add_file(tar, name))
    with pytest.raises(ArchiveError):
        extract_archive(archive, tmp_path / "out", **LIMITS)
    assert not (tmp_path / "evil.txt").exists()
    assert list((tmp_path / "out").rglob("*")) == []


@pytest.mark.parametrize(
    ("name", "target", "kind"),
    [
        ("link", "/etc/passwd", tarfile.SYMTYPE),
        ("link", "../outside", tarfile.SYMTYPE),
        ("a/b/link", "../../../outside", tarfile.SYMTYPE),
        ("link", "a/../../outside", tarfile.SYMTYPE),
        ("hard", "../outside", tarfile.LNKTYPE),
        ("hard", "/etc/passwd", tarfile.LNKTYPE),
    ],
)
def test_rejects_links_pointing_outside(tmp_path: Path, name: str, target: str, kind: bytes) -> None:
    (tmp_path / "outside").write_text("secret")
    archive = build(tmp_path, lambda tar: (add_file(tar, "ok.txt"), add_link(tar, name, target, kind)))
    with pytest.raises(ArchiveError, match="link"):
        extract_archive(archive, tmp_path / "out", **LIMITS)
    assert not any(path.is_symlink() for path in (tmp_path / "out").rglob("*"))


def test_writes_never_travel_through_a_symlink(tmp_path: Path) -> None:
    """A link followed by a file "inside" it must not write outside, whatever order they come in."""
    (tmp_path / "victim").mkdir()

    def populate(tar: tarfile.TarFile) -> None:
        add_link(tar, "dir", "sub")  # looks harmless...
        add_file(tar, "sub/keep.txt")
        add_file(tar, "dir/planted.txt")  # ...but this would be written through it

    with pytest.raises(ArchiveError, match="conflicting"):
        extract_archive(build(tmp_path, populate), tmp_path / "out", **LIMITS)
    assert list((tmp_path / "victim").iterdir()) == []


def test_symlink_chain_escape_is_caught(tmp_path: Path) -> None:
    if not can_symlink(tmp_path):
        pytest.skip("symlinks are not available on this platform")

    def populate(tar: tarfile.TarFile) -> None:
        add_file(tar, "top/file.txt")
        add_link(tar, "x/y/z/up", "../../../top")  # resolves inside
        add_link(tar, "escape", "x/y/z/up/../..")  # lexically x/y, really the parent of the root

    # Windows resolves such a chain differently and refuses it one check earlier.
    with pytest.raises(ArchiveError, match="outside|does not resolve inside"):
        extract_archive(build(tmp_path, populate), tmp_path / "out", **LIMITS)


def test_safe_links_are_kept_and_dangling_ones_refused(tmp_path: Path) -> None:
    if not can_symlink(tmp_path):
        pytest.skip("symlinks are not available on this platform")

    def good(tar: tarfile.TarFile) -> None:
        add_file(tar, "real/data.txt", b"payload")
        add_link(tar, "alias", "real")
        add_link(tar, "copy.txt", "real/data.txt", tarfile.LNKTYPE)

    extract_archive(build(tmp_path, good), tmp_path / "good", **LIMITS)
    assert (tmp_path / "good" / "alias" / "data.txt").read_bytes() == b"payload"
    assert (tmp_path / "good" / "copy.txt").read_bytes() == b"payload"
    with pytest.raises(ArchiveError, match="does not resolve"):
        extract_archive(build(tmp_path, lambda tar: add_link(tar, "dangling", "nowhere")), tmp_path / "bad", **LIMITS)


def test_rejects_special_files(tmp_path: Path) -> None:
    def populate(tar: tarfile.TarFile) -> None:
        info = tarfile.TarInfo("fifo")
        info.type = tarfile.FIFOTYPE
        tar.addfile(info)

    with pytest.raises(ArchiveError, match="unsupported entry type"):
        extract_archive(build(tmp_path, populate), tmp_path / "out", **LIMITS)


def test_enforces_total_size_cap_before_writing_the_offending_file(tmp_path: Path) -> None:
    def populate(tar: tarfile.TarFile) -> None:
        add_file(tar, "small.bin", b"a" * 600)
        add_file(tar, "big.bin", b"b" * 600)

    with pytest.raises(ArchiveError, match="more than 1000 bytes"):
        extract_archive(build(tmp_path, populate), tmp_path / "out", max_bytes=1000, max_files=100)
    assert not (tmp_path / "out" / "big.bin").exists()


def test_enforces_entry_count_cap(tmp_path: Path) -> None:
    archive = build(tmp_path, lambda tar: [add_file(tar, f"f{i}.txt") for i in range(11)])
    with pytest.raises(ArchiveError, match="more than 10 entries"):
        extract_archive(archive, tmp_path / "out", max_bytes=1_000_000, max_files=10)


def test_caps_the_decompressed_stream(tmp_path: Path) -> None:
    """A tiny upload that inflates enormously is cut off while decompressing (a gzip bomb)."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for _ in range(4):  # metadata records, each under the per-record cap, never counted as file bytes
            info = tarfile.TarInfo("padding")
            info.type = tarfile.GNUTYPE_LONGNAME
            info.size = 900_000
            tar.addfile(info, io.BytesIO(b"\0" * 900_000))
        add_file(tar, "ok.txt")
    archive = tmp_path / "bomb.tar.gz"
    archive.write_bytes(gzip.compress(raw.getvalue()))
    assert archive.stat().st_size < 5_000
    with pytest.raises(ArchiveError, match="beyond the allowed size"):
        extract_archive(archive, tmp_path / "out", max_bytes=1000, max_files=1)


def test_rejects_oversized_metadata_records(tmp_path: Path) -> None:
    def populate(tar: tarfile.TarFile) -> None:
        info = tarfile.TarInfo("padding")
        info.type = tarfile.XHDTYPE
        info.size = 2 * 1024 * 1024
        tar.addfile(info, io.BytesIO(b"\0" * info.size))

    with pytest.raises(ArchiveError, match="oversized metadata"):
        extract_archive(build(tmp_path, populate), tmp_path / "out", max_bytes=10**9, max_files=100)


@pytest.mark.parametrize("payload", [b"", b"plain text, not gzip", gzip.compress(b"gzip but not a tar archive" * 50)])
def test_rejects_garbage(tmp_path: Path, payload: bytes) -> None:
    archive = tmp_path / "garbage.tar.gz"
    archive.write_bytes(payload)
    with pytest.raises(ArchiveError):
        extract_archive(archive, tmp_path / "out", **LIMITS)


def test_rejects_truncated_and_empty_archives(tmp_path: Path) -> None:
    whole = tarball({"index.html": os.urandom(4096)})
    truncated = tmp_path / "cut.tar.gz"
    truncated.write_bytes(whole[: len(whole) // 2])
    with pytest.raises(ArchiveError):
        extract_archive(truncated, tmp_path / "out1", **LIMITS)
    with pytest.raises(ArchiveError, match="empty"):
        extract_archive(build(tmp_path, lambda tar: None), tmp_path / "out2", **LIMITS)
