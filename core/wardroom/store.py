"""Domain layer over the database: every mutation goes through here so it is persisted AND announced."""
from __future__ import annotations

import json
import logging
from typing import Any

from . import feed, models, prompts
from .crypto import CryptoError, KMSUnavailable
from .db import LOCAL, SHARED_LIMITS, DB, Conflict, NotFound, dumps, new_id, now, today  # noqa: F401  (NotFound and Conflict are re-exported)
from .events import Events
from .memory import MemoryMixin

DEFAULT_PROFILE = {"verbosity": "normal", "tone": "", "instructions": ""}
DEFAULT_DEFAULTS = {"lead_model": models.DEFAULT_MODEL, "lead_effort": "medium",
                    "crew_model": models.DEFAULT_MODEL, "crew_effort": "high", "role_models": {}}
# Spending ceilings are in US dollars estimated at list prices; 0 switches a ceiling off. They are meant for real work
# with a crew for days, and to stop what has run away, not to keep an ordinary piece of work small. They are the user's
# control: agents are told about them but have no tool that raises them.
DEFAULT_LIMITS = {"max_concurrent_agents": 12, "max_agents_per_mission": 24, "max_concurrent_missions": 4,
                  "max_review_rounds": 3, "mission_budget_usd": 250.0, "daily_budget_usd": 1000.0,
                  # minutes after which the lead reminds the user, once, of a question they have not answered; 0 = never
                  "question_reminder_minutes": 0,
                  # Long sessions (compaction.py): the size at which an agent's earlier history is summarised, how much of
                  # the latest is kept word for word, and after how many summaries it hands its seat to an heir (0 = never)
                  "compact_at_tokens": 900_000, "keep_recent_tokens": 40_000, "compactions_before_handover": 3,
                  # and the size from which that is done early for an agent at rest, before the prompt cache runs out (0 = never)
                  "rest_compact_at_tokens": 400_000,
                  # Lineage (lineage.py). lifespan_tokens: a prompt size at which an agent is asked to hand over whatever
                  # it was summarised (0 = none). estate_size: active lessons kept per bucket.
                  # legacy_reflection: 1 = an agent whose work has settled is asked once what to pass on; 0 = never.
                  "lifespan_tokens": 0, "estate_size": 12, "legacy_reflection": 1,
                  # 1 = a crew mission's report is checked by an independent inspector before it is delivered
                  # (acceptance.py); 0 = it is delivered as soon as the director hands it in.
                  "acceptance": 1,
                  # how many independent checks one report may get; and whether a question's stated default is applied
                  # when the user has not answered by the time it names
                  "max_inspections": 2, "question_defaults": 1,
                  # the budget of a mission commissioned as long; 0 = the same as any other
                  "long_mission_budget_usd": 1500.0,
                  # what all the missions of one goal may cost together
                  "goal_budget_usd": 2500.0,
                  # Fair use on an install that several people share: how many agents one user may have running at a
                  # time, and what one user's agents may cost in a day. Set for everyone alike; 0 = no such limit.
                  "max_agents_per_user": 0, "daily_budget_per_user_usd": 0.0,
                  # Hosted apps where people sign in: how many a namespace may have, and one user's threads may make in all of
                  # them, and there may be on this machine, and be running at a time (0 = no limit); what each may use; and after how long without a visitor it stops (0 = never)
                  "max_apps_per_namespace": 20, "max_apps_per_user": 10, "max_apps": 200, "max_apps_running": 40, "app_memory_mb": 512, "app_disk_mb": 2048, "app_idle_minutes": 240,
                  # how much of the disk the history of one thread's workspace may take (workspaces.py); 0 = no limit
                  "workspace_history_mb": 5120}

FAIR_SHARE = {"max_agents_per_user": 6, "daily_budget_per_user_usd": 500.0}        # the two above, where people sign in
AWAY_DAYS = 30
OLD_LIFESPAN = 120_000         # the default until sessions were summarised at a size the user sets

TERMINAL_TASK = ("done", "failed", "cancelled")
# `disputed`: the review rounds ran out with reviewers still objecting. The author's part is over, but the task is not
# done: nothing that depends on it starts until the director accepts it, reopens it, replaces it or cancels it.
SETTLED_FOR_AUTHOR = (*TERMINAL_TASK, "disputed")
OPEN_MISSION = ("queued", "running")
ZERO_USAGE = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0}


_unreadable: set[str] = set()      # rows already warned about, so that a bad row is reported once, not on every read


def data_object(raw: Any, what: str) -> dict:
    """A row's `data` column as it is read for display: the task and mission objects of the API and of the event
    stream. Only this code writes these columns, so this is defensive: a value that is not valid JSON, or is JSON
    but not an object, reads as an empty object, with one warning per row, so that one corrupt row cannot take a
    whole listing down with it. Nothing that goes on to WRITE the column reads it this way: there the error must
    surface, or the bad value would be silently replaced."""
    try:
        value = json.loads(raw or "{}")
    except (ValueError, TypeError):
        value = None
    if isinstance(value, dict):
        return value
    if what not in _unreadable:
        _unreadable.add(what)
        logging.getLogger("wardroom").warning("%s holds data that is not a JSON object; reading it as empty", what)
    return {}


PASSING = {"activity", "last_active_at"}           # of an agent: what it is doing at the moment


# Every line of the list of threads, for one reader. `threads` is what they may see (viewer.py), and what is counted in `main` belongs to such
# a thread: the rule for those tables is that of their thread, and need not be gone through again for every message. What has a text or a name in
# it is read through the reader's own views.
THREAD_LINES = """
SELECT t.*, u.name AS owner_name,
  NOT EXISTS (SELECT 1 FROM members m JOIN users o ON o.id=m.user_id AND o.status='active' WHERE m.namespace_id=t.namespace_id AND m.user_id=t.owner_id) AS owner_left,
  (SELECT COUNT(*) FROM main.agents a WHERE a.thread_id=t.id AND a.status IN ('running','queued')) AS active_agents,
  (SELECT COUNT(*) FROM main.missions i WHERE i.thread_id=t.id AND i.status IN ('queued','running')) AS open_missions,
  (SELECT COUNT(*) FROM main.messages q WHERE q.thread_id=t.id AND q.role='agent' AND q.question_status='open') AS open_questions,
  (SELECT COUNT(*) FROM main.messages n WHERE n.thread_id=t.id AND n.role='agent' AND n.seq > COALESCE((SELECT r.seq FROM thread_reads r WHERE r.user_id=?1 AND r.thread_id=t.id), 0)) AS unread,
  l.role AS last_role, l.content AS last_content, l.created_at AS last_at
FROM threads t LEFT JOIN users u ON u.id=t.owner_id
LEFT JOIN messages l ON l.id=(SELECT x.id FROM main.messages x WHERE x.thread_id=t.id AND x.role != 'notice' ORDER BY x.seq DESC LIMIT 1)
WHERE t.archived=?2 ORDER BY t.updated_at DESC"""


