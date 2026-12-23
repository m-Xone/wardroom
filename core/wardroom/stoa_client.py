"""Client for Stoa, the app-hosting service that runs alongside Wardroom (see docs/API.md §3)."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import stat
import tarfile
import tempfile
import time
from pathlib import Path

import aiohttp
from yarl import URL

from .config import Config
from .safefs import Tree
from .signing import sign, signed

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".wardroom", ".lyceum", ".home", ".pytest_cache"}


MOST_FILES, MOST_DEEP = 50_000, 100       # Stoa takes no more files either


def _local_most() -> int:
    """What Stoa accepts by itself (stoa/stoa/config.py): four times the upload."""
    upload = os.environ.get("STOA_MAX_UPLOAD_MB", "")
    return 4 * 1_048_576 * (int(upload) if upload.isdigit() else 512)


def _digest(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class StoaError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


class Stoa:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._session: aiohttp.ClientSession | None = None

    def token(self) -> str:
        try:
            return self.cfg.stoa_token_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def gate_key(self) -> bytes:
        """What Stoa signs its questions with (routes.py). It is of no use for telling Stoa anything."""
        try:
            return self.cfg.stoa_token_path.with_name("gate-key").read_text(encoding="utf-8").strip().encode()
        except OSError:
            return b""

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600, connect=5))
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _call(self, method: str, path: str, **kw):
        """The token is not sent, only what is signed with it, and the answer has to be signed as well. So if Stoa is down and another
        program is at its address, that learns nothing it could use and is not believed."""
        http, key, nonce, at = await self._http(), self.token().encode(), secrets.token_hex(16), str(int(time.time()))
        url = URL(f"{self.cfg.stoa_url}{path}")
        if "params" in kw:
            url = url.with_query(kw.pop("params"))
        digest = kw.pop("digest", "")
        if "json" in kw:
            kw["data"] = json.dumps(kw.pop("json")).encode()
            digest = hashlib.sha256(kw["data"]).hexdigest()
            kw["headers"] = {"Content-Type": "application/json", **kw.get("headers", {})}
        headers = {**kw.pop("headers", {}), "X-Stoa-Nonce": nonce, "X-Stoa-Time": at, "X-Stoa-Body": digest}
        if self.cfg.oidc:                # it refuses if it is not set up for people who sign in, where an app would be open to all
            headers["X-Stoa-Guarded"] = "1"
        about = f"{at} {method} {url.raw_path_qs} {digest} {headers.get('X-Stoa-Manifest', '')} {headers.get('X-Stoa-Guarded', '')}"
        headers["X-Stoa-Sign"] = sign(key, "call", nonce, about, b"")
        try:
            async with http.request(method, url, headers=headers, allow_redirects=False, **kw) as resp:
                raw = await resp.read()
                if not signed(key, "answer", nonce, f"{url.raw_path_qs} {resp.status}", raw, resp.headers.get("X-Stoa-Sign", "")):
                    raise StoaError(f"What answers at {self.cfg.stoa_url} is not this install's Stoa, or not of the same version. See which program has that port, and restart Wardroom.", 503)
                text = raw.decode("utf-8", "replace")
                try:
                    data = json.loads(text) if text else {}
                except json.JSONDecodeError:
                    data = {"error": text[:500]}
                if resp.status >= 400:
                    raise StoaError(data.get("error") or f"Stoa returned {resp.status}", resp.status)
                return data
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as e:
            raise StoaError(f"Stoa is not reachable at {self.cfg.stoa_url} ({e.__class__.__name__}). Is the service running?", 503) from e

    async def health(self) -> dict | None:
        try:
            return await self._call("GET", "/api/health", timeout=aiohttp.ClientTimeout(total=3))
        except StoaError:
            return None

    async def apps(self) -> list[dict]:
        return await self._call("GET", "/api/apps")

    async def app(self, name: str) -> dict:
        return await self._call("GET", f"/api/apps/{name}")

    async def action(self, name: str, verb: str, body: dict | None = None) -> dict:
        return await self._call("POST", f"/api/apps/{name}/{verb}", json=body or {})

    async def delete(self, name: str) -> dict:
        return await self._call("DELETE", f"/api/apps/{name}")

    async def logs(self, name: str, tail: int = 200) -> dict:
        return await self._call("GET", f"/api/apps/{name}/logs", params={"tail": str(tail)})

    async def set_limits(self, limits: dict) -> None:
        """What each app of a shared install may use."""
        await self._call("PUT", "/api/limits", json=limits)

    async def create_preview(self, container: str, port: int, label: str = "") -> dict:
        return await self._call("POST", "/api/previews", json={"container": container, "port": port, "label": label})

    async def delete_preview(self, preview_id: str) -> None:
        if preview_id:
            try:
                await self._call("DELETE", f"/api/previews/{preview_id}")
            except StoaError:
                pass

    async def deploy(self, name: str, source: Path, manifest: dict, most: int | None = None) -> dict:
        """Package a workspace directory and publish it as the app's new live release. `most`: how many bytes there may be in it, which
        is looked at while packing. A file can say it has terabytes and take up nothing."""
        most = most or _local_most()
        # What an agent deploys is in a workspace its code can change while we read it: reach it without following links.
        threads, under = self.cfg.threads_dir.resolve(), ""
        root = source
        if threads in source.parents:
            root = threads / source.relative_to(threads).parts[0] / "workspace"
            under = source.relative_to(root).as_posix() if root in source.parents else ""
        tree = Tree(root)
        if not (tree.is_dir(under) if under else root.is_dir()):
            raise StoaError(f"source directory does not exist: {source.name}", 400)
        tmp = tempfile.NamedTemporaryFile(prefix="wardroom-deploy-", suffix=".tar.gz", delete=False)
        tmp.close()
        path = Path(tmp.name)

        def pack() -> None:
            left, files = most, MOST_FILES

            def add(tar: tarfile.TarFile, at: str, name: str, depth: int = 0) -> None:
                nonlocal left, files
                if depth > MOST_DEEP:
                    raise StoaError(f"folders in it are more than {MOST_DEEP} deep", 413)
                for entry, st in sorted(tree.entries(at), key=lambda e: e[0]):
                    here, there = f"{at}/{entry}" if at else entry, f"{name}/{entry}"
                    info = tarfile.TarInfo(there)
                    info.mtime, info.mode = int(st.st_mtime), stat.S_IMODE(st.st_mode) & 0o777
                    if entry in SKIP_DIRS:
                        continue
                    files -= 1
                    if files < 0:
                        raise StoaError(f"the app has more than {MOST_FILES:,} files. Leave out what is not needed to run it", 413)
                    if stat.S_ISDIR(st.st_mode):
                        info.type = tarfile.DIRTYPE
                        tar.addfile(info)
                        add(tar, here, there, depth + 1)
                    elif stat.S_ISLNK(st.st_mode):
                        info.type, info.linkname = tarfile.SYMTYPE, tree.link(here)      # Stoa refuses one that leads outside
                        tar.addfile(info)
                    elif stat.S_ISREG(st.st_mode):
                        with tree.open(here) as f:
                            info.size = os.fstat(f.fileno()).st_size
                            left -= info.size
                            if left < 0:
                                raise StoaError(f"the app has more than {most // 1_048_576:,} MB of files, which is as much as it may. Leave out what is not needed to run it", 413)
                            tar.addfile(info, f)
            with tarfile.open(path, "w:gz") as tar:
                add(tar, under, ".")

        try:
            try:
                await asyncio.to_thread(pack)
            except OSError as e:
                raise StoaError(f"the source could not be packaged: {e.strerror or e}", 400) from e
            await self._call("GET", "/api/health", timeout=aiohttp.ClientTimeout(total=10))         # whose files these are is not for whatever else may be there
            digest = await asyncio.to_thread(_digest, path)
            header = base64.urlsafe_b64encode(json.dumps(manifest).encode()).decode()
            with path.open("rb") as fh:
                return await self._call("PUT", f"/api/apps/{name}/releases", data=fh, digest=digest,
                                        headers={"X-Stoa-Manifest": header, "Content-Type": "application/gzip"})
        finally:
            path.unlink(missing_ok=True)
