"""Where versions of a workspace are kept on disk (workspaces.py), and moving them between readable and encrypted.

    <thread>/history/blobs/<xx>/<name>, base-<task>.json              readable; a name is the SHA-256 of the content
    <thread>/history/sealed/blobs/<xx>/<name>, base-<task>.json       encrypted; a name is a keyed hash, because a plain one
                                                                      tells whether a file somebody knows is in there
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .sealing import Seal

PLACE = "history"


class Files:
    """The history of one thread."""

    def __init__(self, folder: Path, thread_id: str, seal: "Seal | None"):
        self.thread_id, self.seal = thread_id, seal
        self.root = folder / "sealed" if seal else folder

    def _blob(self, name: str) -> Path:
        return self.root / "blobs" / name[:2] / name

    def _write(self, path: Path, name: str, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
        tmp.write_bytes(self.seal.close_file(self.thread_id, PLACE, name, data) if self.seal else data)
        tmp.replace(path)

    def _read(self, path: Path, name: str) -> bytes:
        data = path.read_bytes()
        return self.seal.open_file(self.thread_id, PLACE, name, data) if self.seal else data

    def put(self, data: bytes) -> str:
        name = self.seal.name_of(self.thread_id, data) if self.seal else hashlib.sha256(data).hexdigest()
        path = self._blob(name)
        if not path.exists():
            self._write(path, name, data)
        return name

    def get(self, name: str) -> bytes:
        return self._read(self._blob(name), name)

    def base(self, task_id: str) -> dict:
        name = f"base-{task_id}.json"
        try:
            return json.loads(self._read(self.root / name, name))
        except FileNotFoundError:
            return {}

    def set_base(self, task_id: str, manifest: dict) -> None:
        name = f"base-{task_id}.json"
        self._write(self.root / name, name, json.dumps(manifest).encode("utf-8"))

    def drop_base(self, task_id: str) -> None:
        (self.root / f"base-{task_id}.json").unlink(missing_ok=True)


def convert_history(conn: sqlite3.Connection, seal: "Seal", home: Path, on: bool) -> None:
    """Every thread's, to the other form. What was there goes last, so this can be cut off and started again."""
    for (thread_id,) in conn.execute("SELECT id FROM main.threads").fetchall():
        folder = home / "threads" / thread_id / "history"
        old, new = Files(folder, thread_id, None if on else seal), Files(folder, thread_id, seal if on else None)
        names = [p.name for p in (old.root / "blobs").glob("*/*") if not p.name.endswith(".tmp")]
        tasks = [p.name[5:-5] for p in old.root.glob("base-*.json")]
        versions = conn.execute("SELECT id, manifest FROM main.workspace_versions WHERE thread_id=?", (thread_id,)).fetchall()
        manifests = {m for _, m in versions}
        moved = {name: new.put(old.get(name)) for name in names if name not in manifests}

        def renamed(manifest: dict) -> dict:
            return {path: [moved.get(entry[0], entry[0]), *entry[1:]] for path, entry in manifest.items()}
        for name in manifests & set(names):
            moved[name] = new.put(json.dumps(renamed(json.loads(old.get(name))), sort_keys=True).encode("utf-8"))
        for task_id in tasks:
            new.set_base(task_id, renamed(old.base(task_id)))
        conn.execute("BEGIN IMMEDIATE")
        try:
            for version_id, manifest in versions:
                if manifest in moved:
                    conn.execute("UPDATE main.workspace_versions SET manifest=? WHERE id=?", (moved[manifest], version_id))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        shutil.rmtree(old.root / "blobs", ignore_errors=True)
        for task_id in tasks:
            old.drop_base(task_id)
        if not on:
            shutil.rmtree(old.root, ignore_errors=True)
