"""Who may call each route of the API, declared where the route is.

  PUBLIC   no sign-in: health, and signing in itself
  USER     anyone signed in; what comes back is limited to their own records by `viewer.py`
  MEMBER   the route names a record, which has to be in a namespace the caller is in. Any other is answered exactly like
           one that does not exist, so that nobody can find out which records there are
  STEWARD  the same, and the caller has to be the owner of the thread it belongs to or a manager of the namespace
  HOST     the app host (Stoa), which signs what it asks and is not anybody: whether a visitor may open an app (hosting.py)
  ADMIN    what belongs to the whole install

A route cannot be added without one: `Routes` asks for it, checks it against the names in the path, and `check` refuses
to start the service if a route was added some other way.
"""
from __future__ import annotations

import hmac
import re
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request

from .db import NotFound
from .viewer import Viewer, Viewers

PUBLIC, USER, MEMBER, STEWARD, ADMIN, HOST = "public", "user", "member", "steward", "admin", "host"
# path parameter -> (table, what the record is called)
RECORDS = {"thread_id": ("threads", "thread"), "message_id": ("messages", "message"), "task_id": ("tasks", "task"),
           "schedule_id": ("schedules", "schedule"), "agent_id": ("agents", "agent"), "mission_id": ("missions", "mission"),
           "sandbox_id": ("sandboxes", "sandbox"), "memory_id": ("memory", "memory"), "namespace_id": ("namespaces", "namespace"), "request_id": ("requests", "request"), "goal_id": ("goals", "goal"),
           "app_id": ("apps", "app")}
# parameters that name no record of a table: the handler looks these up through the caller's view
OTHER = {"post_id", "role", "verb", "user_id"}


def sign(key: bytes, what: str, nonce: str, about: str, body: bytes) -> str:
    """What the two services put beside what they say to each other (stoa/stoa/gate.py has the same)."""
    return hmac.new(key, f"{what}\n{nonce}\n{about}\n".encode() + body, "sha256").hexdigest()


def signed(key: bytes, what: str, nonce: str, about: str, body: bytes, signature: str) -> bool:
    return bool(key) and hmac.compare_digest(sign(key, what, nonce, about, body).encode(), signature.encode())


class Routes:
    def __init__(self, router: APIRouter, viewers: Viewers, host_key: Callable[[], bytes] = lambda: b""):
        self.router = router
        self.host_key = host_key
        self.viewers = viewers
        self.declared: dict[tuple[str, str], str] = {}

    async def viewer(self, request: Request) -> Viewer:
        """For handlers: `v: Viewer = Depends(routes.viewer)`, everything the caller may read. (`async` keeps it on the
        event loop; FastAPI would run a plain function on another thread.)"""
        return await self.viewers.ready(request.state.user)

    def _guard(self, access: str, names: list[str]) -> Callable:
        async def guard(request: Request) -> None:
            if access == PUBLIC:
                return
            if access == HOST:
                sent = request.headers
                if not signed(self.host_key(), "ask", sent.get("x-gate-nonce", ""), request.url.path, await request.body(), sent.get("x-gate-sign", "")):
                    raise HTTPException(401, "This is for the app host.")
                return
            user = getattr(request.state, "user", None)
            if not user:
                raise HTTPException(401, "Not signed in.")
            if access == ADMIN and user["role"] != "admin":
                raise HTTPException(403, "Only an administrator can do this.")
            if names:
                await self.viewers.ready(user)
            for name in names:
                table, what = RECORDS[name]
                value = request.path_params[name]
                if not self.viewers.of(user).db.val(f"SELECT 1 FROM {table} WHERE id=?", value):
                    raise NotFound(f"{what} {value} not found")
                if access == STEWARD and not steward(self.viewers.of(user), name, value):
                    raise HTTPException(403, "Only the thread's owner or a manager of its namespace can do this." if name != "namespace_id"
                                        else "Only a manager of the namespace can do this.")
            request.state.admitted = [(RECORDS[name][0], request.path_params[name]) for name in names]           # what is not found from here on is not for lack of an id (api.py)
        return guard

    def _add(self, method: str, path: str, access: str) -> Callable:
        names = re.findall(r"\{(\w+)", path)
        unknown = [n for n in names if n not in RECORDS and n not in OTHER]
        if unknown:
            raise RuntimeError(f"{method} {path}: say in routes.py what '{unknown[0]}' names")
        records = [n for n in names if n in RECORDS]
        if access not in (PUBLIC, USER, MEMBER, STEWARD, ADMIN, HOST) or (access in (MEMBER, STEWARD)) != bool(records):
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


def steward(viewer: Viewer, name: str, value: str) -> bool:
    """Whether the caller owns the thread this record belongs to, or manages its namespace."""
    if name == "namespace_id":
        return bool(viewer.db.val("SELECT 1 FROM members WHERE namespace_id=? AND user_id=? AND role='manager'", value, viewer.id))
    if name == "app_id" and viewer.db.val("SELECT 1 FROM apps a JOIN members m ON m.namespace_id=a.namespace_id WHERE a.id=? AND m.user_id=? AND m.role='manager'", value, viewer.id):
        return True              # also once the thread it was made in is deleted
    thread = value if name == "thread_id" else viewer.db.val(f"SELECT thread_id FROM {RECORDS[name][0]} WHERE id=?", value)
    return bool(viewer.db.val("SELECT 1 FROM threads t WHERE t.id=? AND (t.owner_id=? OR EXISTS (SELECT 1 FROM members m WHERE "
                              "m.namespace_id=t.namespace_id AND m.user_id=? AND m.role='manager'))", thread, viewer.id, viewer.id))


def known(viewer: Viewer, name: str, value: Any) -> None:
    """A record named in a request's body, checked like one in the path."""
    table, what = RECORDS[name]
    if value and not viewer.db.val(f"SELECT 1 FROM {table} WHERE id=?", str(value)):
        raise ValueError(f"unknown {what} '{value}'")
