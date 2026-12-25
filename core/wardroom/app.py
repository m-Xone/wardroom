"""The application object: owns every service and the few operations that span several of them."""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time

from . import models
from .compaction import Compaction
from .config import Config
from .crypto import CryptoError
from .db import DB, EVERYONE, LOCAL, NotFound, SHARED_LIMITS, drop_thread, dumps, now
from .endpoint import Endpoint
from .engine import Engine
from .events import Events
from .decisions import Decisions
from .hosting import Hosting
from .jobs import Jobs
from .key_care import Care
from .lineage import Lineage
from .llm import make_provider, quiet_libraries
from .orchestrator import Orchestrator
from .namespaces import Namespaces
from .own_keys import REQUIRED, OwnKeys
from .recall import History
from .runtime import Runtime
from .sandbox import Sandboxes
from .stoa_client import Stoa
from .sealing import open_seal
from .store import Store
from .saving import Copy
from .upgrade import DatabaseError
from .watch import SETTING as WATCH, Watch
from .workspaces import Workspaces

VERBOSITY = ("terse", "normal", "detailed")
MAX_OPTIONS = 6


class App:
    reads_only = False

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.log = logging.getLogger("wardroom")
        self.started = time.time()
        cfg.home.mkdir(parents=True, exist_ok=True)
        cfg.threads_dir.mkdir(parents=True, exist_ok=True)
        if cfg.encryption and cfg.database_url and not cfg.encryption.key_database:          # config.py says so first
            raise DatabaseError("The keys of data on a server have to be on one as well.")
        self.copy = Copy(cfg.db_path, cfg.database_url, cfg.database_password_file) if cfg.database_url else None         # of what is on a server
        self.db = DB(cfg.db_path)
        try:
            if self.copy:
                self.copy.begin(self.db, cfg.encryption is not None)
            seal = None if self.db.server else open_seal(self.db.conn, cfg.home, cfg.encryption)
            if self.copy:
                self.copy.start()
        except BaseException:
            self.db.close()
            if self.copy:
                self.copy.give_up()
            raise
        if seal:
            self.db.use(seal)
        self.events = Events(self.db)
        self.store = Store(self.db, self.events)
        self.store.shared = cfg.oidc is not None
        self._same_kind_of_install()
        if self.store.shared:
            quiet_libraries()
        # Nobody can sign in as the local user of an install that has become a shared one, so nothing runs for them either.
        self.db.run("UPDATE users SET status=? WHERE id=?", "disabled" if self.store.shared else "active", LOCAL)
        # The user's custom endpoint and environment variables, in force before the provider exists: its first
        # client must already see them.
        self.endpoint = Endpoint(cfg, self.db)
        self.provider = make_provider(cfg, self.endpoint)
        self.keys = OwnKeys(self)
        self.stoa = Stoa(cfg)
        self.sandboxes = Sandboxes(self)
        self.orch = Orchestrator(self)
        self.lineage = Lineage(self)
        self.jobs = Jobs(self)
        self.workspaces = Workspaces(self)
        self.decisions = Decisions(self)
        self.namespaces = Namespaces(self)
        self.hosting = Hosting(self)
        self.compaction = Compaction(self)
        self.history = History(self.db)              # search over past transcripts (recall.py)
        if self.db.seal:                             # what it holds is as readable as what the keys open, so it goes when they do
            self.db.seal.ring.on_forget = self.history.forget_namespace
        self.watch = Watch(self)           # for agents that try to get out of what they are allowed
        self.runtime = Runtime(self)       # runs the agents; everybody else goes through:
        self.engine = Engine(self)
        self.care = Care(self)             # of the keys, and of the data of people who left
        self._runner: asyncio.Task | None = None
        self._host: asyncio.Task | None = None
        self._carer: asyncio.Task | None = None
        self._copier: asyncio.Task | None = None

    def _same_kind_of_install(self) -> None:
        """A setting that got lost must not quietly turn a shared install into a local one, where agents of everybody go
        on without the limits and pauses of a shared one."""
        if self.store.shared:
            self.db.set_setting("shared", True)
            self.db.run("UPDATE users SET status='active' WHERE status='aside'")
        elif self.db.get_setting("shared"):
            if not self.cfg.leave_shared:
                self.db.close()
                raise DatabaseError("This is the database of a shared install, and WARDROOM_OIDC_ISSUER is not set. Set it as it was. To use the "
                                    "database for a local install from now on, start once with WARDROOM_LEAVE_SHARED=1: everybody's threads but "
                                    "the local user's are set aside.")
            self.db.run("UPDATE users SET status='aside' WHERE id != ? AND status='active'", LOCAL)      # nothing runs for them
            self.db.run("DELETE FROM settings WHERE key='shared'")

    async def start(self) -> None:
        if self.copy:
            self._copier = asyncio.create_task(self.copy.watch())
        self.endpoint.ensure()             # the user's variables are in the process before the first model call
        await self.sandboxes.start()       # know the sandbox tier before the first agent is told about it
        self._runner = asyncio.create_task(self.runtime.run())
        self._host = asyncio.create_task(self.hosting.run())
        self.watch.start()
        if self.db.seal:
            self._carer = asyncio.create_task(self.care.run())

    async def stop(self) -> None:
        if self._carer:
            self._carer.cancel()
            await asyncio.gather(self._carer, return_exceptions=True)
        await self.runtime.shutdown()
        await self.watch.stop()
        if self._runner:
            self._runner.cancel()
            await asyncio.gather(self._runner, return_exceptions=True)
        if self._host:
            self.hosting.stopping = True
            self.hosting._poked.set()
            self._host.cancel()
            await asyncio.gather(self._host, return_exceptions=True)
        await self.stoa.close()
        if self.copy:
            if self._copier:
                self._copier.cancel()
                await asyncio.gather(self._copier, return_exceptions=True)
            await asyncio.to_thread(self.copy.end)
        self.endpoint.close()              # the process environment is as the service was started

    # ------------------------------------------------------------------ conversation entry point
    def writer(self, thread_id: str, user_id: str | None) -> dict | None:
        """Who is speaking, for a thread in which it could be one of several people."""
        return {"id": user_id, "name": self.store.user_name(user_id)} if user_id and self.store.is_shared(thread_id) else None

    def post_user_message(self, thread_id: str, content: str, user_id: str | None = None) -> dict:
        thread = self.store.thread_row(thread_id)
        asked = self.store.open_questions(thread_id)
        by = self.writer(thread_id, user_id)
        msg = self.store.add_message(thread_id, "user", content, meta={"by": by} if by else None)
        if asked:
            # Typing a reply is the other way to answer. It closes what was open, so that nothing keeps waiting on a
            # question the user believes they have dealt with; the lead is told, and asks again if it was not an answer.
            for q in asked:
                self._close_question(q, content, "message")
            listed = "\n".join(f"- {' '.join(q['content'].split())[:300]}" for q in asked)
            self.store.push(thread["lead_agent_id"], "notice",
                            "The user's next message was typed in the conversation while you had "
                            f"{'a question' if len(asked) == 1 else 'questions'} open to them, and that closed "
                            f"{'it' if len(asked) == 1 else 'them'}:\n{listed}\nRead the message as their answer. If it does "
                            "not answer a question you still need answered, ask it again with `ask_user`.", wake=False)
        self.store.push(thread["lead_agent_id"], "user_message", content, sender="user", data={"by": by} if by else None)
        self.engine.poke()
        return msg

    # ------------------------------------------------------------------ questions to the user
    def ask_user(self, agent: dict, question: str, options: list | None = None, mission_id: str | None = None,
                 default: str | None = None, default_after_minutes: float | None = None) -> dict:
        """Post a question from the lead with one-click options; it stays open until the user answers it."""
        question = (question or "").strip()
        if not question:
            raise ValueError("the question is empty")
        clean: list[dict] = []
        for o in options or []:
            if isinstance(o, str):
                o = {"label": o}
            label = " ".join(str((o or {}).get("label") or "").split())[:120] if isinstance(o, dict) else ""
            if not label:
                raise ValueError("every option needs a non-empty 'label'")
            if label.lower() in {c["label"].lower() for c in clean}:
                raise ValueError(f"option '{label}' is listed twice")
            clean.append({"label": label, "description": " ".join(str(o.get("description") or "").split())[:300]})
        if len(clean) == 1:
            raise ValueError("offer at least two options, or none for an open question")
        if len(clean) > MAX_OPTIONS:
            raise ValueError(f"offer at most {MAX_OPTIONS} options; the user can always type another answer")
        fallback = None
        if default or default_after_minutes:
            chosen = next((o["label"] for o in clean if o["label"].lower() == (default or "").strip().lower()), None)
            if not chosen:
                raise ValueError("`default` must be one of the options")
            if not default_after_minutes or float(default_after_minutes) < 30:
                raise ValueError("`default_after_minutes` must be at least 30, so that the user has a fair chance to answer")
            fallback = {"option": chosen, "at": now(float(default_after_minutes) * 60)}
        if mission_id:
            m = self.store.mission_row(mission_id)
            if m["thread_id"] != agent["thread_id"]:
                raise NotFound(f"mission {mission_id} not found")
            missions = [mission_id] if m["status"] in ("queued", "running") else []
        else:
            missions = self.orch.missions_waiting_on_lead(agent["thread_id"])
        return self.store.add_message(agent["thread_id"], "agent", question, agent["id"],
                                      meta={"kind": "question", "status": "open", "options": clean, "mission_ids": missions,
                                            **({"default": fallback} if fallback else {})})

    def _close_question(self, q: dict, answer: str, via: str, option: str | None = None) -> dict:
        meta = {**q["meta"], "status": "answered", "answered_at": now(),
                "answer": {"text": answer[:4000], "via": via, "option": option}}
        return self.store.set_message_meta(q["id"], meta)

    def answer_question(self, message_id: str, option: str | None = None, text: str | None = None, user_id: str | None = None) -> dict:
        """The user picked an option or typed another answer. Either way it reaches the lead as a message from them."""
        q = self.store.message_obj(self.store.message_row(message_id))
        meta = q["meta"]
        if meta.get("kind") != "question":
            raise ValueError("that message is not a question")
        if meta.get("status") != "open":
            raise ValueError("that question has already been answered")
        if option is not None:
            chosen = next((o for o in meta.get("options") or [] if o["label"] == option), None)
            if not chosen:
                raise ValueError(f"'{option}' is not one of the options")
            answer, via = chosen["label"], "option"
        else:
            answer, via = (text or "").strip(), "other"
            if not answer:
                raise ValueError("the answer is empty")
        by = self.writer(q["thread_id"], user_id)
        closed = self._close_question(q, answer, via, option)
        msg = self.store.add_message(q["thread_id"], "user", answer, meta={"kind": "answer", "question_id": message_id, **({"by": by} if by else {})})
        asked = " ".join(q["content"].split())
        asked = asked if len(asked) <= 400 else asked[:399] + "…"
        how = "chose the option" if via == "option" else "typed their own answer"
        lead = self.store.thread_row(q["thread_id"])["lead_agent_id"]
        self.store.push(lead, "user_message", f"In answer to your question \"{asked}\", the user {how}:\n\n{answer}", sender="user",
                        data={"question_id": message_id, **({"by": by} if by else {})})
        self.engine.poke()
        return {"question": closed, "message": msg}

    # ------------------------------------------------------------------ settings
    def apply_thread_settings(self, thread_id: str, changes: dict, actor: str, make_global: bool = False) -> dict:
        """Change model / effort / verbosity / tone / instructions for a thread. `actor` is 'user' (from the UI)
        or the id of the lead agent acting on the user's request."""
        thread = self.store.thread_row(thread_id)
        for key in ("profile", "defaults") if make_global else ():
            self.db.get_user_setting(thread["owner_id"], key)
        settings = json.loads(thread["settings"])
        if make_global and self.store.is_shared(thread_id):
            raise ValueError("this thread is in a shared namespace, so it changes nobody's own settings: use scope 'thread'")
        applied: dict = {}
        if changes.get("model") is not None:
            model_id = models.resolve(str(changes["model"]))
            if not model_id:
                raise ValueError(f"unknown model '{changes['model']}'. Available: {', '.join(models.CATALOG)}")
            applied["model"] = model_id
        if changes.get("effort") is not None:
            if changes["effort"] not in models.EFFORTS:
                raise ValueError(f"effort must be one of {models.EFFORTS}")
            applied["effort"] = changes["effort"]
        if changes.get("verbosity") is not None:
            if changes["verbosity"] not in VERBOSITY:
                raise ValueError(f"verbosity must be one of {list(VERBOSITY)}")
            applied["verbosity"] = changes["verbosity"]
        for key in ("tone", "instructions"):
            if changes.get(key) is not None:
                applied[key] = str(changes[key])[:4000]
        applied = {k: v for k, v in applied.items() if settings.get(k) != v or make_global}
        if not applied:
            return {}
        settings.update(applied)
        self.store.touch_thread(thread_id, settings=dumps(settings))
        agent_fields = {k: applied[k] for k in ("model", "effort") if k in applied}
        if agent_fields:
            # Takes effect on the lead's next model call. The prompt cache is model-scoped, so a switch rebuilds
            # it once; thinking blocks the new model cannot read are dropped by the API, not by us.
            self.store.set_agent(thread["lead_agent_id"], **agent_fields)
        if make_global:
            owner = thread["owner_id"]
            profile = {**self.store.profile(owner), **{k: applied[k] for k in ("verbosity", "tone", "instructions") if k in applied}}
            defaults = self.store.defaults(owner)
            if "model" in applied:
                defaults["lead_model"] = applied["model"]
            if "effort" in applied:
                defaults["lead_effort"] = applied["effort"]
            self.db.set_user_setting(owner, "profile", profile)
            self.db.set_user_setting(owner, "defaults", defaults)
            self.events.emit("settings.changed", {}, to=owner)
        summary = ", ".join(f"{k} = {v!r}" if k in ("tone", "instructions") else f"{k} = {v}" for k, v in applied.items())
        self.store.add_message(thread_id, "notice", f"Settings changed: {summary}",
                               meta={"kind": "settings_changed", "changes": applied})
        if actor == "user":
            self.store.add_system_note(thread["lead_agent_id"],
                                       f"Operator update: the user changed this thread's settings in the UI ({summary}). "
                                       "Follow the new settings from now on.")
        return applied

    @staticmethod
    def shared_part(patch: dict) -> list[str]:
        """What in a settings change is the install's rather than the user's own, and so for an administrator."""
        limits = patch.get("limits")
        return [k for k in ("endpoint", "egress", "sandbox", REQUIRED, WATCH) if patch.get(k) is not None] + \
            [k for k in SHARED_LIMITS if isinstance(limits, dict) and limits.get(k) is not None]

    def apply_global_settings(self, patch: dict, user_id: str = LOCAL) -> None:
        """Settings changed by `user_id`: their own, and the install's. The API lets only administrators send the latter."""
        for key in ("profile", "defaults", "limits"):
            self.db.get_user_setting(user_id, key)           # an error if it cannot be read: it is about to be written again
        # The model endpoint and environment: checked in full before anything in this request is stored, and put in
        # force last, so that a request with an invalid part leaves it exactly as it was.
        endpoint = self.endpoint.check(patch["endpoint"]) if patch.get("endpoint") is not None else None
        if patch.get(REQUIRED) is not None:
            self.keys.check_required(patch[REQUIRED])
        if patch.get(WATCH) is not None:
            self.watch.check(patch[WATCH])
        if isinstance(patch.get("egress"), dict):       # the sandbox network policy; validated before anything is stored
            self.sandboxes.egress.apply(patch["egress"])
        if isinstance(patch.get("sandbox"), dict) and "basic" in patch["sandbox"]:
            self.sandboxes.turn_basic(patch["sandbox"]["basic"])
        if isinstance(patch.get("profile"), dict):
            profile = {**self.store.profile(user_id), **{k: v for k, v in patch["profile"].items() if k in ("verbosity", "tone", "instructions")}}
            if profile["verbosity"] not in VERBOSITY:
                raise ValueError(f"verbosity must be one of {list(VERBOSITY)}")
            before = self.store.profile(user_id)
            self.db.set_user_setting(user_id, "profile", profile)
            changed = {k: v for k, v in profile.items() if before.get(k) != v}
            if changed:
                note = ("Operator update: the user changed their global preferences: " +
                        ", ".join(f"{k} = {v!r}" for k, v in changed.items()) + ". Follow them from now on.")
                for t in self.db.all("SELECT id, lead_agent_id, settings FROM threads WHERE archived=0 AND namespace_id=?", user_id):
                    if "verbosity" in changed:
                        s = json.loads(t["settings"])
                        s["verbosity"] = changed["verbosity"]
                        self.db.update("threads", t["id"], settings=dumps(s))
                    # Only sessions that have already started need telling; new ones read the profile at start.
                    if self.db.val("SELECT COUNT(*) FROM transcript WHERE agent_id=?", t["lead_agent_id"]):
                        self.store.add_system_note(t["lead_agent_id"], note)
        if isinstance(patch.get("defaults"), dict):
            defaults = self.store.defaults(user_id)
            for key in ("lead_model", "crew_model"):
                if patch["defaults"].get(key):
                    model_id = models.resolve(patch["defaults"][key])
                    if not model_id:
                        raise ValueError(f"unknown model '{patch['defaults'][key]}'")
                    defaults[key] = model_id
            for key in ("lead_effort", "crew_effort"):
                if patch["defaults"].get(key):
                    if patch["defaults"][key] not in models.EFFORTS:
                        raise ValueError(f"effort must be one of {models.EFFORTS}")
                    defaults[key] = patch["defaults"][key]
            if isinstance(patch["defaults"].get("role_models"), dict):
                role_models = {}
                for role, name in patch["defaults"]["role_models"].items():
                    if not name:
                        continue
                    model_id = models.resolve(name)
                    if not model_id:
                        raise ValueError(f"unknown model '{name}' for role {role}")
                    role_models[role] = model_id
                defaults["role_models"] = role_models
            self.db.set_user_setting(user_id, "defaults", defaults)
        if isinstance(patch.get("limits"), dict):
            limits = self.store.limits(user_id)
            bounds = {"max_concurrent_agents": (1, 200), "max_agents_per_mission": (1, 200),
                      "max_concurrent_missions": (1, 50), "max_agents_per_user": (0, 200), "max_review_rounds": (1, 10),
                      "question_reminder_minutes": (0, 43_200),
                      # long sessions (compaction.py): the top is what a window of a million has room for
                      "compact_at_tokens": (100_000, 900_000), "keep_recent_tokens": (5_000, 200_000), "compactions_before_handover": (0, 50), "rest_compact_at_tokens": (0, 900_000),
                      # lineage: prompt size at which an agent hands over (0 = never of old age), lessons kept per
                      # bucket of the estate, and whether settled agents are asked for a legacy (0 | 1)
                      "lifespan_tokens": (0, 2_000_000), "estate_size": (3, 40), "legacy_reflection": (0, 1),
                      # 1 = a crew mission's report is checked by an independent inspector before delivery (0 | 1)
                      "acceptance": (0, 1), "max_inspections": (1, 10), "question_defaults": (0, 1),
                      "max_apps_per_namespace": (0, 1000), "max_apps_per_user": (0, 1000), "max_apps": (0, 10_000), "max_apps_running": (0, 10_000), "app_memory_mb": (64, 65_536), "app_disk_mb": (50, 1_048_576), "app_idle_minutes": (0, 43_200),
                      "workspace_history_mb": (0, 1_048_576)}
            for key, (lo, hi) in bounds.items():
                if patch["limits"].get(key) is not None:
                    limits[key] = max(lo, min(int(patch["limits"][key]), hi))
            for key in ("mission_budget_usd", "long_mission_budget_usd", "goal_budget_usd", "daily_budget_usd", "daily_budget_per_user_usd"):      # dollars at list prices; 0 = no ceiling
                if patch["limits"].get(key) is not None:
                    limits[key] = round(max(0.0, min(float(patch["limits"][key]), 100_000.0)), 2)
            self.db.set_user_setting(user_id, "limits", {k: v for k, v in limits.items() if k not in SHARED_LIMITS})
            if any(patch["limits"].get(k) is not None for k in SHARED_LIMITS):
                self.db.set_setting("limits", {k: limits[k] for k in SHARED_LIMITS})
                self.hosting.poke()
        if endpoint is not None and self.endpoint.commit(endpoint):
            self.engine.retry()        # the next model call uses it; agents stopped on an error get another go
        if patch.get(REQUIRED) is not None:     # last: a request that is refused must not have turned it on
            self.keys.require(patch[REQUIRED])
        if patch.get(WATCH) is not None:
            self.watch.change(patch[WATCH], user_id)
        self.events.emit("settings.changed", {}, to=EVERYONE if self.shared_part(patch) else user_id)
        self.engine.poke()

    def reload_endpoint(self) -> None:
        """Read Claude Code's settings file again (the user asked). What changed in it takes effect at once."""
        if self.endpoint.reload():
            self.engine.retry()
        self.events.emit("settings.changed", {}, to=EVERYONE)
        self.engine.poke()

    # ------------------------------------------------------------------ people
    def people(self) -> list[dict]:
        """Everybody who has signed in, for administrators: who they are and what they use, never what they work on."""
        counts = {r["owner"]: r["n"] for r in self.db.all("SELECT t.owner_id AS owner, COUNT(*) AS n FROM agents a JOIN threads t ON t.id=a.thread_id "
                                                          "WHERE a.status='running' GROUP BY t.owner_id")}
        return [{**u, "email_verified": bool(u["email_verified"]), "running_agents": counts.get(u["id"], 0), "spent_today_usd": self.store.spent_today(u["id"]),
                 **self.care.people.about(u["id"])}
                for u in self.db.all("SELECT id, name, email, email_verified, role, status, created_at, last_seen_at FROM users WHERE (id != ? OR status='active') "
                                     # an account that was let go of is only the name on what they did
                                     "AND (data_destroyed_at IS NULL OR subject IS NOT NULL) ORDER BY status, name COLLATE NOCASE", LOCAL)]

    def set_user_status(self, user_id: str, status: str, by: str | None = None) -> bool:
        """A disabled user is out at once: no session, no live page, and their agents stop at the next safe point. False if somebody
        was to be enabled whose private data is destroyed already: they get a new account when they next sign in."""
        if status not in ("active", "disabled"):
            raise ValueError("status must be 'active' or 'disabled'")
        if not self.db.val("SELECT 1 FROM users WHERE id=? AND id != ?", user_id, LOCAL):
            raise NotFound(f"user {user_id} not found")
        with self.db.tx():
            if status == "active" and not self.care.people.enabled(user_id, by):
                return False
            self.db.update("users", user_id, status=status)
            if status == "disabled":
                self.db.run("DELETE FROM sessions WHERE user_id=?", user_id)
                self.care.people.disabled(user_id, by)
        if status == "disabled":
            self.namespaces.keep_managed(user_id)
            self.events.cut(user_id)
            self.provider.forget(user_id)
            for a in self.db.all("SELECT a.id FROM agents a JOIN threads t ON t.id=a.thread_id WHERE t.owner_id=? AND a.status='running'", user_id):
                self.engine.interrupt(a["id"])
        self.engine.poke()
        return True

    async def stop_sandboxes_of(self, user_id: str) -> None:
        """What is running in them would go on, for hours if it is a background job. They start again when next used."""
        for r in self.db.all("SELECT s.id FROM sandboxes s JOIN threads t ON t.id=s.thread_id WHERE t.owner_id=? AND s.status='running'", user_id):
            try:
                await self.sandboxes.stop(r["id"])
            except Exception:
                self.log.exception("could not stop sandbox %s", r["id"])

    # ------------------------------------------------------------------ deletion
    def leaves_out(self, records: list[tuple[str, str]]) -> bool:
        """Whether the engine passes over one of these (table, id), because its namespace rests (sealing.py). For records that
        the caller was let through to; with none given, what was asked for is something new."""
        return self.db.seal is not None and (not records or any(self.db.val(f"SELECT 1 FROM {t} WHERE id=?", i) is None for t, i in records))

    async def delete_thread(self, thread_id: str) -> None:
        # From the tables themselves: a thread that cannot be read can still be deleted, which may be what cures its namespace.
        namespace = self.db.val("SELECT namespace_id FROM main.threads WHERE id=?", thread_id)
        if not self.db.val("SELECT 1 FROM main.threads WHERE id=?", thread_id):
            raise NotFound(f"thread {thread_id} not found")
        if self.db.seal and self.db.seal.wake(namespace):
            self.db.shadow()
        agent_ids = [a["id"] for a in self.db.all("SELECT id FROM main.agents WHERE thread_id=?", thread_id)]
        await self.engine.end_turns(agent_ids)
        await self.sandboxes.destroy_thread(thread_id)
        for tell in (self.orch._goals_of_deleted, self.orch._requests_of_deleted):
            try:
                tell(thread_id)
            except (CryptoError, NotFound) as e:
                self.log.error("deleting %s, whoever waited for it could not be told: %s", thread_id, e)
        if self.db.seal:                 # first, and while the key database is away not at all: cut off after this, the next start deletes the rest
            self.db.seal.forget_thread(namespace, thread_id)
        with self.db.tx():
            drop_thread(self.db.conn, thread_id)
            self.db.forget()
        self.history.forget(agent_ids)
        self.provider.forget_sessions(agent_ids)
        if self.db.seal:                 # at once: whatever is still said about it belongs to nobody, and is under no key of its own
            self.db.seal._namespaces.pop(thread_id, None)
            self.db.run("DELETE FROM events WHERE thread_id=?", thread_id)
        await asyncio.to_thread(shutil.rmtree, self.cfg.threads_dir / thread_id, True)
        self.events.emit("thread.deleted", {"thread_id": thread_id}, to=namespace)
