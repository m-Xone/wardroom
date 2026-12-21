"""The routes of the security watch (docs/API.md §1.12). Members of a namespace see what was found in it, whole; whoever may answer for a
thread decides. Administrators see that something was found anywhere, and nothing of what it was about."""
from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import Body, Depends

from .routes import ADMIN, MEMBER, STEWARD, USER, Routes
from .viewer import Viewer
from .watch import finding_obj, listing

if TYPE_CHECKING:
    from .app import App


def mount(routes: Routes, core: "App") -> None:
    @routes.get("/watch", USER)
    async def watch(v: Viewer = Depends(routes.viewer)):
        """`{settings, findings, noticed}` of the namespaces the caller is in."""
        return {"settings": core.watch.describe(), **listing(v.db, v.store)}

    @routes.get("/watch/findings/{finding_id}", MEMBER)
    async def finding(finding_id: str, v: Viewer = Depends(routes.viewer)):
        return finding_obj(v.db, v.store, v.db.one("SELECT * FROM watch_findings WHERE id=?", finding_id), True)

    @routes.post("/watch/findings/{finding_id}/decide", STEWARD)
    async def decide(finding_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """`{decision: pause | go_on | stop | seen, reason?}`"""
        core.watch.decide(finding_id, str(body.get("decision") or ""), v.id, str(body.get("reason") or ""))
        return finding_obj(v.db, v.store, v.db.one("SELECT * FROM watch_findings WHERE id=?", finding_id), True)

    @routes.get("/watch/everybody", ADMIN)
    async def everybody():
        """Findings in every namespace: who, when, what kind and how serious."""
        return core.watch.everybody()

    @routes.post("/watch/everybody/{case_id}/decide", ADMIN)
    async def decide_for_the_install(case_id: str, body: dict = Body(...), v: Viewer = Depends(routes.viewer)):
        """`{decision: pause | go_on, reason?}`. Going on needs the owner of the thread as well."""
        core.watch.decide(case_id, str(body.get("decision") or ""), v.id, str(body.get("reason") or ""), admin=True)
        return next((f for f in core.watch.everybody(1000) if f["id"] == case_id), {})

    @routes.get("/watch/record", ADMIN)
    async def record(limit: int = 200, before: int | None = None):
        """Every step of the watch and of people about it, newest first. No route changes it."""
        return core.watch.log(limit, before)
