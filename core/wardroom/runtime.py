"""The always-on agent runtime.

Every agent (thread lead, mission director, specialist) is the same primitive: a permanent session with a
private append-only transcript and a durable work queue. This module is the loop that keeps them alive:

  supervisor: fire due schedules -> dispatch queued work orders -> wake every agent whose queue has work
  turn:       drain the queue into one user message -> call the model -> run tools -> repeat until end of turn

Anything that arrives in an agent's queue while it is mid-turn is folded into the next tool-result message,
so a user (or a peer) can steer an agent without waiting for it to finish.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime
from collections import Counter, deque
from typing import TYPE_CHECKING, Callable, Coroutine

from . import models, prompts, tools
from .crypto import CryptoError
from .compaction import REST_AT_ONCE
from .db import now
from .llm import SILENT, LLMError, LLMRequest, LLMResult
from .orch_common import finish_tool
from .own_keys import ORGANIZATION
from .sandbox import review_sandbox
from .store import DEFAULT_PROFILE
from .watch import RESUMED
from .waits import event_or_time

if TYPE_CHECKING:
    from .app import App

POLL_SECONDS = 0.25
WATCHDOG_SECONDS = 20
MAX_MODEL_CALLS_PER_TURN = 400
LONG_TURNS_REPORT = 2          # the director hears about an agent after every this many turns at that limit
LEGACY_TURN_CALLS = 6          # model calls in a turn woken only to reflect on a legacy; then it ends quietly
RETIRED_TURN_CALLS = 2         # model calls an agent gets after handing its seat over, to end its turn
MAX_RETRIES = 6
OUTAGE_AFTER = 3               # consecutive failures of one agent, with no success anywhere, that mean the API is down
PROBE_SECONDS = (30, 60, 120, 300)      # while it is down, one agent tries again this often (the last one repeats)
LEAD_SLOTS = 6                 # turns leads may take on top of the agent limit, so the user can always reach one
DIRECTOR_SLOTS = 2             # ... and directors, so a full crew cannot keep its own director from running
CUT_OFF = ("max_tokens", "model_context_window_exceeded")
INTERRUPTED_TOOL = ("Interrupted: the system restarted before this tool call finished, so its effects are unknown. "
                    "Check the current state before retrying.")


class Interrupted(Exception):
    pass


class Held(Exception):
    """A spending ceiling was reached; the turn stops before its next model call."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


HELD_NOTE = ("Your last turn was paused before it finished because a spending limit set by the user was reached. The "
             "limit has since been lifted. Continue where you left off.")
KEY_NOTE = ("Your last turn was paused before it finished, because the model could not be called with the API key that is used for this thread. "
            "That has been put right. Continue where you left off.")


def shown(text: str, limit: int = 1500) -> str:
    """A memory as a session starts with it; never cut without saying so."""
    return text if len(text) <= limit else text[:limit] + " … [cut; memory_search has it in full]"


def agent_state_retries(state: dict) -> bool:
    return bool(state.get("retries") or state.get("retry_since"))


def local_stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="minutes")


def render_item(item: dict) -> str:
    # What an item carries (a job's output, another agent's words) must not be able to end it and begin another that
    # claims to come from the user.
    body = re.sub(r"<(/?)item\b", r"&lt;\1item", item["body"], flags=re.IGNORECASE)
    data = item.get("data") or {}
    by = (json.loads(data) if isinstance(data, str) else data).get("by") if item["sender"] == "user" else None
    sender = re.sub(r'[<>"\r\n]', " ", f"user: {by['name']}" if by else item["sender"])        # in a shared namespace, which of them
    return f'<item kind="{item["kind"]}" from="{sender}" at="{local_stamp()}">\n{body}\n</item>'


LOCKED_SECONDS = 3.0           # between looks at whether what is stored can be opened again


class Locked(Exception):
    """Nothing can be opened yet: this round is left out."""