class Store(MemoryMixin):
    def __init__(self, db: DB, events: Events):
        self.db = db
        self.events = events
        self.log = logging.getLogger("wardroom")
        self._owners: dict[str, str] = {}          # thread -> owner
        self._namespaces: dict[str, str] = {}
        self.shared = False                        # an install with sign-in (shared.py)
        self.reader: str | None = None             # whose `unread` a thread is shown with; the engine reads for nobody in particular

    # ------------------------------------------------------------------ settings, which are each user's own
    def owner_of(self, thread_id: str) -> str | None:
        """Whose limits and default models a thread's agents work with, and whose spending they add to."""
        owner = self._owners.get(thread_id) if self.events else None         # a view (viewer.py) is not told of a new owner
        if owner is None:
            owner = self.db.val("SELECT owner_id FROM threads WHERE id=?", thread_id)
            if owner:
                self._owners[thread_id] = owner
        return owner

    def set_owner(self, thread_id: str, user_id: str) -> None:
        self._owners.pop(thread_id, None)
        self.db.update("threads", thread_id, owner_id=user_id)

    def ownerless(self, thread_id: str) -> bool:
        """The owner has left the namespace the thread is in, or may no longer sign in."""
        return not self.db.val("SELECT 1 FROM threads t JOIN members m ON m.namespace_id=t.namespace_id AND m.user_id=t.owner_id "
                               "JOIN users u ON u.id=t.owner_id AND u.status='active' WHERE t.id=?", thread_id)

    def owner_away(self, thread_id: str) -> bool:
        """The owner has not been here for so long that work and spending should not go on unattended."""
        return self.shared and bool(self.db.val("SELECT 1 FROM threads t JOIN users u ON u.id=t.owner_id WHERE t.id=? AND u.last_seen_at < ?",
                                                thread_id, now(-AWAY_DAYS * 86_400)))

    def namespace_of(self, thread_id: str) -> str | None:
        """Where a thread's memory and lessons are kept, and whose agents its agents can reach (namespaces.py)."""
        found = self._namespaces.get(thread_id)
        if found is None:
            found = self.db.val("SELECT namespace_id FROM threads WHERE id=?", thread_id)
            if found:
                self._namespaces[thread_id] = found
        return found

    def is_shared(self, thread_id: str) -> bool:
        """Nobody's own profile goes into a shared thread, so a namespace that is not known to be private counts as shared."""
        return self.db.val("SELECT kind FROM namespaces WHERE id=?", self.namespace_of(thread_id)) != "private"

    def add_user(self, user_id: str, name: str, role: str = "member", email: str | None = None) -> None:
        with self.db.tx():
            self.db.insert("users", {"id": user_id, "name": name, "role": role, "email": email, "created_at": now()})
            self.db.private_namespace(user_id)

    def user_name(self, user_id: str | None) -> str:
        return (self.db.val("SELECT name FROM users WHERE id=?", user_id) if user_id else None) or "somebody who has left"

    def identity(self, user_id: str) -> dict:
        return self.db.one("SELECT name, email FROM users WHERE id=?", user_id) or {}

    def directory(self) -> list[dict]:
        return self.db.all("SELECT id, name, email FROM users WHERE status='active' ORDER BY name COLLATE NOCASE LIMIT 5000")

    def several_users(self) -> bool:
        return self.shared or self.db.val("SELECT COUNT(*) FROM users WHERE status='active'") > 1

    def _own(self, user_id: str | None, key: str) -> dict:
        """The engine is given the defaults for somebody whose settings cannot be read: their agents rest (`owner_rests`), and
        its rounds must not stop there. People get the error, and so does whoever is about to change them."""
        try:
            return self.db.get_user_setting(user_id, key, {})
        except CryptoError:
            if self.events is not None and user_id in self.db.seal.broken.get("namespace", ()):
                return {}
            raise

    def owner_rests(self, thread_id: str) -> bool:
        return self.db.seal is not None and self.owner_of(thread_id) in self.db.seal.broken.get("namespace", ())

    def profile(self, user_id: str | None) -> dict:
        return {**DEFAULT_PROFILE, **self._own(user_id, "profile")}

    def defaults(self, user_id: str | None) -> dict:
        return {**DEFAULT_DEFAULTS, **self._own(user_id, "defaults")}

    def shared_limits(self) -> dict:
        """The limits that hold for the whole install."""
        saved = self.db.get_setting("limits", {})
        standard = {**DEFAULT_LIMITS, **(FAIR_SHARE if self.shared else {})}
        return {k: saved.get(k, standard[k]) for k in SHARED_LIMITS}

    def limits(self, user_id: str | None) -> dict:
        own = self._own(user_id, "limits")
        if "compact_at_tokens" not in own and own.get("lifespan_tokens") == OLD_LIFESPAN:
            own = {k: v for k, v in own.items() if k != "lifespan_tokens"}       # not their choice: saving any limit stored them all
        elif "compact_at_tokens" not in own and own.get("lifespan_tokens") == 0:
            own = {**own, "compactions_before_handover": 0}                      # that was their choice: never to hand over by itself
        return {**DEFAULT_LIMITS, **own, **self.shared_limits()}

    def daily_cap(self, user_id: str | None) -> tuple[float, bool]:
        """What this user's agents may cost today (0 = no limit), and whether that is the install's rule for everyone
        rather than the user's own choice. The lower of the two holds."""
        limits = self.limits(user_id)
        own, shared = float(limits["daily_budget_usd"] or 0), float(limits["daily_budget_per_user_usd"] or 0)
        return (shared, True) if shared and (not own or shared < own) else (own, False)

    def spent_today(self, user_id: str | None) -> float:
        return round(self.db.val("SELECT SUM(cost_usd) FROM usage_daily WHERE user_id=? AND day=?", user_id, today()) or 0, 4)

    def model_for_role(self, role: str, user_id: str | None) -> tuple[str, str]:
        d = self.defaults(user_id)
        if role == "lead":
            return d["lead_model"], d["lead_effort"]
        return d["role_models"].get(role) or d["crew_model"], d["crew_effort"]

    # ------------------------------------------------------------------ threads
    def thread_row(self, thread_id: str) -> dict:
        row = self.db.one("SELECT * FROM threads WHERE id=?", thread_id)
        if not row:
            raise NotFound(f"thread {thread_id} not found")
        return row

    def thread_lines(self, archived: bool = False) -> list[dict]:
        """The list of threads as its reader sees it, the latest first: `thread_obj` of each, asked for all at once. Eight questions for each
        thread held everybody else up for a tenth of a second at a few hundred threads (docs/SCALE.md)."""
        try:
            rows = self.db.all(THREAD_LINES, self.reader, int(archived))
        except KMSUnavailable:
            raise
        except CryptoError:                 # one of them is damaged: which, only asking for each can tell
            return [self.thread_line(r["id"]) for r in self.db.all("SELECT id FROM threads WHERE archived=? ORDER BY updated_at DESC", int(archived))]
        return [self._thread(r, r, {"role": r["last_role"], "content": r["last_content"], "created_at": r["last_at"]} if r["last_role"] else None) for r in rows]

    def thread_line(self, thread_id: str) -> dict:
        """`thread_obj` for the list of threads, which one that is damaged must not take from everybody."""
        try:
            return self.thread_obj(thread_id)
        except KMSUnavailable:
            raise
        except CryptoError:
            row = self.db.one("SELECT id, namespace_id, owner_id, created_at, updated_at, archived, lead_agent_id FROM threads WHERE id=?", thread_id) or {}
            return {**row, **self._unread(thread_id), "owner": {"id": row["owner_id"], "name": self.user_name(row["owner_id"]), "left": self.ownerless(thread_id)}, "archived": bool(row["archived"]),
                    "title": "This thread cannot be read", "unreadable": True, "settings": {}, "state": "idle", "open_missions": 0, "active_agents": 0, "open_questions": 0,
                    "last_message": None}

    def thread_obj(self, row: dict | str) -> dict:
        if isinstance(row, str):
            row = self.thread_row(row)
        tid = row["id"]
        active = self.db.val("SELECT COUNT(*) FROM agents WHERE thread_id=? AND status IN ('running','queued')", tid)
        open_missions = self.db.val("SELECT COUNT(*) FROM missions WHERE thread_id=? AND status IN ('queued','running')", tid)
        last = self.db.one("SELECT role, content, created_at FROM messages WHERE thread_id=? AND role != 'notice' "
                           "ORDER BY seq DESC LIMIT 1", tid)
        return self._thread(row, {
            "owner_name": self.db.val("SELECT name FROM users WHERE id=?", row["owner_id"]), "owner_left": self.ownerless(tid), "active_agents": active,
            "open_missions": open_missions, "open_questions": len(self.open_questions(tid)), **self._unread(tid)}, last)

    @staticmethod
    def _thread(row: dict, about: dict, last: dict | None) -> dict:
        """`about`: what is counted for it; `unread` only where there is a reader."""
        active, open_missions = about["active_agents"], about["open_missions"]
        return {
            "id": row["id"], "namespace_id": row["namespace_id"],
            "owner": {"id": row["owner_id"], "name": about["owner_name"], "left": bool(about["owner_left"])},
            "title": row["title"], "created_at": row["created_at"], "updated_at": row["updated_at"],
            "archived": bool(row["archived"]), "lead_agent_id": row["lead_agent_id"],
            "settings": json.loads(row["settings"]),
            "state": "working" if active else ("waiting" if open_missions else "idle"),
            **({"unread": about["unread"]} if "unread" in about else {}), "open_missions": open_missions, "active_agents": active,
            "open_questions": about["open_questions"],      # questions from the lead that the user has not answered
            "last_message": {"role": last["role"], "preview": " ".join(last["content"].split())[:160],
                             "created_at": last["created_at"]} if last else None,
        }

    def _unread(self, thread_id: str) -> dict:
        return {"unread": self.unread_of(self.reader, thread_id)} if self.reader else {}

    def unread_of(self, user_id: str, thread_id: str) -> int:
        """How many of the lead's messages came since this person last had the thread open."""
        return self.db.val("SELECT COUNT(*) FROM messages WHERE thread_id=?1 AND role='agent' AND seq > "
                           "COALESCE((SELECT seq FROM thread_reads WHERE user_id=?2 AND thread_id=?1), 0)", thread_id, user_id)

    def mark_read(self, thread_id: str, user_id: str) -> None:
        """This person has seen what is there now. Only their own pages are told: whether somebody has read a thread is their own business."""
        if self.unread_of(user_id, thread_id):
            self.db.run("INSERT INTO thread_reads (user_id, thread_id, seq) SELECT ?, id, msg_seq FROM main.threads WHERE id=? "
                        "ON CONFLICT(user_id, thread_id) DO UPDATE SET seq=excluded.seq", user_id, thread_id)
            self.events.emit("thread.read", {"thread_id": thread_id}, thread_id, to=user_id)

    def touch_thread(self, thread_id: str, emit: bool = True, **fields: Any) -> None:
        self.db.update("threads", thread_id, **fields)
        if emit:
            self.events.emit("thread.updated", {"thread": self.thread_obj(thread_id)}, thread_id)

    def create_thread(self, title: str | None = None, owner_id: str = LOCAL, namespace_id: str | None = None) -> dict:
        tid = new_id("th")
        d, p = self.defaults(owner_id), self.profile(owner_id)
        ts = now()
        settings = {"model": d["lead_model"], "effort": d["lead_effort"], "verbosity": p["verbosity"],
                    "tone": "", "instructions": ""}
        with self.db.tx():
            self.db.insert("threads", {"id": tid, "owner_id": owner_id, "namespace_id": namespace_id or owner_id, "title": (title or "New thread").strip()[:200], "created_at": ts,
                                       "updated_at": ts, "settings": dumps(settings)})
            lead = self.create_agent(tid, "lead", model=settings["model"], effort=settings["effort"], emit=False)
            self.db.update("threads", tid, lead_agent_id=lead["id"])
        thread = self.thread_obj(tid)
        self.events.emit("thread.created", {"thread": thread}, tid)
        self.events.emit("agent.created", {"agent": self.agent_obj(lead["id"])}, tid, lead["id"])
        return thread

    # ------------------------------------------------------------------ conversation
    @staticmethod
    def message_obj(row: dict) -> dict:
        return {"id": row["id"], "thread_id": row["thread_id"], "seq": row["seq"], "role": row["role"],
                "agent_id": row["agent_id"], "content": row["content"], "created_at": row["created_at"],
                "meta": json.loads(row["meta"])}

    def add_message(self, thread_id: str, role: str, content: str, agent_id: str | None = None,
                    meta: dict | None = None) -> dict:
        with self.db.tx():
            seq = self.db.val("UPDATE threads SET msg_seq = msg_seq + 1, updated_at=? WHERE id=? RETURNING msg_seq", now(), thread_id)
            if seq is None:
                raise NotFound(f"thread {thread_id} not found")
            row = {"id": new_id("msg"), "thread_id": thread_id, "seq": seq, "role": role, "agent_id": agent_id,
                   "content": content, "meta": dumps(meta or {}), "created_at": now()}
            self.db.insert("messages", row)
        msg = self.message_obj(row)
        self.events.emit("message.created", {"message": msg}, thread_id, agent_id)
        self.events.emit("thread.updated", {"thread": self.thread_obj(thread_id)}, thread_id)
        return msg

    def message_row(self, message_id: str) -> dict:
        row = self.db.one("SELECT * FROM messages WHERE id=?", message_id)
        if not row:
            raise NotFound(f"message {message_id} not found")
        return row

    def set_message_meta(self, message_id: str, meta: dict) -> dict:
        self.db.update("messages", message_id, meta=dumps(meta))
        msg = self.message_obj(self.message_row(message_id))
        self.events.emit("message.updated", {"message": msg}, msg["thread_id"], msg["agent_id"])
        self.events.emit("thread.updated", {"thread": self.thread_obj(msg["thread_id"])}, msg["thread_id"])
        return msg

    def open_questions(self, thread_id: str | None = None) -> list[dict]:
        """Questions the lead has put to the user (ask_user) that are still unanswered, oldest first. A question is
        an agent message whose meta is {kind: question, status: open | answered, options, mission_ids, answer}."""
        sql = "SELECT * FROM messages WHERE role='agent' AND question_status='open'"
        rows = self.db.all(sql + " AND thread_id=? ORDER BY seq", thread_id) if thread_id else self.db.all(sql + " ORDER BY created_at")
        return [self.message_obj(r) for r in rows]

    # ------------------------------------------------------------------ agents
    def agent_row(self, agent_id: str) -> dict:
        row = self.db.agent(agent_id)
        if not row:
            raise NotFound(f"agent {agent_id} not found")
        return row

    def agent_obj(self, row: dict | str) -> dict:
        if isinstance(row, str):
            row = self.agent_row(row)
        pending = self.db.val("SELECT COUNT(*) FROM inbox WHERE agent_id=? AND delivered_at IS NULL", row["id"])
        return self._agent(row, pending, self.limits(self.owner_of(row["thread_id"])))

    def agent_objs(self, rows: list[dict]) -> list[dict]:
        """`agent_obj` of each, with what they have in common asked for once: hundreds are at work at a time (docs/SCALE.md)."""
        pending = {r["agent_id"]: r["n"] for r in self.db.all("SELECT agent_id, COUNT(*) AS n FROM inbox WHERE delivered_at IS NULL GROUP BY agent_id")}
        owners = {t: self.owner_of(t) for t in {r["thread_id"] for r in rows}}
        limits = {o: self.limits(o) for o in set(owners.values())}
        return [self._agent(r, pending.get(r["id"], 0), limits[owners[r["thread_id"]]]) for r in rows]

    def _agent(self, row: dict, pending: int, limits: dict) -> dict:
        state = json.loads(row.get("state") or "{}")
        tokens = self.age_tokens(row["id"], state)
        lifespan = int(limits.get("lifespan_tokens") or 0)
        return {
            "id": row["id"], "thread_id": row["thread_id"], "mission_id": row["mission_id"], "task_id": row["task_id"],
            "role": row["role"], "name": row["name"], "model": row["model"], "effort": row["effort"],
            "status": row["status"], "activity": row["activity"], "pending_inbox": pending, "turns": row["turns"],
            "created_at": row["created_at"], "last_active_at": row["last_active_at"],
            "usage": {**ZERO_USAGE, **json.loads(row["usage"])}, "error": row["error"],
            # lineage: who it descends from, who took its seat over, and how far through its life it is
            "parent_id": row.get("parent_id"), "heir_id": row.get("heir_id"), "generation": row.get("generation") or 1,
            "retired_at": row.get("retired_at"), "elder": bool(state.get("elder")),
            "age": {"tokens": tokens, "lifespan": lifespan,
                    "pct": round(100 * tokens / lifespan, 1) if lifespan else 0.0},
            # how large its session may get before the earlier part is summarised, and how often it has been
            "session": {"tokens": tokens, "compact_at": models.room(row["model"], int(limits["compact_at_tokens"])),
                        "compactions": int(state.get("compactions") or 0), "handover_after": int(limits["compactions_before_handover"])},
        }

    def age_tokens(self, agent_id: str, state: dict | None = None) -> int:
        """An agent's age: the prompt size of its most recent model request (uncached input + cache read + cache
        write). That is how much it carries into every further call."""
        known = (self.agent_state(agent_id) if state is None else state).get("prompt")
        if known is not None:
            return known
        row = self.db.one("SELECT input_tokens, cache_read_tokens, cache_write_tokens FROM usage_log WHERE agent_id=? "
                          "ORDER BY id DESC LIMIT 1", agent_id)
        return sum(row[k] or 0 for k in row) if row else 0

    def find_parent(self, thread_id: str, role: str) -> dict | None:
        """The agent a newborn of this role descends from: the most recently created agent of the same role that
        has left a bequest, in the same thread if there is one, else in any thread of the same namespace."""
        return self.db.one("SELECT a.id, a.generation FROM agents a JOIN threads t ON t.id = a.thread_id "
                           "WHERE a.role=? AND a.bequeathed_at IS NOT NULL AND t.namespace_id=? "
                           "ORDER BY (a.thread_id = ?) DESC, a.created_at DESC, a.rowid DESC LIMIT 1", role, self.namespace_of(thread_id), thread_id)

    def create_agent(self, thread_id: str, role: str, mission_id: str | None = None, task_id: str | None = None,
                     model: str | None = None, effort: str | None = None, emit: bool = True,
                     parent_id: str | None = None, name: str | None = None) -> dict:
        """`parent_id` and `name` are given only for an heir taking over a seat (succession); otherwise the parent is
        found among the role's earlier agents and the name comes from the thread's per-role counter."""
        default_model, default_effort = self.model_for_role(role, self.owner_of(thread_id))
        with self.db.tx():
            if name is None:
                seqs = json.loads(self.db.val("SELECT agent_seq FROM threads WHERE id=?", thread_id) or "{}")
                n = seqs.get(role, 0) + 1
                seqs[role] = n
                self.db.update("threads", thread_id, agent_seq=dumps(seqs))
                label = prompts.role_label(role)
                name = label if (role in ("lead", "director") and n == 1) else f"{label} {n}"
            if parent_id is None:
                parent = self.find_parent(thread_id, role)
            else:
                parent = self.db.one("SELECT id, generation FROM agents WHERE id=?", parent_id)
            ts = now()
            row = {"id": new_id("ag"), "thread_id": thread_id, "mission_id": mission_id, "task_id": task_id,
                   "role": role, "name": name, "model": model or default_model, "effort": effort or default_effort,
                   "created_at": ts, "last_active_at": ts, "parent_id": parent["id"] if parent else parent_id,
                   "generation": (parent["generation"] or 1) + 1 if parent else 1}
            self.db.insert("agents", row)
        if emit:
            self.events.emit("agent.created", {"agent": self.agent_obj(row["id"])}, thread_id, row["id"])
        return self.agent_row(row["id"])

    def set_agent(self, agent_id: str, **fields: Any) -> None:
        row = self.agent_row(agent_id)
        if ("status" in fields or "activity" in fields) and row["status"] == "retired":
            # Retirement is final: whatever the caller thinks happened to this agent, it stays retired and inactive.
            fields = {k: v for k, v in fields.items() if k not in ("status", "activity")}
        self.db.update("agents", agent_id, **fields)
        # What it is doing at the moment is news and not history: whoever comes back gets it with the next change that is kept.
        self.events.emit("agent.updated", {"agent": self.agent_obj(agent_id)}, row["thread_id"], agent_id, keep=not fields or bool(fields.keys() - PASSING))

    def _release(self, agent_id: str) -> None:
        """An agent that was 'waiting' on work that has now settled goes back to 'idle' (still wakeable)."""
        if (self.db.agent(agent_id) or {}).get("status") == "waiting":
            self.set_agent(agent_id, status="idle", activity="")

    def agent_state(self, agent_id: str) -> dict:
        return json.loads((self.db.agent(agent_id) or {}).get("state") or "{}")

    def patch_agent_state(self, agent_id: str, **changes: Any) -> dict:
        state = self.agent_state(agent_id)
        state.update(changes)
        self.db.update("agents", agent_id, state=dumps(state))
        return state

    def add_system_note(self, agent_id: str, text: str) -> None:
        """Queue an operator instruction; the runtime appends it as a mid-conversation system message at the next wake."""
        state = self.agent_state(agent_id)
        state.setdefault("system_notes", []).append(text)
        self.db.update("agents", agent_id, state=dumps(state))

    # ------------------------------------------------------------------ work queues (inbox)
    def living_heir(self, agent_id: str) -> dict | None:
        """Follow `heir_id` from a retired agent to whoever holds its seat now. None if the chain is broken."""
        seen: set[str] = set()
        row = self.db.one("SELECT * FROM agents WHERE id=?", agent_id)
        while row and row["status"] == "retired":
            seen.add(row["id"])
            if not row["heir_id"] or row["heir_id"] in seen:
                return None
            row = self.db.one("SELECT * FROM agents WHERE id=?", row["heir_id"])
        return row

    def push(self, agent_id: str, kind: str, body: str = "", sender: str = "system", data: dict | None = None,
             delay: float = 0, wake: bool = True) -> None:
        agent = self.agent_row(agent_id)
        if agent["status"] == "retired":
            # A retired agent is never woken. Whatever was meant for it belongs to whoever holds its seat now.
            heir = self.living_heir(agent_id)
            if not heir:
                self.log.warning("dropped a '%s' item for retired agent %s (%s): it has no living heir",
                                 kind, agent_id, agent["name"])
                return
            agent, agent_id = heir, heir["id"]
        ts = now()
        self.db.insert("inbox", {"agent_id": agent_id, "thread_id": agent["thread_id"], "kind": kind, "sender": sender,
                                 "body": body, "data": dumps(data or {}), "wake": 1 if wake else 0,
                                 "created_at": ts, "available_at": now(delay) if delay else ts})
        if wake and not delay and agent["status"] in ("idle", "waiting", "error"):
            self.set_agent(agent_id, status="queued")
        else:
            self.events.emit("agent.updated", {"agent": self.agent_obj(agent_id)}, agent["thread_id"], agent_id)

    def claim_inbox(self, agent_id: str) -> list[dict]:
        ts = now()
        with self.db.tx():
            # An heir reads what it inherited before the items that came with the seat, which are older.
            rows = self.db.all("SELECT * FROM inbox WHERE agent_id=? AND delivered_at IS NULL AND available_at <= ? "
                               "ORDER BY (kind = 'inheritance') DESC, id", agent_id, ts)
            if rows:
                self.db.run(f"UPDATE inbox SET delivered_at=? WHERE id IN ({','.join('?' * len(rows))})",
                            ts, *[r["id"] for r in rows])
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows

    def wakeable_agents(self) -> list[str]:
        return [r["agent_id"] for r in self.db.all(
            "SELECT i.agent_id FROM inbox i JOIN agents a ON a.id = i.agent_id WHERE i.delivered_at IS NULL "
            "AND i.wake=1 AND i.available_at <= ? AND a.status != 'retired' GROUP BY i.agent_id ORDER BY MIN(i.id)", now())]

    # ------------------------------------------------------------------ transcripts
    def append_transcript(self, agent_id: str, role: str, content: Any, meta: dict | None = None) -> dict:
        with self.db.tx():
            seq = (self.db.val("SELECT MAX(seq) FROM transcript WHERE agent_id=?", agent_id) or 0) + 1
            row = {"agent_id": agent_id, "seq": seq, "role": role, "content": dumps(content),
                   "meta": dumps(meta or {}), "created_at": now()}
            self.db.insert("transcript", row)
        item = transcript_item(row)
        thread_id = (self.db.agent(agent_id) or {}).get("thread_id")
        self.events.emit("agent.step", {"agent_id": agent_id, "item": item}, thread_id, agent_id)
        return row

    def last_summary(self, agent_id: str) -> dict | None:
        """The row that stands for an agent's earlier history, if some of it was summarised: {seq, content, through, kept}.
        `through` is the last row it covers. Nothing it covers is deleted (compaction.py)."""
        row = self.db.one("SELECT seq, content, meta FROM transcript WHERE agent_id=? AND role='compaction' ORDER BY seq DESC LIMIT 1", agent_id)
        return {"seq": row["seq"], "content": json.loads(row["content"]), **json.loads(row["meta"])} if row else None

    def transcript_messages(self, agent_id: str, before: int | None = None, kept: list[tuple[int, str, str]] | None = None) -> list[dict]:
        """What the model is sent: the latest summary, if there is one, and every row after what it covers. The same rows give
        the same messages every time, which the prompt cache and the thinking in them depend on. `before`: only rows up to there. `kept`: what this gave for the last call of
        the same turn, which is brought up to date, so that a long history is not decrypted again for every call."""
        had = list(kept or ())
        if kept is not None:
            kept.clear()                        # whatever fails from here on, nothing old is left
        summary = self.last_summary(agent_id)
        if kept is not None and before is None:
            kept += self._go_on(agent_id, summary["through"] if summary else 0, had)
            head = [{"role": "assistant", "content": summary["content"]}] if summary else []
            return head + [{"role": role, "content": json.loads(text)} for _, role, text in kept]
        rows = self.db.all("SELECT role, content FROM transcript WHERE agent_id=? AND seq > ? AND seq < ? AND role != 'compaction' ORDER BY seq",
                           agent_id, summary["through"] if summary else 0, before if before is not None else 1 << 62)
        head = [{"role": "assistant", "content": summary["content"]}] if summary else []
        return head + [{"role": r["role"], "content": json.loads(r["content"])} for r in rows]

    def _go_on(self, agent_id: str, after: int, had: list[tuple[int, str, str]]) -> list[tuple[int, str, str]]:
        """The rows (seq, role, content) after `after`, of which `had` are known. Rows are only ever added while an agent is at work. If that is not all
        that happened, or there is no new row, which would show that its key is still there, all are read again."""
        def read(since: int) -> list[tuple[int, str, str]]:
            return [(r["seq"], r["role"], r["content"]) for r in self.db.all(
                "SELECT seq, role, content FROM transcript WHERE agent_id=? AND seq > ? AND role != 'compaction' ORDER BY seq", agent_id, since)]
        old = [r for r in had if r[0] > after]
        new = read(old[-1][0]) if old else []
        there = self.db.val("SELECT (SELECT COUNT(*) FROM main.transcript WHERE agent_id=?1 AND seq > ?2) "
                            "- (SELECT COUNT(*) FROM main.transcript WHERE agent_id=?1 AND seq > ?2 AND role='compaction')", agent_id, after)
        return old + new if new and len(old) + len(new) == there else read(after)

    # ------------------------------------------------------------------ missions / tasks / bus
    def mission_row(self, mission_id: str) -> dict:
        row = self.db.one("SELECT * FROM missions WHERE id=?", mission_id)
        if not row:
            raise NotFound(f"mission {mission_id} not found")
        return row

    def mission_obj(self, row: dict | str) -> dict:
        if isinstance(row, str):
            row = self.mission_row(row)
        counts = {r["status"]: r["n"] for r in self.db.all(
            "SELECT status, COUNT(*) AS n FROM tasks WHERE mission_id=? GROUP BY status", row["id"])}
        data = data_object(row.get("data"), f"mission {row['id']}")
        # acceptance: null, or where the independent check of the report stands (acceptance.py). A check that was
        # still pending when the mission was cancelled or failed never happened, so it is not reported.
        check = data.get("acceptance") if isinstance(data.get("acceptance"), dict) else None
        if check and check.get("state") == "pending" and row["status"] != "running":
            check = None
        return {
            # hold: null, or {reason: budget | waiting | stalled | error | paused, since, detail} while the mission
            # is open but deliberately not being driven forward.
            "spent_usd": self.mission_spent(row["id"]), "budget_usd": data.get("budget_usd") or 0,
            "hold": data.get("hold") if row["status"] in OPEN_MISSION else None,
            # mode: crew (a director plans and staffs) | solo (one specialist of `role`, no director)
            "mode": data.get("mode") or "crew", "role": data.get("role") or None,
            "done_when": data.get("done_when") or None,
            # the mission this one is a workstream of, if it is one; the commands its result has to pass
            "parent_mission_id": (data.get("parent") or {}).get("mission"), "checks": data.get("checks") or [],
            "profile": data.get("profile") or "standard",
            "acceptance": {"state": check.get("state"), "round": int(check.get("round") or 0),
                           "findings": check.get("findings") or None} if check else None,
            "id": row["id"], "thread_id": row["thread_id"], "title": row["title"], "brief": row["brief"],
            "status": row["status"], "director_agent_id": row["director_agent_id"], "created_at": row["created_at"],
            "started_at": row["started_at"], "finished_at": row["finished_at"], "report": row["report"],
            "counts": {"tasks": sum(counts.values()), "done": counts.get("done", 0),
                       "running": counts.get("running", 0) + counts.get("review", 0),
                       "failed": counts.get("failed", 0)},
        }

    def mission_data(self, mission_id: str) -> dict:
        return json.loads(self.db.val("SELECT data FROM missions WHERE id=?", mission_id) or "{}")

    def patch_mission_data(self, mission_id: str, emit: bool = True, **changes: Any) -> dict:
        data = self.mission_data(mission_id)
        data.update(changes)
        self.db.update("missions", mission_id, data=dumps(data))
        if emit:
            obj = self.mission_obj(mission_id)
            self.events.emit("mission.updated", {"mission": obj}, obj["thread_id"])
        return data

    def mission_spent(self, mission_id: str) -> float:
        """What a mission has cost, with its workstreams."""
        ids = self.mission_family(mission_id)
        rows = self.db.all(f"SELECT usage FROM agents WHERE mission_id IN ({','.join('?' * len(ids))})", *ids)
        return round(sum(json.loads(r["usage"]).get("cost_usd", 0) for r in rows), 4)

    def mission_family(self, mission_id: str) -> list[str]:
        """The mission and every workstream under it."""
        out, i = [mission_id], 0
        while i < len(out):
            out += [r["id"] for r in self.db.all("SELECT id FROM missions WHERE parent_mission_id=?", out[i]) if r["id"] not in out]
            i += 1
        return out

    def set_mission(self, mission_id: str, **fields: Any) -> dict:
        self.db.update("missions", mission_id, **fields)
        obj = self.mission_obj(mission_id)
        if obj["status"] not in OPEN_MISSION:
            for a in self.db.all("SELECT id FROM agents WHERE mission_id=? AND status='waiting'", mission_id):
                self._release(a["id"])
        self.events.emit("mission.updated", {"mission": obj}, obj["thread_id"])
        self.events.emit("thread.updated", {"thread": self.thread_obj(obj["thread_id"])}, obj["thread_id"])
        return obj

    def task_row(self, task_id: str) -> dict:
        row = self.db.one("SELECT * FROM tasks WHERE id=?", task_id)
        if not row:
            raise NotFound(f"task {task_id} not found")
        return row

    def open_task_of(self, agent_id: str, other_than: str | None = None) -> dict | None:
        """The task this agent is working on or has out for review, if any. An agent holds at most one open task at
        a time, and `agents.task_id` names it; with none open, `task_id` names the last one it held."""
        return self.db.one("SELECT * FROM tasks WHERE assignee_agent_id=? AND status IN ('running','review') AND id != ? "
                           "ORDER BY updated_at DESC LIMIT 1", agent_id, other_than or "")

    @staticmethod
    def task_obj(row: dict) -> dict:
        return {
            "id": row["id"], "thread_id": row["thread_id"], "mission_id": row["mission_id"], "key": row["key"],
            "kind": row["kind"], "title": row["title"], "description": row["description"], "role": row["role"],
            "status": row["status"], "assignee_agent_id": row["assignee_agent_id"],
            "depends_on": json.loads(row["depends_on"]), "review_of": row["review_of"],
            "reviewers": json.loads(row["reviewers"]), "attempt": row["attempt"], "result": row["result"],
            "created_by": row["created_by"], "created_at": row["created_at"], "updated_at": row["updated_at"],
            # set while a task is meant for an agent that already exists (follow-up work, a second review round)
            "assign_to": data_object(row.get("data"), f"task {row['id']}").get("assign_to"),
        }

    def create_task(self, thread_id: str, title: str, *, mission_id: str | None = None, kind: str = "work",
                    description: str = "", role: str = "", status: str = "blocked", depends_on: list[str] | None = None,
                    review_of: str | None = None, reviewers: list[str] | None = None, created_by: str = "user",
                    key: str | None = None, data: dict | None = None) -> dict:
        with self.db.tx():
            n = self.db.val("UPDATE threads SET task_seq = task_seq + 1 WHERE id=? RETURNING task_seq", thread_id)
            ts = now()
            row = {"id": new_id("tk"), "thread_id": thread_id, "mission_id": mission_id, "key": key or f"T{n}",
                   "kind": kind, "title": title.strip()[:300], "description": description, "role": role,
                   "status": status, "depends_on": dumps(depends_on or []), "review_of": review_of,
                   "reviewers": dumps(reviewers or []), "created_by": created_by, "created_at": ts, "updated_at": ts,
                   "data": dumps(data or {})}
            self.db.insert("tasks", row)
        full = self.task_row(row["id"])
        self.events.emit("task.created", {"task": self.task_obj(full)}, thread_id)
        return full

    def set_task(self, task_id: str, **fields: Any) -> dict:
        stamp = now()
        fields = feed.note_handoff(self.db, task_id, fields, stamp)       # a result being handed in is recorded for the feed
        self.db.update("tasks", task_id, updated_at=stamp, **fields)
        row = self.task_row(task_id)
        self.events.emit("task.updated", {"task": self.task_obj(row)}, row["thread_id"])
        # An agent may hold several tasks over its life (follow-up work goes to whoever did the original). A change
        # to one that is finished must not release it from another that is still open.
        if row["status"] in SETTLED_FOR_AUTHOR and row["assignee_agent_id"] and not self.open_task_of(row["assignee_agent_id"]):
            self._release(row["assignee_agent_id"])
        if row["mission_id"]:
            self.events.emit("mission.updated", {"mission": self.mission_obj(row["mission_id"])}, row["thread_id"])
        return row

    @staticmethod
    def bus_obj(row: dict) -> dict:
        return {"id": row["id"], "thread_id": row["thread_id"], "mission_id": row["mission_id"],
                "from_agent_id": row["from_agent_id"], "from_name": row["from_name"], "to": row["to_addr"],
                "to_name": row["to_name"], "body": row["body"], "created_at": row["created_at"],
                "reply_to": row.get("reply_to"), "other_thread_id": row.get("other_thread_id")}

    def add_bus(self, thread_id: str, mission_id: str | None, from_agent_id: str | None, from_name: str,
                to_addr: str, to_name: str, body: str, reply_to: str | None = None, other_thread_id: str | None = None) -> dict:
        """`reply_to` is given only for a message the user sent as a reply to a post in the feed. For everything
        else the message this one answers is worked out here, by one rule (feed.reply_target), never by a model."""
        if reply_to is None and other_thread_id:
            reply_to = feed.outside_reply_to(self.db, from_agent_id, to_addr)
        elif reply_to is None:
            reply_to = feed.bus_reply_to(self.db, thread_id, mission_id, from_agent_id, to_addr)
        row = {"id": new_id("bm"), "thread_id": thread_id, "mission_id": mission_id, "from_agent_id": from_agent_id,
               "from_name": from_name, "to_addr": to_addr, "to_name": to_name, "body": body, "created_at": now(),
               "reply_to": reply_to, "other_thread_id": other_thread_id}
        self.db.insert("bus", row)
        obj = self.bus_obj(row)
        for thread in (thread_id, *([other_thread_id] if other_thread_id else [])):
            self.events.emit("bus.message", {"message": obj}, thread, from_agent_id)
        return obj

    # Memory and notes (the four-level hierarchy, lessons and their track records) live in memory.py.

    # ------------------------------------------------------------------ usage
    def add_usage(self, agent_id: str, model: str, usage: dict, paid_by: str = "") -> None:
        agent = self.agent_row(agent_id)
        cost = models.cost_usd(model, usage)
        delta = {"input_tokens": usage.get("input_tokens") or 0, "output_tokens": usage.get("output_tokens") or 0,
                 "cache_read_tokens": usage.get("cache_read_input_tokens") or 0,
                 "cache_write_tokens": usage.get("cache_creation_input_tokens") or 0, "cost_usd": cost}
        for part in models.summary_usage(usage):           # which the API leaves out of its totals
            for key, name in (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens"),
                              ("cache_read_tokens", "cache_read_input_tokens"), ("cache_write_tokens", "cache_creation_input_tokens")):
                delta[key] += part.get(name) or 0
        prompt, context = models.context_tokens(usage)
        if prompt:                                         # not of a request for a summary, which is no turn of the session
            self.patch_agent_state(agent_id, prompt=prompt, context=context)
        total = {**ZERO_USAGE, **json.loads(agent["usage"])}
        for k, v in delta.items():
            total[k] = round(total[k] + v, 6) if k == "cost_usd" else total[k] + v
        self.db.update("agents", agent_id, usage=dumps(total))
        owner = self.owner_of(agent["thread_id"])
        if owner:
            self.db.add_usage(owner, model, delta, paid_by)
        if agent["mission_id"]:            # kept on the goal, so that neither a retry nor a deleted thread gives any of it back
            self.db.run("UPDATE goals SET spent_usd = spent_usd + ? WHERE id=(SELECT goal_id FROM missions WHERE id=?)", cost, agent["mission_id"])
        self.db.insert("usage_log", {"ts": now(), "thread_id": agent["thread_id"], "agent_id": agent_id, "model": model,
                                     "input_tokens": delta["input_tokens"], "output_tokens": delta["output_tokens"],
                                     "cache_read_tokens": delta["cache_read_tokens"],
                                     "cache_write_tokens": delta["cache_write_tokens"], "cost_usd": cost, "paid_by": paid_by})

    def usage_sum(self, thread_id: str | None = None, since: str | None = None) -> dict:
        sql = ("SELECT COALESCE(SUM(input_tokens),0) AS input_tokens, COALESCE(SUM(output_tokens),0) AS output_tokens, "
               "COALESCE(SUM(cache_read_tokens),0) AS cache_read_tokens, COALESCE(SUM(cache_write_tokens),0) AS cache_write_tokens, "
               "COALESCE(SUM(cost_usd),0) AS cost_usd, COUNT(*) AS requests FROM usage_log WHERE 1=1")
        params: list = []
        if thread_id:
            sql += " AND thread_id=?"; params.append(thread_id)
        if since:
            sql += " AND ts >= ?"; params.append(since)
        row = self.db.one(sql, *params) or {}
        row["cost_usd"] = round(row.get("cost_usd") or 0, 4)
        return row

    # ------------------------------------------------------------------ schedules
    @staticmethod
    def schedule_obj(row: dict) -> dict:
        return {"id": row["id"], "thread_id": row["thread_id"], "agent_id": row["agent_id"], "note": row["note"],
                "next_run_at": row["next_run_at"], "every_seconds": row["every_seconds"], "enabled": bool(row["enabled"])}


