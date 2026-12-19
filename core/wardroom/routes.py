"""Who may call each route of the API, declared where the route is.

  PUBLIC   no sign-in: health, and signing in itself
  USER     anyone signed in; what comes back is limited to their own records by `viewer.py`
  OWNER    the route names a record, which has to be the caller's. Somebody else's is answered exactly like one that
           does not exist, so that nobody can find out which records there are
  ADMIN    what belongs to the whole install

A route cannot be added without one: `Routes` asks for it, checks it against the names in the path, and `check` refuses
to start the service if a route was added some other way.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request

from .db import NotFound
from .viewer import Viewer, Viewers

PUBLIC, USER, OWNER, ADMIN = "public", "user", "owner", "admin"
# path parameter -> (table, what the record is called)
RECORDS = {"thread_id": ("threads", "thread"), "message_id": ("messages", "message"), "task_id": ("tasks", "task"),
           "schedule_id": ("schedules", "schedule"), "agent_id": ("agents", "agent"), "mission_id": ("missions", "mission"),
           "sandbox_id": ("sandboxes", "sandbox"), "memory_id": ("memory", "memory")}
# parameters that name no record of a table: the handler looks these up through the caller's view
OTHER = {"post_id", "role", "name", "verb"}


class Routes:
    def __init__(self, router: APIRouter, viewers: Viewers):
        self.router = router
        self.viewers = viewers
        self.declared: dict[tuple[str, str], str] = {}

    async def viewer(self, request: Request) -> Viewer:
        """For handlers: `v: Viewer = Depends(routes.viewer)`, everything the caller may read. (`async` keeps it on the
        event loop; FastAPI would run a plain function on another thread.)"""
        return self.viewers.of(request.state.user)

    def _guard(self, access: str, names: list[str]) -> Callable:
        async def guard(request: Request) -> None:
            if access == PUBLIC:
                return
            user = getattr(request.state, "user", None)
            if not user:
                raise HTTPException(401, "Not signed in.")
            if access == ADMIN and user["role"] != "admin":
                raise HTTPException(403, "Only an administrator can do this.")
            for name in names:
                table, what = RECORDS[name]
                value = request.path_params[name]
                if not self.viewers.of(user).db.val(f"SELECT 1 FROM {table} WHERE id=?", value):
                    raise NotFound(f"{what} {value} not found")
        return guard

    def _add(self, method: str, path: str, access: str) -> Callable:
        names = re.findall(r"\{(\w+)", path)
        unknown = [n for n in names if n not in RECORDS and n not in OTHER]
        if unknown:
            raise RuntimeError(f"{method} {path}: say in routes.py what '{unknown[0]}' names")
        records = [n for n in names if n in RECORDS]
        if access not in (PUBLIC, USER, OWNER, ADMIN) or (access == OWNER) != bool(records):
            raise RuntimeError(f"{method} {path}: access '{access}' does not fit a path that names {records or 'no record'}")
        self.declared[(method, self.router.prefix + path)] = access
        return getattr(self.router, method.lower())(path, dependencies=[Depends(self._guard(access, records))])

    def get(self, path: str, access: str) -> Callable:
        return self._add("GET", path, access)

    def post(self, path: str, access: str) -> Callable:
        return self._add("POST", path, access)

    def patch(self, path: str, access: str) -> Callable:
        return self._add("PATCH", path, access)

    def put(self, path: str, access: str) -> Callable:
        return self._add("PUT", path, access)

    def delete(self, path: str, access: str) -> Callable:
        return self._add("DELETE", path, access)

    def check(self) -> None:
        for route in self.router.routes:
            for method in getattr(route, "methods", None) or ():
                if method != "HEAD" and (method, getattr(route, "path", "")) not in self.declared:
                    raise RuntimeError(f"{method} {getattr(route, 'path', route)} does not say who may call it (routes.py)")


def known(viewer: Viewer, name: str, value: Any) -> None:
    """A record named in a request's body, checked like one in the path."""
    table, what = RECORDS[name]
    if value and not viewer.db.val(f"SELECT 1 FROM {table} WHERE id=?", str(value)):
        raise ValueError(f"unknown {what} '{value}'")
