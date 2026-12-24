"""Working copies, pinned reviews and history of a thread's workspace.

Specialists on a crew used to change one directory at the same time, over each other and under their reviewers. Now a
task that changes files is done in a copy of the workspace, its own:

  work      <workspace>/.wardroom/work/<task>            taken when the assignee first uses a tool
  review    <workspace>/.wardroom/reviews/<task>.a<n>    what was handed in for attempt n; reviewers read exactly that
  landing   when the task is done, its changes are merged into the workspace, file by file against what the copy was
            taken from. Text both sides changed is merged by lines. A conflict is never resolved by the system: the
            author gets it back, marked, and decides.

Every landing is a version of the workspace, kept outside it (<thread>/history) with its file contents, so that any
file can be read and restored as it was. No version-control program runs on the host against files agents can write:
such a repository could be made to run code (hooks, filters, configuration). Plain file operations cannot.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from .crypto import CryptoError
from .db import dumps, new_id, now
from .history import Files
from .merge import MID, OURS, THEIRS, merge3
from .orch_common import task_data
from .safefs import Tree
from .sealing import on_disk
from .stoa_client import SKIP_DIRS

if TYPE_CHECKING:
    from .app import App

MAX_FILE = 25_000_000          # larger files are not copied, merged or kept: agents reach them in the workspace itself
MAX_TEXT = 2_000_000           # larger text is not merged by lines
ROOM_AFTER = 0.8               # how full a history is after it was over its limit, so that not every landing has to make room
SKIP = set(SKIP_DIRS) | {".cache", ".mypy_cache", ".next", ".gradle"}
Manifest = dict[str, list]     # path -> [name of the content (history.py), permission bits]


class Conflict(Exception):
    def __init__(self, paths: list[str]):
        super().__init__(", ".join(paths))
        self.paths = paths


class Workspaces:
    def __init__(self, app: "App"):
        self.app = app
        self.db = app.db
        self._locks: dict[str, threading.RLock] = {}
        self._async: dict[str, asyncio.Lock] = {}
        self._sizes: dict[str, int] = {}                  # thread -> bytes of its history, once that was measured (make_room)
        self.seen: dict[tuple[str, str], str] = {}        # (agent id, file) -> digest of what it last read or wrote

    # ================================================================== where an agent works
    def shared(self, thread_id: str) -> Path:
        ws = self.app.cfg.workspace(thread_id)
        ws.mkdir(parents=True, exist_ok=True)
        return ws

    @staticmethod
    def work_path(t: dict) -> str:
        return f".wardroom/work/{re.sub(r'[^A-Za-z0-9-]+', '-', t['key'])[:40]}-{t['id'][-6:]}"

    @staticmethod
    def review_path(t: dict) -> str:
        return f".wardroom/reviews/{re.sub(r'[^A-Za-z0-9-]+', '-', t['key'])[:40]}-{t['id'][-6:]}.a{t['attempt']}"

    def prefix(self, agent: dict) -> str:
        """The directory of the workspace this agent works in, relative to it; '' for the workspace itself."""
        t = self.db.one("SELECT * FROM tasks WHERE id=?", agent["task_id"]) if agent["task_id"] else None
        if not t or t["assignee_agent_id"] != agent["id"] or t["status"] not in ("running", "review"):
            return ""
        if t["kind"] == "review" and t["review_of"]:
            target = self.db.one("SELECT * FROM tasks WHERE id=?", t["review_of"])
            path = self.review_path(target) if target else ""
            return path if target and task_data(target).get("isolate") and self.tree(t["thread_id"]).is_dir(path) else ""
        return self.work_path(t) if t["kind"] == "work" and task_data(t).get("isolate") else ""

    async def open(self, agent: dict) -> str:
        """`prefix`, with the working copy taken if this is the first time it is needed."""
        prefix = self.prefix(agent)
        if prefix.startswith(".wardroom/work/") and not self.tree(agent["thread_id"]).is_dir(prefix):
            async with self._async.setdefault(agent["thread_id"], asyncio.Lock()):
                t = self.db.one("SELECT * FROM tasks WHERE id=?", agent["task_id"])
                await asyncio.to_thread(self._take, t)
                self.make_room(t["thread_id"])
        return prefix

    # ================================================================== files and manifests
    def _history(self, thread_id: str) -> Files:
        return Files(self.app.cfg.threads_dir / thread_id / "history", thread_id, self.db.seal)

    def _lock(self, thread_id: str) -> threading.RLock:
        return self._locks.setdefault(thread_id, threading.RLock())

    def _put(self, thread_id: str, data: bytes) -> str:
        files = self._history(thread_id)
        name = files.put(data)
        if thread_id in self._sizes:
            self._sizes[thread_id] += files.written
        return name

    def _get(self, thread_id: str, name: str) -> bytes:
        return self._history(thread_id).get(name)

    def tree(self, thread_id: str) -> Tree:
        """The thread's workspace. Copies inside it are always reached through it, without following links: agents
        could put a link anywhere below, in place of a whole copy too."""
        return Tree(self.shared(thread_id))

    def scan(self, thread_id: str, prefix: str = "") -> Manifest:
        """Every file of the workspace, or of a copy in it, with its content kept in the thread's store."""
        tree, out = self.tree(thread_id), {}
        for rel, st in tree.files(SKIP, prefix):
            if st.st_size > MAX_FILE:
                continue
            try:
                data, mode = tree.read(f"{prefix}/{rel}" if prefix else rel, MAX_FILE)
            except OSError:
                continue
            out[rel] = [self._put(thread_id, data), mode]
        return out

    def _base(self, t: dict) -> Manifest:
        return self._history(t["thread_id"]).base(t["id"])

    def _set_base(self, t: dict, manifest: Manifest) -> None:
        self._history(t["thread_id"]).set_base(t["id"], manifest)

    def _fill(self, thread_id: str, prefix: str, manifest: Manifest) -> None:
        tree = self.tree(thread_id)
        tree.remove(prefix)
        tree.write(f"{prefix}/.wardroom-copy", b"", 0o644)          # so that the copy exists even when it is empty
        for rel, (sha, mode) in manifest.items():
            tree.write(f"{prefix}/{rel}", self._get(thread_id, sha), mode)
        tree.delete(f"{prefix}/.wardroom-copy")

    def _take(self, t: dict) -> None:
        tid = t["thread_id"]
        with self._lock(tid):
            if self.tree(tid).is_dir(self.work_path(t)):
                return
            manifest = self.scan(tid)
            self._fill(tid, self.work_path(t), manifest)
            self._set_base(t, manifest)

    # ================================================================== merging
    def _merged(self, tid: str, base: Manifest, ours: Manifest, theirs: Manifest) -> tuple[dict, dict]:
        """What the two sides come to: ({path: [sha, mode] | None}, {path: text with conflict marks | None}).
        The first holds only paths where the result differs from `theirs`; None deletes."""
        out: dict = {}
        conflicts: dict = {}
        for path in sorted(set(base) | set(ours)):
            b, o, t = base.get(path), ours.get(path), theirs.get(path)
            if o == b or o == t:
                continue
            if t == b:
                out[path] = o
                continue
            if b and o and t and o[0] == b[0] and t[0] != b[0]:           # we changed only its permissions
                out[path] = [t[0], o[1]]
                continue
            text = [self._text(tid, x) for x in (b, o, t)] if o and t else [None]
            if any(x is None for x in text[1:]) or (b and text[0] is None) or len(text) == 1:
                conflicts[path] = None
                continue
            merged, n = merge3(text[0] or "", text[1], text[2])
            if n:
                conflicts[path] = merged
            else:
                out[path] = [self._put(tid, merged.encode("utf-8")), o[1]]
        return out, conflicts

    def _text(self, tid: str, entry: list | None) -> str | None:
        if not entry:
            return ""
        data = self._get(tid, entry[0])
        if len(data) > MAX_TEXT or b"\x00" in data[:8192]:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def _sync(self, t: dict) -> list[str]:
        """Bring what has landed since the copy was taken into it. Returns the paths in conflict, which are left in the
        copy for the author: marked text, or (when it is not text) its own file with the other side beside it."""
        tid = t["thread_id"]
        base, ours, theirs = self._base(t), self.scan(tid, self.work_path(t)), self.scan(tid)
        out, conflicts = self._merged(tid, base, ours, theirs)
        want = {**theirs, **{p: e for p, e in out.items() if e}}
        for p, e in out.items():
            if e is None:
                want.pop(p, None)
        tree, prefix = self.tree(tid), self.work_path(t)
        for p in sorted(set(want) | set(ours)):
            if p in conflicts:
                continue
            if p not in want:
                if p in base or p in theirs:
                    tree.delete(f"{prefix}/{p}")
            elif want[p] != ours.get(p):
                tree.write(f"{prefix}/{p}", self._get(tid, want[p][0]), want[p][1])
        for p, marked in conflicts.items():
            if marked is not None:
                tree.write(f"{prefix}/{p}", marked.encode("utf-8"), ours[p][1])
            elif theirs.get(p):
                tree.write(f"{prefix}/{p}.theirs", self._get(tid, theirs[p][0]), theirs[p][1])
        self._set_base(t, theirs)
        return sorted(conflicts)

    def _unresolved(self, t: dict) -> list[str]:
        """Files of the copy that still carry conflict marks, or that stand beside an unresolved `.theirs`."""
        tree, prefix = self.tree(t["thread_id"]), self.work_path(t)
        left = []
        asked = set(task_data(t).get("conflicts") or [])
        for p in asked:
            try:
                data, _ = tree.read(f"{prefix}/{p}", MAX_TEXT)
                lines = set(data.decode("utf-8", "replace").splitlines())
                if OURS in lines or THEIRS in lines and MID in lines:
                    left.append(p)
            except OSError:
                pass
            if tree.is_file(f"{prefix}/{p}.theirs"):
                left.append(f"{p}.theirs")
        return left

    # ================================================================== handing in and landing
    async def hand_in(self, t: dict) -> None:
        """Called before a task is recorded as handed in. Raises `Conflict` when the author has something to resolve."""
        if not task_data(t).get("isolate"):
            return
        async with self._async.setdefault(t["thread_id"], asyncio.Lock()):
            paths = await asyncio.to_thread(self._hand_in, t)
            self.make_room(t["thread_id"])
        if paths:
            known = task_data(self.db.one("SELECT * FROM tasks WHERE id=?", t["id"]))
            known["conflicts"] = sorted(set(known.get("conflicts") or []) | set(p.removesuffix(".theirs") for p in paths))
            self.db.update("tasks", t["id"], data=dumps(known))
            raise Conflict(paths)

    def _hand_in(self, t: dict) -> list[str]:
        tid = t["thread_id"]
        with self._lock(tid):
            if not self.tree(tid).is_dir(self.work_path(t)):
                return []                      # it never touched a file
            left = self._unresolved(t) or self._sync(t)
            if left:
                return left
            if json.loads(t["reviewers"]):
                self._fill(tid, self.review_path(t), self.scan(tid, self.work_path(t)))
            return []

    def land(self, t: dict) -> list[str]:
        """Merge a finished task into the workspace. Returns the paths in conflict, in which case nothing was changed.
        For reviewed work what lands is what was reviewed, not what the copy has become since."""
        if not task_data(t).get("isolate"):
            return []
        tid = t["thread_id"]
        with self._lock(tid):
            tree, pinned, work = self.tree(tid), self.review_path(t), self.work_path(t)
            source = pinned if json.loads(t["reviewers"]) and tree.is_dir(pinned) and not task_data(t).get("merge_only") else work
            if not tree.is_dir(source):
                return []
            base, ours, theirs = self._base(t), self.scan(tid, source), self.scan(tid)
            out, conflicts = self._merged(tid, base, ours, theirs)
            if conflicts:
                return sorted(conflicts)
            if out:
                last = self.db.val("SELECT manifest FROM workspace_versions WHERE thread_id=? ORDER BY rowid DESC LIMIT 1", tid)
                if last != self._manifest_id(tid, theirs):           # changed by hand since the last version: keep that too
                    self._version(tid, theirs, "before", t)
                for p, e in out.items():
                    if e is None:
                        tree.delete(p)
                    else:
                        tree.write(p, self._get(tid, e[0]), e[1])
                after = {**theirs, **{p: e for p, e in out.items() if e}}
                for p, e in out.items():
                    if e is None:
                        after.pop(p, None)
                self._version(tid, after, f"{t['key']}: {t['title']}", t)
            self.drop(t)
            self.make_room(tid)
            return []

    def drop(self, t: dict) -> None:
        """The copies of a task that has landed are no longer needed."""
        tree = self.tree(t["thread_id"])
        tree.remove(self.work_path(t))
        for name in tree.names(".wardroom/reviews"):
            if re.search(rf"-{re.escape(t['id'][-6:])}\.a\d+$", name):
                tree.remove(f".wardroom/reviews/{name}")
        self._history(t["thread_id"]).drop_base(t["id"])

    # ================================================================== history
    def _manifest_id(self, tid: str, manifest: Manifest) -> str:
        return self._put(tid, json.dumps(manifest, sort_keys=True).encode("utf-8"))

    def _version(self, tid: str, manifest: Manifest, label: str, t: dict | None) -> str:
        row = {"id": new_id("wv"), "thread_id": tid, "task_id": t["id"] if t else None, "label": label[:200],
               "manifest": self._manifest_id(tid, manifest), "created_at": now()}
        self.db.insert("workspace_versions", row)
        return row["id"]

    def make_room(self, tid: str) -> None:
        """Agents decide what is in a workspace and how often it changes, so its history has a limit (`workspace_history_mb`). Over it, what
        no version needs goes first (from tasks that never landed), then the oldest versions. The latest stays, and so does what unfinished
        tasks are compared with. If anything there cannot be read, nothing is deleted, because what it needs is not known."""
        limit = self.app.store.shared_limits()["workspace_history_mb"] * 1_048_576
        if not limit or self.db.conn.in_transaction:               # which might be taken back, and the files would not come back with it
            return
        with self._lock(tid):
            if self._sizes.get(tid, limit + 1) <= limit:           # looking at thousands of files takes a while, so once has to do
                return
            files = self._history(tid)
            blobs = files.blobs()
            self._sizes[tid] = sum(size for _, size in blobs.values())
            if self._sizes[tid] <= limit:
                return
            rows = self.db.all("SELECT id, manifest FROM workspace_versions WHERE thread_id=? ORDER BY rowid DESC", tid)
            try:
                keep, old = files.in_bases(), []
                for n, r in enumerate(rows):
                    more = keep | files.in_use(r["manifest"])
                    if old or n and sum(blobs[b][1] for b in more if b in blobs) > limit * ROOM_AFTER:
                        old.append(r["id"])
                    else:
                        keep = more
            except (CryptoError, OSError, ValueError) as e:
                self.app.log.warning("the history of the workspace of %s is over its limit, and stays as it is: a version cannot be read (%s)", tid, type(e).__name__)
                return
            with on_disk(self.db.conn), self.db.tx():              # the files go last: a version that is listed can be read
                for version in old:
                    self.db.run("DELETE FROM workspace_versions WHERE id=?", version)
            for name in blobs.keys() - keep:
                blobs[name][0].unlink(missing_ok=True)
            self._sizes[tid] = sum(blobs[name][1] for name in blobs.keys() & keep)
            self.app.log.info("the history of the workspace of %s was over its limit: the oldest %d of %d versions were deleted", tid, len(old), len(rows))

    def history(self, tid: str, path: str | None, limit: int = 40) -> list[dict]:
        with self._lock(tid):                                      # so that none is deleted meanwhile
            return self._history_of(tid, path, limit)

    def _history_of(self, tid: str, path: str | None, limit: int) -> list[dict]:
        rows = self.db.all("SELECT * FROM workspace_versions WHERE thread_id=? ORDER BY rowid DESC LIMIT 400", tid)
        out, newer = [], None
        for r in rows:
            entry = {"version": r["id"], "at": r["created_at"], "what": r["label"]}
            if path:
                try:
                    m = json.loads(self._get(tid, r["manifest"])).get(path)
                except FileNotFoundError:          # an older copy of the database was put back, and knows of some that were deleted since
                    break
                if newer is not None and newer[0] == m:
                    out[-1].update(entry)      # unchanged between the two: name the older one
                    continue
                newer = [m]
                entry["file"] = "present" if m else "absent"
            out.append(entry)
            if len(out) >= limit:
                break
        return out

    def read_version(self, tid: str, version: str, path: str) -> tuple[bytes, int]:
        row = self.db.one("SELECT * FROM workspace_versions WHERE id=? AND thread_id=?", version, tid)
        if not row:
            raise ValueError(f"there is no version '{version}' of this workspace. The oldest are deleted when the history is over its limit; workspace_history lists those there are.")
        try:
            with self._lock(tid):
                entry = json.loads(self._get(tid, row["manifest"])).get(path)
                if entry:
                    return self._get(tid, entry[0]), entry[1]
        except FileNotFoundError:
            raise ValueError(f"the files of version '{version}' are not there any more") from None
        raise ValueError(f"'{path}' is not in that version")

    # ================================================================== not writing over what somebody else wrote
    @staticmethod
    def digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def note(self, agent_id: str, path: Path, data: bytes) -> None:
        self.seen[(agent_id, str(path))] = self.digest(data)

    def stale(self, agent_id: str, path: Path, tree: Tree, rel: str) -> bool:
        """Whether writing this file would replace content the agent has not seen."""
        try:
            return self.seen.get((agent_id, str(path))) != self.digest(tree.read(rel)[0])
        except OSError:
            return False          # there is no such file

    def context(self, t: dict) -> str:
        return (f"You work in your own copy of the workspace, `/workspace/{self.work_path(t)}`: the `fs_*` tools and the directory your "
                "commands start in are already there, so use relative paths, and do not write to other places under /workspace. Others "
                "see your files when your task is done and they are merged in; if somebody changed the same lines meanwhile, "
                "`complete_task` tells you and you resolve it. Dependency folders (node_modules, .venv), git data and files over 25 MB "
                "are not copied: read large files from /workspace. Do not use git commits to share work.")
