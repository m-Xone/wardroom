"""How much of the disk the history of a workspace may take (workspaces.make_room)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from wardroom.app import App  # noqa: E402

from helpers_lineage import crew  # noqa: E402
from test_sealing import FILE, cfg_at, close  # noqa: E402

MB = 1_048_576
both = pytest.mark.parametrize("encryption", [None, FILE], ids=["plain", "encrypted"])


class Thread:
    def __init__(self, tmp_path: Path, encryption, limit: int = 10):
        self.app = app = App(cfg_at(tmp_path, encryption))
        self.w, c = app.workspaces, crew(app)
        self.tid, self.task = c["tid"], app.db.one("SELECT * FROM tasks WHERE id=?", app.db.val("SELECT task_id FROM agents WHERE id=?", c["worker"]))
        app.apply_global_settings({"limits": {"workspace_history_mb": limit}})
        self.folder = app.cfg.threads_dir / self.tid / "history"

    def version(self, n: int, mb: float = 2) -> str:
        """The workspace has changed: a build of so many MB, and notes that stay as they are."""
        ws = self.w.shared(self.tid)
        (ws / "build.bin").write_bytes(os.urandom(int(mb * MB)))
        (ws / "notes.md").write_text("The same in every version\n", encoding="utf-8", newline="\n")
        (ws / "log.txt").write_text(f"build {n}\n", encoding="utf-8", newline="\n")
        return self.w._version(self.tid, self.w.scan(self.tid), f"build {n}", None)

    def size(self) -> float:
        return sum(p.stat().st_size for p in self.folder.rglob("*") if p.is_file()) / MB

    def listed(self) -> list[str]:
        return [h["version"] for h in self.w.history(self.tid, None)]


class _once:
    """Counts how often the files of a history are looked through."""

    def __init__(self, real):
        self.real, self.blobs = real, 0

    def __call__(self, tid):
        files = self.real(tid)
        look = files.blobs

        def counted():
            self.blobs += 1
            return look()
        files.blobs = counted
        return files


@both
def test_the_oldest_versions_make_room_and_the_rest_can_be_read(tmp_path, encryption):
    t = Thread(tmp_path, encryption)
    other = t.app.store.create_thread("Another")["id"]
    (t.w.shared(other) / "a.txt").write_text("another thread\n", encoding="utf-8", newline="\n")
    theirs = t.w._version(other, t.w.scan(other), "theirs", None)
    made = [t.version(n) for n in range(4)]
    t.w.make_room(t.tid)
    assert t.listed() == made[::-1]                                            # 8 MB: nothing to do
    t.w._history = no_look = _once(t.w._history)
    t.w.make_room(t.tid)
    assert no_look.blobs == 0                                                  # its size is known, so nothing is measured again
    t.w._history = no_look.real
    made += [t.version(n) for n in range(4, 9)]
    t.w.make_room(t.tid)
    left = t.listed()
    assert 1 < len(left) < 9 and left == made[::-1][:len(left)] and 4 < t.size() <= 8.1
    assert t.w._sizes[t.tid] / MB == pytest.approx(t.size(), abs=0.01)
    made.append(t.version(9))
    assert t.w._sizes[t.tid] / MB == pytest.approx(t.size(), abs=0.01)         # kept up to date as files are written
    left = t.listed()
    for n, version in enumerate(made):
        if version in left:
            assert t.w.read_version(t.tid, version, "log.txt")[0] == f"build {n}\n".encode()
            assert t.w.read_version(t.tid, version, "notes.md")[0] == b"The same in every version\n"
            assert len(t.w.read_version(t.tid, version, "build.bin")[0]) == 2 * MB
        else:
            with pytest.raises(ValueError, match="oldest are deleted"):
                t.w.read_version(t.tid, version, "log.txt")
    assert t.w.read_version(other, theirs, "a.txt")[0] == b"another thread\n"
    close(t.app)


@both
def test_what_never_landed_goes_first(tmp_path, encryption):
    t = Thread(tmp_path, encryption)
    made = [t.version(n, 1) for n in range(3)]
    for _ in range(6):                                                         # handed in again and again, and never merged
        (t.w.shared(t.tid) / "build.bin").write_bytes(os.urandom(2 * MB))
        t.w.scan(t.tid)
    assert t.size() > 14
    t.w.make_room(t.tid)
    assert t.listed() == made[::-1] and t.size() < 3.1 and len(t.w.read_version(t.tid, made[0], "build.bin")[0]) == MB
    close(t.app)


@both
def test_the_latest_version_and_what_a_task_needs_stay_whatever_their_size(tmp_path, encryption):
    t = Thread(tmp_path, encryption, limit=1)
    t.version(0)
    base = t.w.scan(t.tid)
    t.w._set_base(t.task, base)
    made = [t.version(n) for n in (1, 2)]
    t.w.make_room(t.tid)
    assert t.listed() == [made[1]] and len(t.w.read_version(t.tid, made[1], "build.bin")[0]) == 2 * MB
    assert t.w._get(t.tid, base["log.txt"][0]) == b"build 0\n" and len(t.w._get(t.tid, base["build.bin"][0])) == 2 * MB
    close(t.app)


@both
def test_nothing_is_deleted_if_a_version_cannot_be_read_or_there_is_no_limit(tmp_path, encryption):
    t = Thread(tmp_path, encryption, limit=0)
    made = [t.version(n) for n in range(7)]
    t.w.make_room(t.tid)
    assert t.listed() == made[::-1]
    t.app.apply_global_settings({"limits": {"workspace_history_mb": 5}})
    with t.app.db.tx():
        t.w.make_room(t.tid)                                                   # it could be taken back, and the files not
    assert t.listed() == made[::-1]
    manifest = t.w._history(t.tid)._blob(t.app.db.val("SELECT manifest FROM workspace_versions WHERE id=?", made[3]))
    whole, before = manifest.read_bytes(), t.size()
    manifest.write_bytes(b"torn")
    t.w.make_room(t.tid)
    assert t.listed() == made[::-1] and t.size() == pytest.approx(before, abs=0.01)
    manifest.write_bytes(whole)
    t.w.make_room(t.tid)
    assert len(t.listed()) < 4
    close(t.app)


@both
def test_an_older_database_knows_of_versions_that_are_gone(tmp_path, encryption):
    t = Thread(tmp_path, encryption)
    made = [t.version(n) for n in range(3)]
    t.w._history(t.tid)._blob(t.app.db.val("SELECT manifest FROM workspace_versions WHERE id=?", made[0])).unlink()
    assert [h["version"] for h in t.w.history(t.tid, "log.txt")] == made[:0:-1]
    with pytest.raises(ValueError, match="not there any more"):
        t.w.read_version(t.tid, made[0], "log.txt")
    close(t.app)
