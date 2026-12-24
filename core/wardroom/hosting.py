"""Hosted apps and previews: whose they are, who may open them, and how somebody who is signed in here gets into one there.

An app belongs to the namespace of the thread that deployed it. Its members see and manage it. Besides them, those may open
it whom its thread's owner or a manager of the namespace has let in: people by name, or everybody who can sign in here. There
is no way to open one to the internet.

Stoa runs apps and knows each only by its id, which is also its address: `app-` and ten random characters on a shared install. So
two namespaces can use the same name without either learning of the other, and an address says nothing about the app. Stoa asks
here, on every request, whether a visitor may go on (stoa/stoa/gate.py has the other half, and says how the hand-over works).
A visit counts only together with the session it came from, so whatever ends the session, or the right to open the app, ends it.

An install without sign-in has one user, whose apps are open to whoever reaches this machine's loopback, under their own names,
as they always were: there the id is the name, and rows are made for apps that Stoa already has.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from .crypto import CryptoError, KMSUnavailable
from .db import ADMINS, LOCAL, NotFound, now
from .stoa_client import StoaError
from .waits import event_or_time

if TYPE_CHECKING:
    from .app import App
    from .sessions import SessionStore
    from .viewer import Viewer

log = logging.getLogger("wardroom")
LABEL = re.compile(r"app-[a-z0-9]{10}|p-[a-z0-9]{6,8}")
RANDOM = re.compile(r"[A-Za-z0-9_-]{43}")
LETTERS = "abcdefghijklmnopqrstuvwxyz0123456789"
CODE_SECONDS = 10               # the browser is on its way with it, and stops nowhere
MAX_CODES = 5000
CODES_PER_SESSION = 20
VISITS_PER_SESSION = 10         # to one app: a few tabs that opened at once
SWEEP_SECONDS = 60
UNKNOWN = "unknown-apps"        # a setting: apps that Stoa has and this database does not, and for how many seconds that has been so
KEEP_UNKNOWN = 30 * 86_400      # of time in which the service was there: as long as copies of the database are kept
NO_ADDRESS = ("Hosted apps and previews are not available on this shared Wardroom, because it has no address for them yet. "
              "An administrator can set one up: docs/SHARED.md, “Hosted apps”.")
NOBODY = "Nobody who can be added goes by that. Check the spelling. People can be added once they have signed in here for the first time."


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Hosting:
    def __init__(self, app: "App"):
        self.app, self.db, self.cfg = app, app.db, app.cfg
        self.sessions: SessionStore | None = None          # of a shared install (api.py)
        self._codes: OrderedDict[str, dict] = OrderedDict()
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._deploying: set[str] = set()                  # apps whose deploy is under way
        self._swept = 0.0
        self._poked = asyncio.Event()
        self.stopping = False              # read by run(), which a swallowed cancellation would otherwise keep going (waits.py)

    @property
    def shared(self) -> bool:
        return self.app.store.shared

    def url(self, label: str) -> str:
        scheme, _, host = self.cfg.apps_url.partition("://")
        return f"{scheme}://{label}.{host}/"

    # ------------------------------------------------------------------ whether there is any
    async def why_not(self) -> str:
        """Why nothing can be hosted here, or ""."""
        return self.why(await self.app.stoa.health()) if self.cfg.apps_url or not self.shared else NO_ADDRESS

    def why(self, health: dict | None) -> str:
        """The same, for who has asked the app host already. Where it is not running, Windows takes two seconds to say so."""
        if self.shared and not self.cfg.apps_url:
            return NO_ADDRESS
        if not health:
            return "The app host (Stoa) is not running."
        if self.shared and health.get("apps_url") != self.cfg.apps_url:
            return ("Hosted apps and previews are not available on this shared Wardroom, because the app host (Stoa) was started with other settings: "
                    "it needs the same WARDROOM_ variables.")
        return ""

    async def no_services(self) -> str:
        """Why no app with a server of its own can run on a shared install, although static ones can."""
        return ((await self.app.stoa.health()) or {}).get("services", "") if self.shared else ""

    async def require(self) -> None:
        why = await self.why_not() if self.shared else ""        # a local install finds out by asking for what it wants
        if why:
            raise StoaError(why, 503)

    # ------------------------------------------------------------------ for agents
    def _named(self, namespace_id: str, name: str) -> dict:
        for r in self.db.all("SELECT * FROM apps WHERE namespace_id=? AND gone_at IS NULL", namespace_id):
            if r["name"] == name:
                return r
        raise NotFound(f"no app named '{name}'")

    def _room(self, namespace_id: str, owner: str | None) -> None:
        limits = self.app.store.shared_limits()
        if limits["max_apps"] and self.db.val("SELECT COUNT(*) FROM main.apps") >= limits["max_apps"]:        # with those still to be removed
            raise ValueError("This Wardroom has as many hosted apps as it may. An administrator can raise the limit.")
        for column, value, key, whose in (("namespace_id", namespace_id, "max_apps_per_namespace", "This namespace has"), ("created_by", owner, "max_apps_per_user", "This thread's owner has")):
            count, most = self.db.val(f"SELECT COUNT(*) FROM apps WHERE {column}=? AND gone_at IS NULL", value), limits[key]
            if most and count >= most:
                raise ValueError(f"{whose} {count} hosted apps, which is as many as allowed. One has to be deleted on the Apps page first, or an administrator raises the limit.")

    async def deploy(self, thread_id: str, name: str, source: Path, manifest: dict) -> dict:
        """Publish a release of the app with this name in the thread's namespace, which is a new app if there is none."""
        stoa, store = self.app.stoa, self.app.store
        if not self.shared:
            made = await stoa.deploy(name, source, manifest)
            self._adopt([{"manifest": manifest, **made}])
            self.app.events.emit("app.changed", {"name": name}, thread_id)
            return made
        await self.require()
        namespace = store.namespace_of(thread_id)
        async with self._locks.setdefault((namespace, name), asyncio.Lock()):
            try:
                row, new = self._named(namespace, name), False
            except NotFound:
                self._room(namespace, store.owner_of(thread_id))
                row, new = {"id": "app-" + "".join(secrets.choice(LETTERS) for _ in range(10)), "namespace_id": namespace, "thread_id": thread_id, "name": name,
                            "created_by": store.owner_of(thread_id), "created_at": now()}, True
                self.db.insert("apps", row)              # before the app: there is never one that is nobody's
            self._deploying.add(row["id"])
            try:
                await self._tell_limits()
                # What it is called and what it is for stay here, where they are encrypted.
                made = await stoa.deploy(row["id"], source, {k: v for k, v in manifest.items() if k not in ("description", "thread_id")},
                                         store.shared_limits()["app_disk_mb"] * 1_048_576)
            except BaseException as e:
                self._deploying.discard(row["id"])
                if new:
                    self.db.run("UPDATE apps SET gone_at=? WHERE id=? AND gone_at IS NULL", now(), row["id"])
                    if isinstance(e, StoaError):
                        await self.clear()
                raise
            self._deploying.discard(row["id"])
            if self.db.val("SELECT 1 FROM main.apps WHERE id=? AND gone_at IS NULL", row["id"]) is None:       # deleted meanwhile, by whichever way
                await self.clear()
                raise ValueError(f"The app '{name}' was deleted while it was being deployed, so it was not kept.")
            changes = {"description": str(manifest.get("description") or "")[:2000]}
            if not row["thread_id"]:                      # the thread it was made in is gone: whoever goes on with it is asked from now on
                changes["thread_id"] = thread_id
            self.db.update("apps", row["id"], **changes)
        self._changed(namespace, row["id"])
        return {**made, "name": name}

    async def status(self, thread_id: str, name: str) -> dict:
        if not self.shared:
            return await self.app.stoa.app(name)
        await self.require()
        return {**await self.app.stoa.app(self._named(self.app.store.namespace_of(thread_id), name)["id"]), "name": name}

    async def logs(self, thread_id: str, name: str, lines: int) -> str:
        label = self._named(self.app.store.namespace_of(thread_id), name)["id"] if self.shared else name
        return (await self.app.stoa.logs(label, lines)).get("text", "")

    async def names(self, thread_id: str) -> list[dict]:
        """The apps an agent can see: those of its namespace."""
        apps = await self._from_stoa()
        if not self.shared:
            return list(apps.values())
        return [{**apps[r["id"]], "name": r["name"], "manifest": {"description": r["description"]}}
                for r in self.db.all("SELECT * FROM apps WHERE namespace_id=? AND gone_at IS NULL ORDER BY created_at", self.app.store.namespace_of(thread_id)) if r["id"] in apps]

    async def _from_stoa(self) -> dict[str, dict]:
        await self.require()
        return {a["name"]: a for a in await self.app.stoa.apps()}

    # ------------------------------------------------------------------ for people
    async def listing(self, v: "Viewer") -> list[dict]:
        apps = await self._from_stoa()
        if not self.shared:
            self._adopt(list(apps.values()))
            return [self._local(a) for a in apps.values()]
        return [self._obj(v, r, apps.get(r["id"])) for r in v.db.all("SELECT id FROM apps ORDER BY created_at")]

    async def one(self, v: "Viewer", app_id: str) -> dict:
        found = await self.app.stoa.app(app_id) if not self.shared else (await self._from_stoa()).get(app_id)
        return self._obj(v, {"id": app_id}, found) if self.shared else self._local(found)

    @staticmethod
    def _local(a: dict) -> dict:
        return {**a, "id": a["name"]}

    def _obj(self, v: "Viewer", r: dict, found: dict | None) -> dict:
        """An app of a shared install for somebody in its namespace: what Stoa says of it, and what is only known here."""
        from .routes import steward
        row = v.db.one("SELECT id, namespace_id, thread_id, everyone, tell_visitor, created_by, created_at FROM apps WHERE id=?", r["id"])
        found = found or {"status": "failed", "status_detail": "The app host does not have this app any more. Have it deployed again, or delete it.", "kind": "", "releases": [], "url": self.url(r["id"])}
        name, description = self._said(v.db, r["id"])
        people = self.db.all("SELECT u.id, u.name, u.email, u.email_verified FROM app_people p JOIN users u ON u.id=p.user_id WHERE p.app_id=? ORDER BY u.name COLLATE NOCASE", r["id"])
        return {**found, "id": r["id"], "name": name, "namespace_id": row["namespace_id"], "created_at": row["created_at"],
                "manifest": {**found.get("manifest", {}), "description": description, "thread_id": row["thread_id"], "env": {}},       # its values may be secrets
                "by": {"id": row["created_by"], "name": self.app.store.user_name(row["created_by"])}, "steward": steward(v, "app_id", r["id"]),
                "access": {"everyone": bool(row["everyone"]), "tell_visitor": bool(row["tell_visitor"]), "people": [{**p, "email_verified": bool(p["email_verified"])} for p in people]}}

    @staticmethod
    def _said(db: Any, app_id: str) -> tuple[str, str]:
        try:
            row = db.one("SELECT name, description FROM apps WHERE id=?", app_id) or {}
            return row.get("name") or "An app", row.get("description") or ""
        except KMSUnavailable:
            raise
        except CryptoError:
            return "An app whose name cannot be read", ""

    async def open_to(self, user_id: str) -> list[dict]:
        """Apps of other namespaces that somebody may open: enough to do that, and nothing about how they are run."""
        if not self.shared:
            return []
        rows = self.db.all("SELECT id, namespace_id, created_by, tell_visitor FROM main.apps WHERE gone_at IS NULL AND (everyone=1 OR id IN (SELECT app_id FROM app_people WHERE user_id=?)) "
                           "AND namespace_id NOT IN (SELECT namespace_id FROM members WHERE user_id=?) ORDER BY created_at LIMIT 500", user_id, user_id)
        out = []
        for r in rows:
            if self.may_open(user_id, r["id"]) is None:
                continue
            if self.db.seal:
                try:
                    await self.db.seal.warm([r["namespace_id"]])
                except KMSUnavailable:
                    raise
                except CryptoError:
                    pass
            name, description = self._said(self.db, r["id"])
            out.append({"id": r["id"], "name": name, "description": description, "url": self.url(r["id"]), "by": self.app.store.user_name(r["created_by"]), "tells_you": bool(r["tell_visitor"])})
        return out

    async def act(self, v: "Viewer", app_id: str, verb: str, body: dict) -> dict:
        await self.require()
        found = await self.app.stoa.action(app_id, verb, body)
        if not self.shared:
            self.app.events.emit("app.changed", {"name": app_id}, to=ADMINS)
            return self._local(found)
        self._changed(self._namespace(app_id), app_id)
        return self._obj(v, {"id": app_id}, found)

    async def delete(self, app_id: str) -> None:
        """Nobody can open it from this moment. If the app host is away, it goes with its data as soon as that is back."""
        if not self.shared:
            await self.app.stoa.delete(app_id)
            self.db.run("DELETE FROM apps WHERE id=?", app_id)
            self.app.events.emit("app.changed", {"name": app_id}, to=LOCAL)
            return
        people = self._audience(app_id)
        self.db.update("apps", app_id, gone_at=now())
        await self.clear()
        self._changed(people[0], app_id, people[1:])

    # ------------------------------------------------------------------ who may open one
    def set_access(self, app_id: str, everyone: bool | None, tell_visitor: bool | None) -> None:
        self._only_shared()
        before = self._audience(app_id)
        changes = {k: int(v) for k, v in (("everyone", everyone), ("tell_visitor", tell_visitor)) if v is not None}
        self.db.update("apps", app_id, **changes)
        self._changed(before[0], app_id, before[1:])

    def let_in(self, app_id: str, who: str, by: str) -> dict | None:
        """Add somebody by email, name or id. What is kept is who they are: an address can be somebody else's later. People choose their
        names themselves, and some providers let them enter any address. So unless it is an address that the provider has confirmed, or
        an id, nobody is added yet: what is known of them is returned, to be looked at."""
        self._only_shared()
        wanted = " ".join(who.split()).casefold()
        people = self.db.all("SELECT id, name, email, email_verified FROM users WHERE status='active'")
        if "@" in wanted:                        # an address is never taken for a name: somebody may have called themselves that
            found = [u for u in people if wanted == (u["email"] or "").strip().casefold()]
            found = [u for u in found if u["email_verified"]] or found
        else:
            found = [u for u in people if u["id"] == who] or [u for u in people if wanted and wanted == " ".join((u["name"] or "").split()).casefold()]
        if not found:
            raise ValueError(NOBODY)
        if len(found) > 1:
            raise ValueError("More than one person goes by that. Choose the right one from the list, or use the other of name and address.")
        namespace = self._namespace(app_id)
        if self.db.val("SELECT 1 FROM members WHERE namespace_id=? AND user_id=?", namespace, found[0]["id"]):
            raise ValueError(f"{found[0]['name'] or found[0]['email']} is in the app's namespace, and can open it already.")
        if found[0]["id"] != who and not ("@" in wanted and found[0]["email_verified"]):
            return {**found[0], "email_verified": bool(found[0]["email_verified"])}
        self.db.run("INSERT OR IGNORE INTO app_people (app_id, user_id, added_by, added_at) VALUES (?, ?, ?, ?)", app_id, found[0]["id"], by, now())
        self._changed(namespace, app_id, [found[0]["id"]])
        return None

    def let_out(self, app_id: str, user_id: str) -> None:
        if self.db.run("DELETE FROM app_people WHERE app_id=? AND user_id=?", app_id, user_id).rowcount:
            self._changed(self._namespace(app_id), app_id, [user_id])

    def may_open(self, user_id: str, label: str) -> dict | None:
        """{'tell'}: whether the app is told who is there. None if there is no such app, or they may not open it."""
        if label.startswith("p-"):
            row = self._sandbox_of_preview(label[2:])
            return {"tell": False} if row and self._member(row["namespace_id"], user_id) else None
        row = self.db.one("SELECT id, namespace_id, everyone, tell_visitor FROM main.apps WHERE id=? AND gone_at IS NULL", label)
        # What somebody has for themselves rests while they are disabled, also for those they let in.
        if not row or self.db.val("SELECT 1 FROM main.namespaces n LEFT JOIN users u ON u.id=n.id WHERE n.id=? AND n.kind='private' AND COALESCE(u.status, '') != 'active'", row["namespace_id"]):
            return None
        allowed = row["everyone"] or self._member(row["namespace_id"], user_id) or self.db.val("SELECT 1 FROM app_people WHERE app_id=? AND user_id=?", label, user_id)
        return {"tell": bool(row["tell_visitor"])} if allowed else None

    def _member(self, namespace_id: str, user_id: str) -> bool:
        return bool(self.db.val("SELECT 1 FROM members WHERE namespace_id=? AND user_id=?", namespace_id, user_id))

    def _sandbox_of_preview(self, preview_id: str) -> dict | None:

        for r in self.db.all("SELECT s.previews, t.namespace_id, t.owner_id FROM sandboxes s JOIN main.threads t ON t.id=s.thread_id WHERE s.previews != '[]' AND s.status != 'destroyed'"):
            if any(p.get("id") == preview_id for p in json.loads(r["previews"])):
                return r
        return None

    # ------------------------------------------------------------------ the hand-over
    def _told(self, user_id: str, label: str) -> bool:
        return bool(self.db.val("SELECT 1 FROM app_told WHERE app_id=? AND user_id=?", label, user_id))

    def to_be_told(self, user_id: str, label: str) -> dict | None:
        """{name, by} of an app that learns who visits it, for somebody who may open it and has not been told that yet."""
        allowed = self.may_open(user_id, label)
        if not allowed or not allowed["tell"] or self._told(user_id, label):
            return None
        by = self.db.val("SELECT created_by FROM main.apps WHERE id=?", label)
        return {"name": self._said(self.db, label)[0], "by": self.app.store.user_name(by)}

    def was_told(self, user_id: str, label: str) -> None:
        if self.to_be_told(user_id, label):
            self.db.run("INSERT OR IGNORE INTO app_told (app_id, user_id, told_at) VALUES (?, ?, ?)", label, user_id, now())

    def begin(self, session_id: str, label: str, state: str, to: str) -> str | None:
        """The address to send the browser to, with a code. None if whoever has this session may not open the app."""
        from .signin import local_path
        user = self.sessions.check(session_id, touch=False) if self.sessions and self.cfg.apps_url else None
        if not user or not LABEL.fullmatch(label) or not RANDOM.fullmatch(state) or self.may_open(user.id, label) is None:
            return None
        session, code, at = digest(session_id), secrets.token_urlsafe(32), time.monotonic()
        mine = [k for k, c in self._codes.items() if c["session"] == session]
        for k in [k for k, c in self._codes.items() if c["until"] <= at] + mine[:max(0, len(mine) - CODES_PER_SESSION + 1)]:
            self._codes.pop(k, None)
        while len(self._codes) >= MAX_CODES:
            self._codes.popitem(last=False)
        self._codes[digest(code)] = {"session": session, "label": label, "state": state, "to": local_path(to), "until": at + CODE_SECONDS}
        return f"{self.url('enter')}?{urlencode({'app': label, 'code': code, 'state': state})}"          # not the app's own host: its scripts could read this

    def redeem(self, label: str, code: str, state: str) -> dict | None:
        """A visit for a code: `{visit, to}`. The code is used up by asking, whatever the answer."""
        c = self._codes.pop(digest(code), None)
        if not c or c["until"] <= time.monotonic() or c["label"] != label or not secrets.compare_digest(c["state"].encode(), state.encode()):
            return None
        user = self.sessions.good(c["session"]) if self.sessions else None
        if not user or self.may_open(user.id, label) is None:
            return None
        visit = secrets.token_urlsafe(32)
        with self.db.tx():
            self.db.run("DELETE FROM visits WHERE session_hash NOT IN (SELECT id_hash FROM sessions)")
            self.db.run("DELETE FROM visits WHERE id_hash IN (SELECT id_hash FROM visits WHERE session_hash=? AND app_id=? ORDER BY created_at DESC LIMIT -1 OFFSET ?)",
                        c["session"], label, VISITS_PER_SESSION - 1)
            self.db.insert("visits", {"id_hash": digest(visit), "session_hash": c["session"], "user_id": user.id, "app_id": label, "created_at": now()})
        return {"visit": visit, "to": c["to"]}

    def check(self, label: str, visit: str) -> dict:
        """What Stoa asks on every request: `{ok, visitor?}`. Everything it depends on is looked at anew. `visit` is its hash."""
        row = self.db.one("SELECT session_hash, user_id FROM visits WHERE id_hash=? AND app_id=?", visit, label)
        user = self.sessions.good(row["session_hash"]) if row and self.sessions else None
        allowed = self.may_open(user.id, label) if user and row and user.id == row["user_id"] else None
        if user is None or allowed is None or (allowed["tell"] and not self._told(user.id, label)):          # then they come by here again, and are told
            return {"ok": False}
        return {"ok": True, "who": digest(user.id)[:16], "owner": digest(self._owner_of(label) or "")[:16], **({"visitor": {"name": user.name, "email": user.email, "email_verified": user.email_verified}} if allowed["tell"] else {})}

    def _owner_of(self, label: str) -> str | None:
        """Whose thread made it: what is open in all of their apps together has a limit."""
        if label.startswith("p-"):
            row = self._sandbox_of_preview(label[2:])
            return row["owner_id"] if row else None
        return self.db.val("SELECT created_by FROM main.apps WHERE id=?", label)

    # ------------------------------------------------------------------ what happens around apps
    def _only_shared(self) -> None:
        if not self.shared:
            raise ValueError("On an install without sign-in there is nobody to share an app with.")

    def _namespace(self, app_id: str) -> str:
        return self.db.val("SELECT namespace_id FROM main.apps WHERE id=?", app_id)

    def _audience(self, app_id: str) -> list[str]:
        """The app's namespace, and whoever else has it on their Apps page. (An app for everybody is news to nobody in particular.)"""
        return [self._namespace(app_id), *(r["user_id"] for r in self.db.all("SELECT user_id FROM app_people WHERE app_id=?", app_id))]

    def _changed(self, namespace_id: str, app_id: str, others: list[str] | tuple = ()) -> None:
        for audience in (namespace_id, *others):
            try:
                self.app.events.emit("app.changed", {"id": app_id}, to=audience)
            except CryptoError as e:          # under the key of whoever it is for. What was changed holds all the same: this only tells pages to look again
                log.warning("%s was not told that app %s changed: %s", audience, app_id, e)

    def _adopt(self, apps: list[dict]) -> None:
        """Rows for the apps of a local install, which Stoa may have had for longer than there have been any."""
        have = {r["id"] for r in self.db.all("SELECT id FROM main.apps WHERE namespace_id=?", LOCAL)}
        for a in apps:
            if a["name"] not in have:
                thread = (a.get("manifest") or {}).get("thread_id")
                self.db.insert("apps", {"id": a["name"], "namespace_id": LOCAL, "name": a["name"], "created_by": LOCAL, "created_at": a.get("created_at") or now(),
                                        "thread_id": thread if thread and self.db.val("SELECT 1 FROM main.threads WHERE id=?", thread) else None})

    async def rest_with(self, user_id: str) -> None:
        """Somebody was disabled: what they had for themselves stops. The first visit after they are back starts it again."""
        for r in self.db.all("SELECT id FROM main.apps WHERE namespace_id=? AND gone_at IS NULL", user_id):
            try:
                await self.app.stoa.action(r["id"], "sleep")
            except StoaError as e:
                log.warning("app %s of a disabled user could not be stopped: %s", r["id"], e)

    async def clear(self) -> None:
        """Have the app host remove what was deleted here, with its data. What it cannot do now is tried again."""
        for r in self.db.all("SELECT id FROM main.apps WHERE gone_at IS NOT NULL"):
            if r["id"] in self._deploying:       # Stoa may not have it yet. The deploy looks here again when it is done
                continue
            try:
                await self.app.stoa.delete(r["id"])
            except StoaError as e:
                if e.status != 404:
                    log.warning("app %s is still to be removed: %s", r["id"], e)
                    continue
            with self.db.tx():
                self.db.run("DELETE FROM app_people WHERE app_id=?", r["id"])
                self.db.run("DELETE FROM app_told WHERE app_id=?", r["id"])
                self.db.run("DELETE FROM visits WHERE app_id=?", r["id"])
                self.db.run("DELETE FROM apps WHERE id=?", r["id"])

    def drop_orphans(self) -> None:
        """The apps of a namespace go with it: when it is not there any more, or its key was destroyed."""
        for r in self.db.all("SELECT DISTINCT namespace_id AS id FROM main.apps WHERE gone_at IS NULL"):
            key = self.db.seal.ring.store.user(r["id"]) if self.db.seal else None
            if (key is not None and key["state"] == "destroyed") or not self.db.val("SELECT 1 FROM main.namespaces WHERE id=?", r["id"]):
                log.warning("namespace %s is gone, and its apps are removed", r["id"])
                self.db.run("UPDATE apps SET gone_at=? WHERE namespace_id=? AND gone_at IS NULL", now(), r["id"])

    async def look_for_unknown(self, seconds: float) -> None:
        """Apps that Stoa has and nobody here knows of. Nobody can open one, and it would go on running. It may be what is left of a deploy
        that was cut off; or this is an older copy of the database, and the newer one is about to be put back. So it is stopped at once and
        administrators are told, and it is deleted only after `KEEP_UNKNOWN`, counted in time that the service was there for."""
        there = {a["name"]: a for a in await self.app.stoa.apps()}
        known = {r["id"] for r in self.db.all("SELECT id FROM main.apps")}          # after asking: a row is there before its app
        before = self.db.get_setting(UNKNOWN, {})
        unknown = {i: before.get(i, -seconds) + seconds for i in there if i not in known and LABEL.fullmatch(i)}
        for i in unknown:
            if there[i]["status"] != "stopped":
                await self.app.stoa.action(i, "stop")
                log.warning("the app host has an app %s that is not in the database. It is stopped, and deleted after 30 days if that stays so", i)
        for i in [i for i, age in unknown.items() if age >= KEEP_UNKNOWN]:
            await self.app.stoa.delete(i)
            log.warning("the app %s, which was not in the database for 30 days, is deleted with its data", i)
            del unknown[i]
        if unknown != before:
            self.db.set_setting(UNKNOWN, unknown)

    def unknown(self) -> dict | None:
        """For administrators, while there are any (attention.py)."""
        found = self.db.get_setting(UNKNOWN, {}) if self.shared else {}
        if not found:
            return None
        days = max(1, round((KEEP_UNKNOWN - max(found.values())) / 86_400))
        return {"kind": "unknown_apps", "title": "Hosted apps that belong to nobody",
                "detail": f"{len(found)} {'is' if len(found) == 1 else 'are'} not in the database, and stopped. The first is deleted with its data in {days} {'day' if days == 1 else 'days'}. "
                          "If an older copy of the database was put back, put back the newest one.", "since": None}

    async def _tell_limits(self) -> None:
        limits = self.app.store.shared_limits()
        await self.app.stoa.set_limits({"memory_mb": limits["app_memory_mb"], "disk_mb": limits["app_disk_mb"], "idle_minutes": limits["app_idle_minutes"], "max_running": limits["max_apps_running"]})

    def poke(self) -> None:
        self._poked.set()

    async def sweep(self) -> None:
        if not self.shared:
            self._adopt(await self.app.stoa.apps())
            return
        self.drop_orphans()
        if await self.why_not():
            return
        await self._tell_limits()
        await self.clear()
        at, last = time.monotonic(), self._swept
        self._swept = at
        await self.look_for_unknown(min(at - last, 2 * SWEEP_SECONDS) if last else 0.0)

    async def run(self) -> None:
        while not self.stopping:
            self._poked.clear()
            try:
                await self.sweep()
                if not self.shared:
                    return                   # what Stoa had is known now, and what is new comes through here
            except StoaError:
                pass                         # it is not running, or not yet
            except Exception:
                log.exception("looking after hosted apps failed")
            await event_or_time(self._poked, SWEEP_SECONDS)
