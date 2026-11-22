"""Client for Stoa, the app-hosting service that runs alongside Wardroom (see docs/API.md §3)."""
from __future__ import annotations

import asyncio
import base64
import json
import tarfile
import tempfile
from pathlib import Path

import aiohttp

from .config import Config

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".wardroom", ".lyceum", ".home", ".pytest_cache"}


class StoaError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


class Stoa:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._session: aiohttp.ClientSession | None = None

    def _token(self) -> str:
        try:
            return self.cfg.stoa_token_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600, connect=5))
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _call(self, method: str, path: str, **kw):
        http = await self._http()
        headers = {"Authorization": f"Bearer {self._token()}", **kw.pop("headers", {})}
        try:
            async with http.request(method, f"{self.cfg.stoa_url}{path}", headers=headers, **kw) as resp:
                text = await resp.text()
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

    async def create_preview(self, container: str, port: int, label: str = "") -> dict:
        return await self._call("POST", "/api/previews", json={"container": container, "port": port, "label": label})

    async def delete_preview(self, preview_id: str) -> None:
        if preview_id:
            try:
                await self._call("DELETE", f"/api/previews/{preview_id}")
            except StoaError:
                pass

    async def deploy(self, name: str, source: Path, manifest: dict) -> dict:
        """Package a workspace directory and publish it as the app's new live release."""
        if not source.is_dir():
            raise StoaError(f"source directory does not exist: {source.name}", 400)
        tmp = tempfile.NamedTemporaryFile(prefix="wardroom-deploy-", suffix=".tar.gz", delete=False)
        tmp.close()
        path = Path(tmp.name)

        def pack() -> None:
            def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
                parts = Path(info.name).parts
                return None if any(p in SKIP_DIRS for p in parts) else info
            with tarfile.open(path, "w:gz") as tar:
                tar.add(source, arcname=".", filter=keep)

        try:
            await asyncio.to_thread(pack)
            header = base64.urlsafe_b64encode(json.dumps(manifest).encode()).decode()
            with path.open("rb") as fh:
                return await self._call("PUT", f"/api/apps/{name}/releases", data=fh,
                                        headers={"X-Stoa-Manifest": header, "Content-Type": "application/gzip"})
        finally:
            path.unlink(missing_ok=True)
