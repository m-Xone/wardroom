"""Where versions of a workspace are kept on disk (workspaces.py), and moving them between readable and encrypted.

    <thread>/history/blobs/<xx>/<name>, base-<task>.json              readable; a name is the SHA-256 of the content
    <thread>/history/sealed/blobs/<xx>/<name>, base-<task>.json       encrypted; a name is a keyed hash, because a plain one
                                                                      tells whether a file somebody knows is in there
    <thread>/history/sealed/renamed.json                              encrypted; after the thread's key was replaced (rekey.py): what each
                                                                      file was called before. An older copy of the database asks for those
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from .crypto import DecryptError, KMSRefused, NoKeys, values
from .secretfile import settle

if TYPE_CHECKING:
    from .sealing import Seal

PLACE, RENAMED = "history", "renamed.json"
log = logging.getLogger("wardroom")


class Files:
    """The history of one thread."""

    def __init__(self, folder: Path, thread_id: str, seal: "Seal | None", durable: bool = False):
        """`durable`: what is written is on the disk before anything else happens, because something is deleted next."""
        self.thread_id, self.seal, self.durable = thread_id, seal, durable
        self.root = folder / "sealed" if seal else folder
        self.written = 0            # bytes of new content

    def _blob(self, name: str) -> Path:
        return self.root / "blobs" / name[:2] / name

    def _write(self, path: Path, name: str, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
        with open(tmp, "wb") as f:
            f.write(self.seal.close_file(self.thread_id, PLACE, name, data) if self.seal else data)
            if self.durable:
                f.flush()
                os.fsync(f.fileno())
        tmp.replace(path)

    def _read(self, path: Path, name: str) -> bytes:
        data = path.read_bytes()
        return self.seal.open_file(self.thread_id, PLACE, name, data) if self.seal else data

    def put(self, data: bytes) -> str:
        name = self.seal.name_of(self.thread_id, data) if self.seal else hashlib.sha256(data).hexdigest()
        path = self._blob(name)
        if not path.exists():
            self._write(path, name, data)
            self.written += len(data)
        return name

    def get(self, name: str) -> bytes:
        try:
            return self._read(self._blob(name), name)
        except FileNotFoundError:
            name = self.renamed().get(name) or ""
            if not name:
                raise
            return self._read(self._blob(name), name)

    def renamed(self) -> dict[str, str]:
        try:
            return json.loads(self._read(self.root / RENAMED, RENAMED)) if self.seal else {}
        except FileNotFoundError:
            return {}

    def blobs(self) -> dict[str, tuple[Path, int]]:
        """Every content that is kept: name -> (file, bytes on the disk)."""
        out = {}
        for path in (self.root / "blobs").glob("*/*"):
            try:
                out[path.name] = path, path.stat().st_size
            except FileNotFoundError:
                pass
        return out

    def in_use(self, manifest: str) -> set[str]:
        """The contents that a version needs: its manifest, and every file in that."""
        names = {manifest, *(entry[0] for entry in json.loads(self.get(manifest)).values())}
        earlier = self.renamed()
        return names | {earlier[n] for n in names if n in earlier}

    def in_bases(self) -> set[str]:
        """Those that the copies of unfinished tasks are compared with."""
        return {entry[0] for p in self.root.glob("base-*.json") for entry in json.loads(self._read(p, p.name)).values()}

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


def damaged_history(conn: sqlite3.Connection, seal: "Seal", home: Path, apart: set[str] | None = None) -> list[Path]:
    """The encrypted files that do not open. `apart` as in `sealing.damaged`."""
    bad = []
    for (thread_id,) in conn.execute("SELECT id FROM main.threads").fetchall():
        files = Files(home / "threads" / thread_id / "history", thread_id, seal)
        for path in [*(files.root / "blobs").glob("*/*"), *files.root.glob("base-*.json")]:
            if not path.name.endswith(".tmp"):
                try:
                    key_id = values.blob_key_id(path.read_bytes()[:200])
                    if apart is not None and key_id in apart:
                        continue
                    files._read(path, path.name)
                except KMSRefused:
                    if apart is None:
                        raise
                    apart.add(key_id)
                except FileNotFoundError:
                    pass                 # deleted since the folder was read
                except (DecryptError, NoKeys):
                    bad.append(path)
    return bad


def rekey_history(conn: sqlite3.Connection, seal: "Seal", home: Path, thread_id: str, old: set[str]) -> list[Path]:
    """One thread's, from the keys in `old` to its current one. A file's name depends on the key, so each gets another. New files are
    written beside the old ones, which go last, after the new ones have been read back: this can be cut off anywhere and started
    again. Returns what cannot be read. It is left as it is."""
    files = Files(home / "threads" / thread_id / "history", thread_id, seal, durable=True)
    if not files.root.is_dir():
        return []
    left: list[Path] = []

    def under_old(path: Path) -> bool:
        try:
            with open(path, "rb") as f:
                return values.blob_key_id(f.read(200)) in old
        except DecryptError:
            left.append(path)
            return False

    def manifest_in(data: bytes) -> dict:
        found = json.loads(data)
        if not isinstance(found, dict):
            raise ValueError("not a manifest")
        return found
    for torn in [*(files.root / "blobs").glob("*/*.tmp"), *files.root.glob("*.tmp")]:
        torn.unlink()
    paths = {p.name: p for p in (files.root / "blobs").glob("*/*") if under_old(p)}
    bases = [p.name[5:-5] for p in files.root.glob("base-*.json") if p not in left]
    versions = conn.execute("SELECT id, manifest FROM main.workspace_versions WHERE thread_id=?", (thread_id,)).fetchall()
    known: dict[str, dict] = {}                                    # manifests that can be read, by name
    for name in {m for _, m in versions}:
        try:
            known[name] = manifest_in(files.get(name))
        except (DecryptError, ValueError, FileNotFoundError):      # as before; what is damaged is found below
            pass
    task_bases = {}
    for task_id in bases:
        try:
            task_bases[task_id] = files.base(task_id)
        except (DecryptError, ValueError):
            left.append(files.root / f"base-{task_id}.json")
    used = {entry[0] for m in (*known.values(), *task_bases.values()) for entry in m.values()}
    moved: dict[str, str] = {}
    earlier = files.renamed()
    for name, path in paths.items():
        if name not in used and files._blob(earlier.get(name) or "none").exists():
            moved[name] = earlier[name]                            # cut off while the old ones were being deleted
        elif name not in known or name in used:                    # content, and not only a manifest
            try:
                moved[name] = files.put(files.get(name))
            except DecryptError:
                left.append(path)

    def renamed(manifest: dict) -> dict:
        return {path: [moved.get(entry[0], entry[0]), *entry[1:]] for path, entry in manifest.items()}
    became = {name: files.put(json.dumps(renamed(m), sort_keys=True).encode("utf-8")) for name, m in known.items()}
    for task_id, manifest in task_bases.items():
        files.set_base(task_id, renamed(manifest))
    names = {**moved, **{name: new for name, new in became.items() if new != name}}
    if names:
        whole = {**{name: names.get(new, new) for name, new in earlier.items()}, **names}
        files._write(files.root / RENAMED, RENAMED, json.dumps(whole).encode("utf-8"))
    for folder in {files._blob(new).parent for new in names.values()} | {files.root / "blobs", files.root}:
        settle(folder)
    for new in set(names.values()):
        files._read(files._blob(new), new)                         # an error here is before anything was changed or deleted
    conn.execute("BEGIN IMMEDIATE")
    try:
        for version_id, manifest in versions:
            if manifest in became:
                conn.execute("UPDATE main.workspace_versions SET manifest=? WHERE id=?", (became[manifest], version_id))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    for name, path in paths.items():
        if name in names and names[name] != name:
            path.unlink()
    return left


def convert_history(conn: sqlite3.Connection, seal: "Seal", home: Path, on: bool) -> None:
    """Every thread's, to the other form. What was there goes last, so this can be cut off and started again."""
    for (thread_id,) in conn.execute("SELECT id FROM main.threads").fetchall():
        folder = home / "threads" / thread_id / "history"
        old, new = Files(folder, thread_id, None if on else seal), Files(folder, thread_id, seal if on else None, durable=True)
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
        # The bases first: with their blobs gone they could not be converted if this is cut off in between.
        for left in list(old.root.glob("base-*")):
            left.unlink()
        if (old.root / "blobs").exists():
            shutil.rmtree(old.root / "blobs")
        if not on and old.root.exists():
            shutil.rmtree(old.root)
    known = {r[0] for r in conn.execute("SELECT id FROM main.threads").fetchall()}
    strays = [p.parent.name for p in (home / "threads").glob("*/history") if p.parent.name not in known and on]
    if strays:
        log.warning("%d folders in %s belong to threads that are not in the database. They were left as they are, readable: %s", len(strays),
                    home / "threads", ", ".join(sorted(strays)[:10]))