# ---------------------------------------------------------------------- transcript display normalisation

def _flatten(content: Any, limit: int = 12_000) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                parts.append(b.get("text") or f"[{b.get('type', 'block')}]")
            else:
                parts.append(str(b))
        text = "\n".join(parts)
    else:
        text = "" if content is None else json.dumps(content, ensure_ascii=False)[:limit]
    return text if len(text) <= limit else text[:limit] + f"\n… [{len(text) - limit} more characters]"


def _server_result_summary(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, list):
        titles = [c.get("title") or c.get("url") or "" for c in content if isinstance(c, dict)]
        return f"{len(content)} result(s)" + (": " + "; ".join(t for t in titles[:6] if t) if any(titles) else "")
    if isinstance(content, dict):
        if content.get("error_code"):
            return f"error: {content['error_code']}"
        return str(content.get("url") or content.get("type") or "result")
    return "result"


def _summary_line(meta: dict) -> str:
    size = f" when the session had grown to about {round(meta['tokens'], -3):,} tokens" if meta.get("tokens") else ""
    return f"Earlier work was summarised{size}{', while the agent was at rest' if meta.get('at_rest') else ''}. The full history above is kept."


def transcript_item(row: dict) -> dict:
    content = json.loads(row["content"]) if isinstance(row["content"], str) else row["content"]
    meta = json.loads(row["meta"]) if isinstance(row["meta"], str) else row["meta"]
    blocks: list[dict] = []
    if row["role"] == "compaction":
        blocks.append({"type": "compaction", "text": _summary_line(meta), "summary": _flatten("\n".join(str(b.get("content") or "") for b in content), 60_000)})
    elif row["role"] == "system":
        blocks.append({"type": "system", "text": content if isinstance(content, str) else _flatten(content)})
    elif row["role"] == "user":
        tags = list(meta.get("tags", []))
        for b in content if isinstance(content, list) else [{"type": "text", "text": str(content)}]:
            if b.get("type") == "tool_result":
                blocks.append({"type": "tool_result", "tool_use_id": b.get("tool_use_id"),
                               "is_error": bool(b.get("is_error")), "text": _flatten(b.get("content"))})
            else:
                tag = tags.pop(0) if tags else {}
                blocks.append({"type": "inbox", "kind": tag.get("kind", "note"), "from": tag.get("from", "system"),
                               "text": tag.get("text") or _flatten(b.get("text", ""))})
    else:
        for b in content:
            t = b.get("type")
            if t == "text":
                blocks.append({"type": "text", "text": b.get("text", "")})
            elif t in ("thinking", "redacted_thinking"):
                blocks.append({"type": "thinking", "text": b.get("thinking", "") or ""})
            elif t == "tool_use":
                blocks.append({"type": "tool_use", "id": b.get("id"), "name": b.get("name"), "input": b.get("input", {})})
            elif t == "server_tool_use":
                blocks.append({"type": "server_tool", "name": b.get("name"), "input": b.get("input", {})})
            elif t == "compaction":
                blocks.append({"type": "compaction", "text": _summary_line({}), "summary": _flatten(b.get("content") or "", 60_000)})
            elif t == "fallback":
                blocks.append({"type": "system", "text": "A fallback model continued this turn."})
            elif t and t.endswith("_tool_result"):
                blocks.append({"type": "server_tool_result", "name": t.removesuffix("_tool_result"),
                               "text": _server_result_summary(b)})
    return {"seq": row["seq"], "role": row["role"], "created_at": row["created_at"], "blocks": blocks}
