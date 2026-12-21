"""A junction (a directory reparse point) is not a symbolic link, so `Path.is_symlink` is False for it and plain code
follows it. safefs must treat it as a link like any other, or an agent that drops one into its workspace reads and
writes outside the tree. These run on Windows, where junctions exist; they are skipped elsewhere."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.safefs import Tree, Unsafe  # noqa: E402

junctions = pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows feature")


def _junction(target: Path, link: Path) -> None:
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


@junctions
def test_a_junction_in_the_workspace_is_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("OUTSIDE")
    root = tmp_path / "ws"
    root.mkdir()
    (root / "ok.txt").write_text("INSIDE")
    tree = Tree(root)
    j = root / "jdir"
    _junction(outside, j)

    # the OS really does follow it, and `is_symlink` really is blind to it -- so the guard cannot lean on that
    assert not j.is_symlink() and j.is_dir()
    assert (j / "secret.txt").read_text() == "OUTSIDE"

    with pytest.raises(Unsafe):
        tree.open("jdir/secret.txt")
    assert tree.is_file("jdir/secret.txt") is False
    assert tree.is_dir("jdir") is False
    with pytest.raises(Unsafe):
        tree.write("jdir/new.txt", b"x")
    assert not (outside / "new.txt").exists()

    walked = [name for name, _ in tree.files(skip=set())]
    assert "ok.txt" in walked and "jdir/secret.txt" not in walked

    tree.remove("jdir")                       # removes the junction, never the target's contents
    assert not j.exists()
    assert (outside / "secret.txt").read_text() == "OUTSIDE"


@junctions
def test_a_junction_part_way_down_a_path_blocks_it(tmp_path):
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "sub" / "k.txt").write_text("OUTSIDE")
    root = tmp_path / "ws"
    root.mkdir()
    tree = Tree(root)
    _junction(outside, root / "link")

    with pytest.raises(Unsafe):
        tree.open("link/sub/k.txt")
    assert tree.names("link") == []
    with pytest.raises(Unsafe):
        tree.write("link/sub/new.txt", b"x")
    assert not (outside / "sub" / "new.txt").exists()


def test_what_counts_as_a_link(tmp_path, monkeypatch):
    """By the tag that Windows gives, without a Windows to make one."""
    import stat
    from types import SimpleNamespace

    from wardroom import safefs
    tags = {"junction": 0xA0000003, "symlink": 0xA000000C, "onedrive": 0x9000001A, "deduplicated": 0x80000013, "plain": 0}
    monkeypatch.setattr(safefs, "os", SimpleNamespace(lstat=lambda p: SimpleNamespace(st_mode=stat.S_IFDIR, st_reparse_tag=tags[p.name])))
    assert [n for n in tags if safefs._is_link(tmp_path / n)] == ["junction", "symlink"]

    def refuse(p):
        raise PermissionError
    monkeypatch.setattr(safefs, "os", SimpleNamespace(lstat=refuse))
    assert safefs._is_link(tmp_path / "x")


def test_a_plain_tree_still_reads_writes_and_walks(tmp_path):
    root = tmp_path / "ws"
    (root / "sub").mkdir(parents=True)
    tree = Tree(root)
    tree.write("sub/a.txt", b"hello")
    assert tree.read("sub/a.txt")[0] == b"hello"
    assert tree.is_dir("sub") is True
    assert "sub/a.txt" in [name for name, _ in tree.files(skip=set())]