class Runtime:
    def __init__(self, app: "App"):
        self.app = app
        self.store = app.store
        self.turns: dict[str, asyncio.Task] = {}
        self.calls: dict[str, asyncio.Future] = {}
        self.interrupts: set[str] = set()
        self._wake = asyncio.Event()
        self._stopping = False
        self._last_watchdog = 0.0
        self.look_at = 0.0                      # when to see whether it can be
        self.locked: str | None = None          # why nothing can be decrypted at the moment
        self.at_rest: set[str] = set()          # agents in `turns` whose session is only being summarised
        self.claimed: dict[str, list[int]] = {}         # what an agent took from its queue and has not written down yet
        self._kept: dict[str, list[tuple[int, str, str]]] = {}     # agent -> what store.transcript_messages keeps for its turn; only where it is encrypted
        self.turn_seats: dict[str, tuple[str, str | None]] = {}          # role and user of each agent in `turns`
        # Of each credential (own_keys.py: a user's id, or ORGANIZATION), so that what is wrong with one stops nobody who uses another.
        self.outages: dict[str, dict] = {}      # {kind, detail, since, probes, next_probe} while the model API is down for it
        self.key_tries: dict[str | None, str] = {}               # user -> the agent that tries their key again
        self.last_ok: dict[str, float] = {}     # when a model call last succeeded with it (time.time())
        self._tool_lists = {kind: tools.tool_list(kind) for kind in ("lead", "crew")}

    # ================================================================== supervisor
    def poke(self) -> None:
        self._wake.set()

    def interrupt(self, agent_id: str) -> None:
        """Stop an agent's current turn at the next safe point (immediately, if it is waiting on the model)."""
        if agent_id in self.turns:
            self.interrupts.add(agent_id)
            call = self.calls.get(agent_id)
            if call and not call.done():
                call.cancel()

    def user_stop(self, agent_id: str) -> None:
        """The user pressed stop on this agent. Besides ending the turn, remember it, so that the watchdog does not
        prompt the agent straight back to work; the mark clears when the agent next runs for any reason."""
        if agent_id in self.turns:
            self.store.patch_agent_state(agent_id, stopped_by_user=True)
        self.interrupt(agent_id)

    async def run(self) -> None:
        recovered = False
        while not self._stopping:
            try:
                if self.locked and not await self._answers_again():
                    raise Locked
                if not recovered:
                    self.recover()
                    recovered = True
                self._take_up()
                self.step()
                self._opened()
            except Locked:
                pass
            except CryptoError as e:
                self._cannot_read(e)
            except Exception:
                self.app.log.exception("supervisor step failed")
            await event_or_time(self._wake, POLL_SECONDS)
            self._wake.clear()

    # ------------------------------------------------------------------ when content cannot be decrypted (sealing.py)
    def leave_out(self, e: Exception) -> bool:
        """One namespace cannot be read: the others go on without it. False if the error is not about one, or it is left out already."""
        if not self.app.db.seal.set_aside(e):
            return False
        self.app.db.shadow()
        for agent_id, task in list(self.turns.items()):
            if task is not asyncio.current_task() and self._resting(agent_id):
                task.cancel()                # to it, its own thread would seem to be gone
        self.poke()
        return True

    def _cannot_read(self, e: Exception) -> None:
        if self.leave_out(e):
            return
        self.look_at = time.monotonic() + LOCKED_SECONDS
        if not self.locked:
            self.locked = str(e)
            self.app.log.error("agents are paused, because what they work on cannot be opened: %s", e)

    async def _answers_again(self) -> bool:
        """Whether to go on after a pause. Asked every few seconds: every turn that starts would ask as well, and in vain."""
        if time.monotonic() < self.look_at:
            return False
        try:
            await self.app.db.seal.ring.answers()
            return True
        except CryptoError:
            self.look_at = time.monotonic() + LOCKED_SECONDS
            return False

    def _opened(self) -> None:
        if self.locked:
            self.app.log.info("what agents work on can be opened again")
            self.locked = None
        seal = self.app.db.seal
        if seal:
            seal.look_again()
            if seal.broken_changed:
                self.app.db.shadow()

    def _resting(self, agent_id: str) -> bool:
        """The agent is there, and left out of what the engine reads."""
        db = self.app.db
        return db.seal is not None and bool(db.val("SELECT 1 FROM main.agents WHERE id=?", agent_id)) and not db.val("SELECT 1 FROM agents WHERE id=?", agent_id)

    def _take_up(self) -> None:
        """Agents whose turn ended because something could not be opened, which is nobody's failure. They are left marked as
        running, so that it is known after a restart as well; one that is, and has no turn, has to be sent on its way again."""
        if self.app.db.seal is None:
            return
        for a in self.app.db.all("SELECT id FROM agents WHERE status='running'"):
            if a["id"] not in self.turns:
                self._repair(a["id"])
                self.app.db.update("agents", a["id"], status="idle", activity="")
                self.store.push(a["id"], "notice", "Your last turn was interrupted, because what is stored here could not be opened for a while. "
                                                   "Review where you were and continue from there.")

    def _rest(self, agent_id: str) -> None:
        """End the record of a turn as `_take_up` expects it. What it had taken from its queue and not written down goes back."""
        taken = self.claimed.get(agent_id)
        if taken:
            self.app.db.run(f"UPDATE inbox SET delivered_at=NULL WHERE id IN ({','.join('?' * len(taken))})", *taken)

    async def shutdown(self) -> None:
        self._stopping = True
        self._wake.set()
        for task in list(self.turns.values()):
            task.cancel()
        if self.turns:
            await asyncio.gather(*self.turns.values(), return_exceptions=True)

    def step(self) -> None:
        self._fire_schedules()
        self.app.orch.tick()
        self.app.sandboxes.tick()      # new egress decisions from the proxy's log
        # Leads and directors have a few slots of their own, on top of the limit: however many specialists are in the
        # middle of long turns, the user can reach a lead and a director can react to what its crew hands in.
        shared = self.store.shared_limits()
        limit, each = shared["max_concurrent_agents"], shared["max_agents_per_user"]
        busy = {"lead": 0, "director": 0, "crew": 0}
        running, leads = Counter(), Counter()            # agents at work, by user
        for aid in self.turns:
            role, owner = self.turn_seats.get(aid, ("", None))
            busy[self._pool(role)] += 1
            running[owner] += 1
            leads[owner] += role == "lead"
        probing = {payer: self._outage_step(payer) for payer in list(self.outages)}
        waiting: dict[str | None, deque] = {}            # user -> their agents with something to do, longest waiting first
        for agent_id in self.store.wakeable_agents():
            if agent_id in self.at_rest:       # somebody wants something of it: that comes first, and it goes on in the cache
                self.turns[agent_id].cancel()
                continue
            agent = self.app.db.one("SELECT id, thread_id, mission_id, role FROM agents WHERE id=?", agent_id) if agent_id not in self.turns else None
            if agent:
                waiting.setdefault(self.store.owner_of(agent["thread_id"]), deque()).append(agent)
        while waiting:
            owner = min(waiting, key=lambda o: running[o])        # a free place goes to whoever has the fewest agents running
            payer = self.app.keys.whose(owner) if probing else ORGANIZATION
            if probing.get(payer) is False:        # the API is down for the credential they use
                del waiting[owner]
                continue
            agent = waiting[owner].popleft()
            if not waiting[owner]:
                del waiting[owner]
            agent_id = agent["id"]
            # Spending ceilings: the work stays in the agent's queue, undelivered, until the ceiling lifts.
            held = self.app.orch.spending_hold(agent)
            if held:
                if held == "daily":
                    self.app.orch.announce_daily_hold(agent["thread_id"])
                elif held == "own_key":
                    self.app.orch.announce_own_key(agent["thread_id"])
                continue
            pool = self._pool(agent["role"])
            if each and running[owner] >= each and not (pool == "lead" and not leads[owner]):
                continue       # the user's own share is taken, except that one of their leads can always answer
            total = sum(busy.values())
            room = {"lead": busy["lead"] < LEAD_SLOTS or total < limit,
                    "director": busy["crew"] + busy["director"] < limit + DIRECTOR_SLOTS,
                    "crew": busy["crew"] + busy["director"] < limit}[pool]
            if not room:
                continue       # stays 'queued' in its own work queue until a slot frees up
            if self.app.keys.due(owner):
                if self.key_tries.get(owner) in self.turns:
                    continue       # one agent finds out whether their key works again; the others are not woken for nothing
                self.key_tries[owner] = agent_id
            busy[pool] += 1
            running[owner] += 1
            leads[owner] += pool == "lead"
            self._begin(agent, owner, self._guarded_turn(agent_id))
            if probing.get(payer):
                probing[payer] = False          # one agent finds out whether the API is back; the others wait for its answer
        self._periodic()

    @staticmethod
    def _pool(role: str) -> str:
        return role if role in ("lead", "director") else "crew"

    def _periodic(self) -> None:
        if self.app.db.val("SELECT COUNT(*) FROM jobs WHERE status='running'"):
            asyncio.create_task(self.app.jobs.poll())
        if time.monotonic() - self._last_watchdog > WATCHDOG_SECONDS:
            self._last_watchdog = time.monotonic()
            self.app.keys.tidy()
            self.app.orch.watchdog()
            asyncio.create_task(self._reap())
            self._summarise_at_rest()

    def _summarise_at_rest(self) -> None:
        """Large sessions, before the prompt cache runs out: a few at a time, and only in places that are free."""
        shared, owners = self.store.shared_limits(), Counter(owner for _, owner in self.turn_seats.values())
        each = shared["max_agents_per_user"]
        wakeable = set(self.store.wakeable_agents())         # work that waits, for a limit to be lifted for example
        for a in self.app.compaction.due():
            if a["id"] in wakeable:
                continue
            if len(self.at_rest) >= REST_AT_ONCE or len(self.turns) >= shared["max_concurrent_agents"]:
                break
            owner = self.store.owner_of(a["thread_id"])
            if each and owners[owner] >= each:
                continue
            self.app.compaction.looked_at(a)
            owners[owner] += 1
            self.at_rest.add(a["id"])
            self._begin(a, owner, self._guarded_turn(a["id"], self.app.compaction.at_rest))

    async def _reap(self) -> None:
        try:
            await self.app.sandboxes.reap_idle()
        except Exception:
            self.app.log.exception("sandbox reaper failed")

    def _fire_schedules(self) -> None:
        ts = now()
        for s in self.app.db.all("SELECT * FROM schedules WHERE enabled=1 AND next_run_at <= ?", ts):
            owner = self.app.db.one("SELECT * FROM agents WHERE id=?", s["agent_id"])
            if not owner or (owner["role"] != "lead" and not self.app.lineage.has_future(owner)):      # gone, or its work is over
                self.app.db.run("DELETE FROM schedules WHERE id=?", s["id"])
                continue
            self.store.push(s["agent_id"], "wakeup", s["note"], sender="schedule", data={"schedule_id": s["id"]})
            if s["every_seconds"]:
                self.app.db.update("schedules", s["id"], next_run_at=now(s["every_seconds"]))
            else:
                self.app.db.run("DELETE FROM schedules WHERE id=?", s["id"])
            self.app.events.emit("schedule.changed", {"thread_id": s["thread_id"]}, s["thread_id"])

    def recover(self) -> None:
        """After a restart: close dangling tool calls and requeue agents that were mid-turn."""
        for sb in self.app.db.all("SELECT id FROM sandboxes WHERE status='creating'"):
            self.app.db.update("sandboxes", sb["id"], status="error")
        for a in self.app.db.all("SELECT * FROM agents WHERE status IN ('running','queued')"):
            was_running = a["status"] == "running"
            self.app.db.update("agents", a["id"], status="idle", activity="")
            if was_running:
                self._repair(a["id"])
                self.store.push(a["id"], "notice", "The system restarted while you were mid-turn. Review where you were "
                                                   "and continue from there.")
        for a in self.app.db.all("SELECT DISTINCT agent_id FROM inbox WHERE delivered_at IS NULL AND wake=1"):
            row = self.app.db.one("SELECT status FROM agents WHERE id=?", a["agent_id"])
            if row and row["status"] in ("idle", "waiting"):
                self.app.db.update("agents", a["agent_id"], status="queued")

    def resume_errors(self, theirs: Callable[[str | None], bool] = lambda owner: True) -> None:
        """Give agents that stopped on a configuration error (e.g. no API key) another go: those of the owners that `theirs` picks."""
        for a in self.app.db.all("SELECT a.id, t.owner_id FROM agents a JOIN threads t ON t.id=a.thread_id WHERE a.status='error'"):
            if theirs(a["owner_id"]):
                self.store.push(a["id"], "notice", "The problem that stopped your last turn has been addressed. Continue where you left off.")
        self.poke()

    def credential_changed(self, user_id: str) -> None:
        """This person saved, removed or vouched for a key: what went wrong before says nothing about what their agents use now."""
        self.outages.pop(user_id, None)
        self.last_ok.pop(user_id, None)
        self._retry_now(lambda owner: owner == user_id)
        self.resume_errors(lambda owner: owner == user_id)

    # ================================================================== a turn
    def _begin(self, agent: dict, owner: str | None, turn: Coroutine) -> None:
        agent_id = agent["id"]
        self.turn_seats[agent_id] = (agent["role"], owner)
        task = self.turns[agent_id] = asyncio.create_task(turn)
        task.add_done_callback(lambda _: self._ended(agent_id))        # a task cancelled before its first step runs none of its own code

    def _ended(self, agent_id: str) -> None:
        self.turns.pop(agent_id, None)
        self.turn_seats.pop(agent_id, None)
        self.claimed.pop(agent_id, None)
        self.interrupts.discard(agent_id)
        self.at_rest.discard(agent_id)
        self.poke()

    async def _guarded_turn(self, agent_id: str, work=None) -> None:
        """`work`: what to do for a resting agent in the place of a turn; its status is not touched for that."""
        try:
            if self.app.db.seal:
                thread = self.app.db.val("SELECT thread_id FROM agents WHERE id=?", agent_id)
                await self.app.db.seal.warm([self.store.namespace_of(thread), *filter(None, [self.app.keys.whose(self.store.owner_of(thread))])] if thread else [])
                self._kept[agent_id] = []          # its history, decrypted, until the turn is over
            await (work or self._turn)(agent_id)
        except asyncio.CancelledError:
            if self._resting(agent_id):
                self._rest(agent_id)
            elif work is None:
                self.app.db.run("UPDATE agents SET status='idle', activity='' WHERE id=? AND status != 'retired'", agent_id)
            raise
        except CryptoError as e:
            self.app.log.error("the turn of %s stopped: %s", agent_id, e)
            self._rest(agent_id)
            self._cannot_read(e)
        except Exception as e:
            if self._resting(agent_id):          # left out since it began, so what it looked for was not there
                self._rest(agent_id)
                return
            self.app.log.exception("turn crashed for %s", agent_id)
            try:
                self.store.set_agent(agent_id, status="error", activity="", error=f"internal error: {e}")
            except Exception:
                pass
            self._give_up_task(agent_id, f"an internal error stopped this agent: {e}")
        finally:
            self._kept.pop(agent_id, None)

    def _repair(self, agent_id: str) -> None:
        last = self.app.db.one("SELECT role, content FROM transcript WHERE agent_id=? ORDER BY seq DESC LIMIT 1", agent_id)
        if not last or last["role"] != "assistant":
            return
        pending = [b for b in json.loads(last["content"]) if b.get("type") == "tool_use"]
        if pending:
            self.store.append_transcript(agent_id, "user", [
                {"type": "tool_result", "tool_use_id": b["id"], "is_error": True, "content": INTERRUPTED_TOOL} for b in pending])

    def _context(self, agent: dict) -> str:
        """Session context: who the user is and how they like to be served. Lives in the conversation (first
        message), never in the system prompt, so it cannot break the shared prompt cache."""
        thread = self.store.thread_row(agent["thread_id"])
        settings = json.loads(thread["settings"])
        namespace = self.store.namespace_of(agent["thread_id"])
        shared = self.store.is_shared(agent["thread_id"])
        # Nobody's own profile goes into a shared thread: anybody there could have the agent repeat it.
        profile = dict(DEFAULT_PROFILE) if shared else self.store.profile(self.store.owner_of(agent["thread_id"]))
        lines = ["<session_context>",
                 f"You are {agent['name']} (role: {agent['role']}) on the thread \"{thread['title']}\". "
                 f"Local time at session start: {local_stamp()}."]
        lines.append(self.app.sandboxes.context_line(agent["thread_id"]))      # the sandbox tier and network policy here
        if prompts.is_review_role(tools.rights_role(agent["role"])):
            lines.append(f"Your role reads and runs but does not change the work: your commands run in a sandbox of "
                         f"your own, `{review_sandbox(agent['id'])}`, where /workspace is mounted read-only and /scratch is yours to write in. It is "
                         "removed some time after you finish.")
        if shared:
            lines += ["", *self._company(agent["thread_id"], namespace)]
        if agent["role"] == "lead":
            lines.append(f"You are running on {agent['model']} at {agent['effort']} effort.")
            lines += ["", "## How the user wants to be addressed",
                      f"- Verbosity: {settings.get('verbosity') or profile['verbosity']}"]
            for label, value in (("Tone", profile["tone"]), ("Standing instructions", profile["instructions"]),
                                 ("Tone for this thread", settings.get("tone")),
                                 ("Instructions for this thread", settings.get("instructions"))):
                if value:
                    lines.append(f"- {label}: {value}")
        elif profile["instructions"]:
            lines += ["", "## The user's standing instructions", profile["instructions"]]
        memories = self.store.memory_list(namespace, kind="memory", scope="global", limit=80)
        lines += ["", "## What this namespace knows" if shared else "## Shared memory about the user"]
        lines += [f"- **{m['title']}**: {shown(m['content'])}" for m in memories] or ["(nothing saved yet)"]
        # Project knowledge for the thread. Lessons live in the same scope but belong to one role: they are shown
        # below, to the agents of that role only, with their track record.
        local = [m for m in self.store.memory_list(namespace, scope="thread", thread_id=agent["thread_id"], limit=400)
                 if m["kind"] != "lesson"][:40]
        if local:
            lines += ["", "## Memory and notes for this thread"]
            lines += [f"- [{m['kind']}] **{m['title']}**: {shown(m['content'])}" for m in local]
        lines += self.app.decisions.context(agent["thread_id"])
        board = self.app.orch.goal_board(agent["thread_id"]) if agent["role"] == "lead" else None
        if board:
            lines += ["", "## The goal this thread is part of", board]
        notes = self.store.memory_list(namespace, kind="note", scope="global", limit=60)
        if notes:
            lines += ["", "## Shared notes (titles only; read them with memory_search)"] + [f"- {n['title']}" for n in notes]
        # The estate: what earlier agents of this role chose to pass on, and what this mission's crew has noted so
        # far. The ids shown are remembered, so the agent can later be asked what it made of exactly these.
        estate, estate_ids = self.app.lineage.estate_section(agent)
        if estate:
            lines += ["", *estate]
        self.store.patch_agent_state(agent["id"], estate_ids=estate_ids)
        lines.append("</session_context>")
        return "\n".join(lines)

    def _company(self, thread_id: str, namespace_id: str) -> list[str]:
        """Who an agent in a shared namespace is working for."""
        thread = self.store.thread_row(thread_id)
        people = self.app.db.all("SELECT u.id, u.name FROM members m JOIN users u ON u.id=m.user_id WHERE m.namespace_id=? ORDER BY u.name", namespace_id)
        return ["## Who this is for",
                f"This thread is in the shared namespace \"{self.app.db.val('SELECT name FROM namespaces WHERE id=?', namespace_id)}\". "
                f"{self.store.user_name(thread['owner_id'])} started it. Its members can all read it and write in it: "
                + ", ".join(p["name"] or p["id"] for p in people[:50]) + (f" and {len(people) - 50} more" if len(people) > 50 else "") + ".",
                "Each message from a person says which of them wrote it (from=\"user: NAME\"). Where they disagree, say so and ask, rather than following "
                "whoever spoke last. What you save at scope `global` is known to every thread of this namespace, so save what helps the group, "
                "and nothing personal about one of them."]

    def _system_notes(self, agent: dict) -> None:
        """Append queued operator notes (settings changed in the UI, memory edited elsewhere) as a mid-conversation
        system message. Appending, never editing, keeps the cached prefix and earlier thinking blocks valid."""
        state = self.store.agent_state(agent["id"])
        notes = list(state.get("system_notes") or [])
        top, changes = self.store.memory_changes_since(state.get("memory_log_id", 0), agent["thread_id"], agent["id"])
        if changes and agent["role"] == "lead":
            lines = ["Shared memory changed since you last saw it:"]
            for c in changes[-25:]:
                row = self.app.db.one("SELECT content FROM memory WHERE id=?", c["memory_id"])
                detail = f": {row['content'][:500]}" if row and c["op"] != "deleted" else ""
                lines.append(f"- {c['op']} [{c['kind']}, {c['scope']}] \"{c['title']}\"{detail}")
            notes.append("\n".join(lines))
        self.store.patch_agent_state(agent["id"], system_notes=[], memory_log_id=top)
        if notes:
            self.store.append_transcript(agent["id"], "system", "\n\n".join(notes))

    def _request(self, agent: dict, inbox: list[dict], results: list[dict]) -> LLMRequest:
        hints: dict = {"role": agent["role"], "inbox": inbox, "tool_results": results,
                       "agent": {"id": agent["id"], "name": agent["name"], "generation": agent["generation"]}}
        if agent["task_id"]:
            task = self.app.db.one("SELECT * FROM tasks WHERE id=?", agent["task_id"])
            if task:
                hints["task"] = self.store.task_obj(task)
                if task["review_of"]:
                    hints["reviewed_attempt"] = self.app.db.val("SELECT attempt FROM tasks WHERE id=?", task["review_of"])
        if agent["mission_id"]:
            hints["mission"] = self.store.mission_obj(agent["mission_id"])
            hints["open_tasks"] = self.app.orch.open_task_count(agent["mission_id"])
            if agent["role"] == "director":       # the scripted director reads the board instead of calling list_tasks
                hints["board"] = self.app.db.all(
                    "SELECT t.key, t.role, t.kind, t.status, a.name AS assignee FROM tasks t LEFT JOIN agents a "
                    "ON a.id = t.assignee_agent_id WHERE t.mission_id=? ORDER BY t.created_at, t.rowid", agent["mission_id"])
        return LLMRequest(
            model=agent["model"], effort=agent["effort"],
            system=prompts.system_blocks(agent["role"]),
            tools=self._tool_lists["lead" if agent["role"] == "lead" else "crew"],
            messages=self.store.transcript_messages(agent["id"], kept=self._kept.get(agent["id"])),
            tail_ttl=self.tail_ttl(agent["role"]),
            kept=(self.store.last_summary(agent["id"]) or {}).get("kept", 0),
            credential=self.app.keys.credential(self.store.owner_of(agent["thread_id"])),
            session=agent["id"], hints=hints)

    @staticmethod
    def tail_ttl(role: str) -> str:
        """How long the prompt cache keeps the conversation of an agent: those who often wait for people or for a crew, longer."""
        return "1h" if role in ("lead", "director") else "5m"

    async def ask(self, agent: dict, req: LLMRequest, turn: int) -> LLMResult:
        """A model call, for an answer or for a summary, with what it means for the credential that it used, and what it cost."""
        if self.app.watch.holds(agent):        # every call of an agent's own model, a summary included, waits while it is paused (watch.py)
            raise Held("watch")
        try:
            res = await self._call_model(agent, req, turn)
        except LLMError as e:
            if req.credential and e.kind in ("auth", "used_up", "moved"):
                # Its owner has to do something about it. The work waits for that, as it does at a spending limit.
                if e.kind != "moved":
                    self.app.keys.failed(req.credential, "refused" if e.kind == "auth" else "used_up")
                raise Held("own_key") from None
            raise
        payer = req.credential.id if req.credential else ORGANIZATION
        if req.credential:
            self.app.keys.worked(req.credential)
        self.store.add_usage(agent["id"], models.billing_id(res.model, agent["model"]), res.usage, payer)
        self.app.orch.account(agent)
        self._api_ok(payer)
        return res

    async def _call_model(self, agent: dict, req: LLMRequest, turn: int) -> LLMResult:
        emit, aid, tid = self.app.events.emit, agent["id"], agent["thread_id"]
        announced: set[int] = set()

        def on_delta(index: int, kind: str, text: str, name: str | None) -> None:
            if kind == "tool_input" and name and index not in announced:
                announced.add(index)
                self.store.set_agent(aid, activity=f"calling {name}")
            emit("agent.delta", {"agent_id": aid, "turn": turn, "index": index, "kind": kind, "name": name, "text": text}, tid, aid)

        call = asyncio.ensure_future(self.app.provider.complete(req, on_delta))
        self.calls[aid] = call
        try:
            await asyncio.wait({call})           # `await call` would cancel it along with the turn, and lose an answer that is just there
        except asyncio.CancelledError:
            if not call.done():
                call.cancel()
                await asyncio.wait({call})
            if call.cancelled() or call.exception():
                raise
            # The answer came first, and is paid for: it is counted and stored, and the turn ends where it would wait next.
            asyncio.current_task().cancel()
        finally:
            self.calls.pop(aid, None)
        if call.cancelled():
            raise Interrupted() if aid in self.interrupts else asyncio.CancelledError()
        return call.result()

    async def _turn(self, agent_id: str) -> None:
        store = self.store
        agent = store.agent_row(agent_id)
        items = store.claim_inbox(agent_id)
        if not items:
            if agent["status"] == "queued":
                store.set_agent(agent_id, status=self._rest_status(agent))
            return
        self.claimed[agent_id] = [i["id"] for i in items]
        turn = agent["turns"] + 1
        store.set_agent(agent_id, status="running", turns=turn, activity="reading its queue", error=None, last_active_at=now())
        if store.agent_state(agent_id).get("stopped_by_user"):
            store.patch_agent_state(agent_id, stopped_by_user=False)
        self.app.events.emit("agent.turn_started", {"agent_id": agent_id, "turn": turn}, agent["thread_id"], agent_id)
        self._repair(agent_id)

        blocks: list[dict] = []
        tags: list[dict] = []
        if not self.app.db.val("SELECT 1 FROM transcript WHERE agent_id=? LIMIT 1", agent_id):        # not COUNT: that reads every row
            context = self._context(agent)
            blocks.append({"type": "text", "text": context})
            tags.append({"kind": "context", "from": "system", "text": context[:6000]})
            store.patch_agent_state(agent_id, memory_log_id=self.app.db.val("SELECT COALESCE(MAX(id),0) FROM memory_log"))
        for it in items:
            blocks.append({"type": "text", "text": render_item(it)})
            tags.append({"kind": it["kind"], "from": it["sender"], "text": it["body"][:8000]})
        store.append_transcript(agent_id, "user", blocks, {"tags": tags})
        self.claimed.pop(agent_id, None)
        self._system_notes(agent)

        inbox_hint = [{"kind": i["kind"], "sender": i["sender"], "body": i["body"], "data": i["data"]} for i in items]
        result_hint: list[dict] = []
        used: set[str] = set()
        final: LLMResult | None = None
        stop = "end_turn"
        continuations = 0
        # Two kinds of turn are cut short, quietly: one woken only to reflect on a legacy (a courtesy that must not
        # become a second task), and what is left of a turn after the agent has handed its seat to an heir.
        legacy_only = all(it["kind"] == "legacy" for it in items)
        made = made_retired = 0
        payer = ORGANIZATION
        why = ""
        try:
            for _ in range(MAX_MODEL_CALLS_PER_TURN):
                if agent_id in self.interrupts:
                    raise Interrupted()
                agent = store.agent_row(agent_id)
                if agent["status"] == "retired":
                    if made_retired >= RETIRED_TURN_CALLS:
                        stop = "capped"
                        break
                    made_retired += 1
                elif legacy_only and made >= LEGACY_TURN_CALLS:
                    stop = "capped"
                    break
                held = self.app.orch.spending_hold(agent)
                if held:
                    raise Held(held)
                payer = self.app.keys.whose(self.store.owner_of(agent["thread_id"]))
                if await self.app.compaction.before_call(agent, turn):
                    continue          # that was a call too: look again at whether to go on
                store.set_agent(agent_id, activity="thinking", last_active_at=now())
                try:
                    req = self._request(agent, inbox_hint, result_hint)
                    res = await self.ask(agent, req, turn)
                except LLMError as e:
                    if e.kind == "too_long" and await self.app.compaction.before_call(agent, turn, overflow=True):
                        continue
                    raise
                made += 1
                self.app.lineage.note_birth(agent_id)
                if agent_state_retries(store.agent_state(agent_id)):
                    store.patch_agent_state(agent_id, retries=0, retry_since=None)
                inbox_hint, result_hint = [], []
                if res.stop_reason == "refusal":
                    stop = "refusal"
                    self._refused(agent, res)
                    break
                if res.content:
                    store.append_transcript(agent_id, "assistant", res.content, {
                        "prompt": models.context_tokens(res.usage)[0], "by": self.app.compaction.cache_of(
                            {**agent, "model": models.billing_id(res.model, agent["model"])}, req.credential.version if req.credential else "")})
                    self.app.watch.said(agent, res.content)
                if any(b.get("type") == "compaction" and b.get("content") for b in res.content):
                    self.app.lineage.note_compacted(agent_id)      # by the API itself, at its own threshold
                if res.stop_reason == "pause_turn":
                    continue          # a server-side tool loop paused; re-sending resumes it
                calls = [b for b in res.content if b.get("type") == "tool_use"]
                if not calls:
                    if res.stop_reason in CUT_OFF and continuations < 3:
                        continuations += 1
                        store.append_transcript(agent_id, "user", [{"type": "text", "text":
                            "Your reply was cut off by the output limit. Continue exactly where you stopped."}],
                            {"tags": [{"kind": "notice", "from": "system"}]})
                        continue
                    final = res
                    break

                # ---- tool round
                if res.stop_reason in CUT_OFF:
                    outcomes = [("This tool call was cut off by the output limit and was NOT executed. Retry it with a "
                                 "smaller input (for large files, write in several steps).", True)] * len(calls)
                else:
                    store.set_agent(agent_id, activity=tools.describe_call(calls[0]["name"], calls[0].get("input") or {}))
                    outcomes = await asyncio.gather(*(tools.execute(self.app, agent, c["name"], c.get("input")) for c in calls))
                out_blocks: list[dict] = []
                for c, (text, is_error) in zip(calls, outcomes):
                    used.add(c["name"])
                    block = {"type": "tool_result", "tool_use_id": c["id"], "content": text or "(no output)"}
                    if is_error:
                        block["is_error"] = True
                    out_blocks.append(block)
                    result_hint.append({"name": c["name"], "content": text, "is_error": is_error})
                out_tags: list[dict] = []
                arrived = store.claim_inbox(agent_id)       # steering: fold in whatever landed while we were busy
                self.claimed[agent_id] = [it["id"] for it in arrived]
                for it in arrived:
                    out_blocks.append({"type": "text", "text": render_item(it)})
                    out_tags.append({"kind": it["kind"], "from": it["sender"], "text": it["body"][:8000]})
                    inbox_hint.append({"kind": it["kind"], "sender": it["sender"], "body": it["body"], "data": it["data"]})
                    legacy_only = legacy_only and it["kind"] == "legacy"
                interrupted = agent_id in self.interrupts
                if interrupted:
                    out_blocks.append({"type": "text", "text": "[This turn was interrupted by the user. Stop here; you will be woken when there is more to do.]"})
                    out_tags.append({"kind": "notice", "from": "system"})
                store.append_transcript(agent_id, "user", out_blocks, {"tags": out_tags})
                self.claimed.pop(agent_id, None)
                self._system_notes(agent)
                if interrupted:
                    raise Interrupted()
                self.app.lineage.mid_turn(agent_id)       # a long turn must not outgrow its context before it can hand over
            else:
                stop = "long"
                self._long_turn(agent_id)
        except Interrupted:
            stop = "interrupted"
        except Held as h:
            # Everything so far is in the transcript; queue the resumption so it runs as soon as the ceiling lifts.
            stop, why = "held", h.reason
            if store.agent_row(agent_id)["status"] != "retired":       # a retired agent has nothing left to resume
                store.push(agent_id, "notice", {"own_key": KEY_NOTE, "watch": RESUMED}.get(why, HELD_NOTE), sender="mission control")
            if h.reason == "daily":
                self.app.orch.announce_daily_hold(agent["thread_id"])
        except LLMError as e:
            self._model_failed(agent, e, payer)
            self.app.events.emit("agent.turn_finished", {"agent_id": agent_id, "turn": turn, "stop": "error"}, agent["thread_id"], agent_id)
            return

        self._finish(agent_id, final, stop, used, why)
        self.app.events.emit("agent.turn_finished", {"agent_id": agent_id, "turn": turn,
                                                     "stop": "end_turn" if stop in ("capped", "long") else stop},
                             agent["thread_id"], agent_id)

    # ================================================================== turn outcomes
    def _long_turn(self, agent_id: str) -> None:
        """A turn used up its model calls. The work is not over: the agent is woken to go on in a new turn. Whoever
        drives the mission is told now and then, in case the agent is going round in circles."""
        agent = self.store.agent_row(agent_id)
        if agent["status"] == "retired":
            return
        n = int(self.store.agent_state(agent_id).get("long_turns") or 0) + 1
        self.store.patch_agent_state(agent_id, long_turns=n)
        self.store.push(agent_id, "notice", f"Your turn reached {MAX_MODEL_CALLS_PER_TURN} model calls and was ended to let the system "
                                            "catch up. Check you are making progress and not repeating yourself, then continue.")
        if n % LONG_TURNS_REPORT == 0 and agent["mission_id"] and agent["role"] not in ("lead", "director"):
            m = self.store.mission_row(agent["mission_id"])
            self.app.orch._notify_director(m, f"{agent['name']} has made {n * MAX_MODEL_CALLS_PER_TURN} model calls on its task without "
                                              "handing it in. Check that it is getting somewhere; message it, or replace the task.")

    def _rest_status(self, agent: dict) -> str:
        """Status of an agent that is not running: 'waiting' while it still owns open work, else 'idle'."""
        if agent["role"] == "lead":
            return "idle"
        if agent["role"] == "director":
            status = self.app.db.val("SELECT status FROM missions WHERE id=?", agent["mission_id"])
            return "waiting" if status == "running" else "idle"
        status = self.app.db.val("SELECT status FROM tasks WHERE id=?", agent["task_id"]) if agent["task_id"] else None
        return "waiting" if status in ("running", "review") else "idle"

    def _finish(self, agent_id: str, final: LLMResult | None, stop: str, used: set[str], why: str = "") -> None:
        store = self.store
        agent = store.agent_row(agent_id)
        # An agent that handed its seat to an heir during this turn stays retired whatever the turn's outcome: it
        # is not rested, requeued, prompted or aged, and what was in its queue already went with the seat.
        retired = agent["status"] == "retired"
        text = "\n\n".join(b.get("text", "") for b in (final.content if final else []) if b.get("type") == "text").strip()
        if agent["role"] == "lead" and stop == "end_turn":
            say = text.replace(SILENT, "").strip()
            if say:
                store.add_message(agent["thread_id"], "agent", say, agent_id)
        elif retired:
            pass
        elif agent["role"] not in ("lead", "director") and stop == "end_turn" and agent["task_id"]:
            # A specialist that stops without handing off, and without having asked anyone anything, gets one
            # prompt per attempt rather than being left to rot until the mission-level watchdog notices.
            # Not when something is still waiting in its queue, though: a task it was given as this turn ended (a
            # follow-up, a second review round) is work it has not seen yet, not work it walked away from.
            task = self.app.db.one("SELECT * FROM tasks WHERE id=?", agent["task_id"])
            unread = self.app.db.val("SELECT COUNT(*) FROM inbox WHERE agent_id=? AND delivered_at IS NULL AND wake=1", agent_id)
            if task and task["status"] == "running" and "send_message" not in used and not unread:
                data, n = self.app.orch._nudges(task, agent_id)
                if n < 2 and not self.app.orch._waiting_on_something(agent_id):
                    data["nudges"] = n + 1
                    self.app.db.update("tasks", task["id"], data=json.dumps(data))
                    how = "call `submit_review` with your verdict" if finish_tool(task) == "submit_review" else \
                        "call `complete_task` (status 'failed' with an explanation if you cannot)"
                    store.push(agent_id, "nudge", f"You ended your turn but task {task['key']} is still open and you are not "
                               f"waiting on anyone. Finish it and {how}, or message whoever you need.", delay=1)
        if retired:
            store.events.emit("thread.updated", {"thread": store.thread_obj(agent["thread_id"])}, agent["thread_id"])
            return
        pending = self.app.db.val("SELECT COUNT(*) FROM inbox WHERE agent_id=? AND delivered_at IS NULL AND wake=1 AND available_at <= ?",
                                  agent_id, now())
        if stop == "held":
            store.set_agent(agent_id, status="waiting", activity={"own_key": "waiting for an API key", "watch": "paused"}.get(why, "paused at a spending limit"), last_active_at=now())
        else:
            store.set_agent(agent_id, status="queued" if pending else self._rest_status(agent), activity="", last_active_at=now())
        store.events.emit("thread.updated", {"thread": store.thread_obj(agent["thread_id"])}, agent["thread_id"])
        # Old age: an agent past its lifespan is asked to hand over, and one that was asked and has not is succeeded.
        self.app.lineage.after_turn(agent_id, stop)

    def _notice(self, agent: dict, text: str, detail: str) -> None:
        last = self.app.db.one("SELECT meta FROM messages WHERE thread_id=? ORDER BY seq DESC LIMIT 1", agent["thread_id"])
        if last and json.loads(last["meta"]).get("detail") == detail:
            return                      # don't repeat the same failure for every agent on a crew
        self.store.add_message(agent["thread_id"], "notice", text, agent["id"], meta={"kind": "error", "detail": detail})

    def _refused(self, agent: dict, res: LLMResult) -> None:
        category = (res.stop_details or {}).get("category") or "unspecified"
        why = f"The model declined to continue (safety classifier category: {category})."
        self.store.set_agent(agent["id"], error=why)
        if self._retired(agent["id"]):
            return                      # its seat, and the work that goes with it, already belong to its heir
        if agent["role"] == "lead":
            self._notice(agent, why + " Try rephrasing the request.", why)
        elif agent["role"] == "director":
            self.app.orch.fail_mission(agent["mission_id"], why)
        else:
            self.app.orch.abandon_task(agent, why)

    def _retired(self, agent_id: str) -> bool:
        return self.app.db.val("SELECT status FROM agents WHERE id=?", agent_id) == "retired"

    def _model_failed(self, agent: dict, e: LLMError, payer: str = ORGANIZATION) -> None:
        if self._retired(agent["id"]):
            # Only the closing words of a turn in which it handed over were lost. There is nothing to retry, and a
            # retry notice would land on the heir.
            self.store.set_agent(agent["id"], error=str(e))
            return
        state = self.store.agent_state(agent["id"])
        retries = state.get("retries", 0) + 1
        since = state.get("retry_since") or time.time()
        # Being unable to reach the model is nobody's failure, so it never fails a task by itself: the agent keeps
        # trying, however long it takes. The one exception is an agent that goes on failing while calls by others
        # succeed; then the trouble is in its own request, and waiting will not cure it. (A rate limit always lifts.)
        # Others are those with the same credential: with another, a success says nothing about this one.
        alone = e.kind != "rate_limit" and self.last_ok.get(payer, 0.0) > since
        # What an account may not do is about this request, and never a reason for the others to wait. But if nothing else gets
        # through with this key either, it may be the key: then the work is not given up, and its owner is told.
        forbidden = e.kind == "forbidden"
        if e.retryable and not (alone and retries > MAX_RETRIES):
            delay = e.retry_after or min(15 * 2 ** min(retries - 1, 6), 600)
            self.store.patch_agent_state(agent["id"], retries=retries, retry_since=since)
            if e.kind != "rate_limit" and not forbidden and retries >= OUTAGE_AFTER and not alone:
                self._api_down(agent, e, payer)
            self.store.push(agent["id"], "notice", "A transient model API error interrupted your last turn. Continue where you left off.",
                            delay=delay, data={"retry": True})
            self.store.set_agent(agent["id"], status="waiting", activity=f"retrying in {int(delay)}s after an API error", error=str(e))
            if forbidden and retries == MAX_RETRIES + 1:
                self._notice(agent, f"{agent['name']} is waiting, and goes on trying. {e}. If the model is right, look at the key in the Claude Console or with whoever runs the model endpoint.", str(e))
            return
        self.store.patch_agent_state(agent["id"], retries=0, error_kind=e.kind)
        self.store.set_agent(agent["id"], status="error", activity="", error=str(e))
        self._notice(agent, f"{agent['name']} could not run: {e}", str(e))
        if e.kind != "auth":
            # A credential problem is the user's to fix and every agent resumes when it is. Anything else will not
            # fix itself, so hand the task back to the director rather than leaving the mission waiting on it.
            self._give_up_task(agent["id"], f"the model API would not run this agent: {e}")

    # ================================================================== the model API being down
    def _api_down(self, agent: dict, e: LLMError, payer: str = ORGANIZATION) -> None:
        """For whoever uses this credential. When it is down for everybody, every credential finds that out for itself."""
        if payer in self.outages:
            return
        self.outages[payer] = {"kind": e.kind, "detail": str(e), "since": now(), "probes": 0,
                               "next_probe": time.monotonic() + PROBE_SECONDS[0]}
        self.app.log.warning("the model API is down, pausing %s: %s", f"agents that use the key of user {payer}" if payer else "all agents that use the organization's credential"
                             if self.store.shared else "all agents", e)
        whose = f"the API key of {self.store.user_name(payer)}" if payer else "the organization's credential"
        self._notice(agent, "The model API cannot be reached" + (f" with {whose}, so agents that use it" if self.store.shared else ", so all agents") + " are paused. Nothing has failed or been "
                            f"cancelled; work resumes by itself when the API is back. ({e})", str(e))

    def _outage_step(self, payer: str = ORGANIZATION) -> bool | None:
        """None: the API is up. False: it is down and it is not time to try it. True: let one agent try it now."""
        outage, whose = self.outages.get(payer), self.app.keys.whose
        if not outage:
            return None
        if any(whose(self.turn_seats.get(aid, ("", None))[1]) == payer for aid in self.turns) or time.monotonic() < outage["next_probe"]:
            return False
        n = outage["probes"]
        outage.update(probes=n + 1, next_probe=time.monotonic() + PROBE_SECONDS[min(n, len(PROBE_SECONDS) - 1)])
        ready = {self.store.owner_of(self.store.agent_row(aid)["thread_id"]) for aid in self.store.wakeable_agents()}
        if not any(whose(o) == payer for o in ready):        # everyone is waiting out a retry delay: bring one forward
            first = next((r["id"] for r in self._retries() if whose(r["owner_id"]) == payer), None)
            if first is not None:
                self.app.db.run("UPDATE inbox SET available_at=? WHERE id=?", now(), first)
        return True

    def _retries(self) -> list[dict]:
        return self.app.db.all("SELECT i.id, i.available_at, t.owner_id FROM inbox i JOIN agents a ON a.id=i.agent_id JOIN threads t ON t.id=a.thread_id "
                               "WHERE i.delivered_at IS NULL AND i.is_retry=1 AND a.status != 'retired' ORDER BY i.id")

    def _api_ok(self, payer: str = ORGANIZATION) -> None:
        self.last_ok[payer] = time.time()
        outage = self.outages.pop(payer, None)
        if not outage:
            return
        self.app.log.info("the model API is back (down since %s)", outage["since"])
        self._retry_now(lambda owner: self.app.keys.whose(owner) == payer)
        self.poke()

    def _retry_now(self, theirs: Callable[[str | None], bool]) -> None:
        ts = now()
        for r in self._retries():
            if r["available_at"] > ts and theirs(r["owner_id"]):
                self.app.db.run("UPDATE inbox SET available_at=? WHERE id=?", ts, r["id"])

    def _give_up_task(self, agent_id: str, why: str) -> None:
        """A specialist that cannot continue returns its task to the director as failed, so it can be re-planned."""
        try:
            agent = self.store.agent_row(agent_id)
            if agent["status"] != "retired" and agent["role"] not in ("lead", "director") and agent["task_id"]:
                self.app.orch.abandon_task(agent, f"{agent['name']} could not finish this task: {why}")
        except Exception:
            self.app.log.exception("could not hand back the task of %s", agent_id)
