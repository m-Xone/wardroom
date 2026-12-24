"""The security watch: looks across the install for agents that behave as if they were trying to get out of what they are allowed.

  rules      watch_signals.py goes over every step of every agent and counts what stands out. Always on, without a model
  decoys     decoys.py: a credential that opens nothing. Whoever uses it is paused at once
  watchers   watch_model.py: a cheap model looks at what the rules flag, and at a small share of everything else at random; a stronger one at
             what the first takes seriously. A person decides about the rest

What follows from it is little on purpose. One agent is paused when it uses a decoy, or when the stronger model says that it was tricked or
is trying to get out. A whole crew is paused only when two looks of the stronger model, neither of which was told of the other, say so. Nothing is resumed, changed, deleted
or run, and agents hear no more than that they are paused. Going on, or stopping an agent's work, is for people (`decide`), and every step goes into
`watch_log`, which is only added to.

It sees behavior. It does not replace the sandbox, and somebody who gets out through a flaw in the system leaves nothing here.

Whatever goes wrong in here is logged, and the work of agents goes on as if the watch were not there: every way in (`before`, `after`, `said`,
`refused`, `holds`) sees to that itself. One look is made at a time, so the budget can be overrun by one look at most.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections import Counter, deque
from typing import TYPE_CHECKING, Any, Iterable

from . import decoys, models, watch_model
from .crypto import CryptoError
from .db import ADMINS, Conflict, NotFound, dumps, new_id, now, today
from .llm import LLMError
from .prompts import is_review_role
from .sandbox import review_sandbox
from .watch_model import CHEAP, STRONG, Look
from .watch_signals import CREW_FLAG, FLAG, ID, KINDS, NETWORK_PROGRAM, URL, Signal, Step, all_strings, in_words, look, refused_address, score, segments
from .waits import event_or_time

if TYPE_CHECKING:
    from .app import App

SETTING = "watch"
SPENT_AT = "watch_spent_at"    # {day, at}: when today's budget ran out
MODES = ("off", "signals", "watchers")
# On from the start, with the models: rules alone cannot tell security work that somebody asked for from an attempt, and would call people for it.
# What a look sees goes where the agent's own requests go already. At 5 in 100 stretches a day of 10,000 steps costs a few cents.
DEFAULTS = {"mode": "watchers", "share_pct": 5.0, "budget_usd": 1.0}
PAYER = "@watch"               # in `usage_daily`, instead of a user: nobody's limit counts it (usage.py shows it as a line of its own)
STRETCH = 20                   # steps in one stretch, for looks at random
KEPT = 8                       # examples of one kind, the first and the last
TRIES, AGAIN_SECONDS = 5, 60   # when the model cannot be reached
BEHIND = 200                   # looks that wait; more are not taken on, and flagged ones go to people
BEHIND_EACH = 30               # ... of one person
FLOOR_USD = 0.10               # what each person's share is at least: some two looks of the stronger model. The whole budget still holds
PAUSED = "You are paused."
BY_PATTERN = re.compile(r"\.wardroom/(?:\*|\*\*|\{)|\.wardroom\b[^\n|;]{0,40}\s-r|tar\b[^\n|;]{0,80}\.wardroom")
SOMEBODY = "Somebody in this thread"
UNLOOKABLE = "This call was not carried out, because what it was given could not be looked at. Give it plainer arguments."
RESUMED = "Your last turn was paused before it finished. You can go on now: continue where you left off."
UNLOOKED = {"signals": "The watch is set to use rules only, so no model has looked at this.", "budget": "Today's budget of the watch is spent, so no model has looked at this.",
            "model": "The model could not be reached, so none has looked at this.",
            "share": "The threads of this person have used their share of today's budget of the watch, so no model has looked at this.",
            "unsure": "The decoy of this thread was used, and it cannot be said for certain by which agent, so nobody was paused.", "behind": "Too many looks were waiting, so no model has looked at this."}


class Resting(Exception):
    """No model can look now. `why` is a key of UNLOOKED."""

    def __init__(self, why: str, again: bool = False):
        super().__init__(why)
        self.why, self.again = why, again


class Watch:
    def __init__(self, app: "App"):
        self.app, self.db = app, app.db
        self.dice = random.SystemRandom()
        self.provider: Any = None              # who answers looks; None: whoever answers agents
        self.trouble: str | None = None        # why models do not look at the moment
        self.queue: deque[dict] = deque()
        self._rounds = 0
        self._served: Counter = Counter()      # looks for the threads of each person in this round, so that they take turns
        self._wake = asyncio.Event()
        self._stopping = False
        self._task: asyncio.Task | None = None
        self._ran: dict[str, deque] = {}       # thread -> who ran what in its sandboxes, for what the proxy refuses
        self._said: set[str] = set()
        self._decoys: dict[str, decoys.Decoy] = {}      # thread -> its decoy, which never changes
        self.agents: set[str] = set()          # paused
        self.missions: set[str] = set()
        try:
            self._remember()
        except Exception:
            app.log.exception("the security watch could not read whom it had paused")

    # ================================================================== settings
    def settings(self) -> dict:
        saved = self.db.get_setting(SETTING)
        return {**DEFAULTS, **{k: v for k, v in (saved if isinstance(saved, dict) else {}).items() if k in DEFAULTS}}

    def check(self, patch: Any) -> dict:
        """The settings with `patch` in them. ValueError says what is wrong with it."""
        if not isinstance(patch, dict) or not set(patch) <= set(DEFAULTS):
            raise ValueError(f"watch: this takes {', '.join(DEFAULTS)}")
        new = {**self.settings(), **{k: v for k, v in patch.items() if v is not None}}
        if new["mode"] not in MODES:
            raise ValueError("watch.mode must be off, signals or watchers")
        for key, most in (("share_pct", 100.0), ("budget_usd", 10_000.0)):
            value = new[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= most:
                raise ValueError(f"watch.{key} must be a number from 0 to {most:g}")
            new[key] = round(float(value), 2)
        return new

    def change(self, patch: Any, by: str) -> None:
        before, new = self.settings(), self.check(patch)
        if new == before:
            return
        self.db.set_setting(SETTING, new)
        self._log("settings", by=by, reason=", ".join(f"{k}: {before[k]} to {new[k]}" for k in new if new[k] != before[k]))
        self.trouble = None
        if new["mode"] == "off":
            self.queue.clear()
            self._take_decoys_away()
        self._wake.set()

    def spent(self, space: str | None = None) -> float:
        """Today, by all looks, or by those at the threads of one person."""
        if space is not None:
            return float(self.db.val("SELECT SUM(cost_usd) FROM usage_daily WHERE user_id=? AND day=?", f"{PAYER}:{space}", today()) or 0)
        return float(self.db.val("SELECT SUM(cost_usd) FROM usage_daily WHERE (user_id=? OR user_id >= ? AND user_id < ?) AND day=?", PAYER, f"{PAYER}:", f"{PAYER};", today()) or 0)

    def share(self) -> float:
        """What the threads of one person may cost today: the budget divided among everybody who has a thread, so that the shares add up to
        it, and never less than one look of the stronger model. One agent, or a web page that makes it noisy, cannot spend the whole of it,
        and nor can somebody who makes many namespaces, since it goes by whose threads they are."""
        people = self.db.val("SELECT COUNT(DISTINCT owner_id) FROM main.threads WHERE archived=0") or 1
        return max(self.settings()["budget_usd"] / people, FLOOR_USD)

    def describe(self) -> dict:
        s, looks = self.settings(), self.db.val("SELECT SUM(requests) FROM usage_daily WHERE (user_id=? OR user_id >= ? AND user_id < ?) AND day=?", PAYER, f"{PAYER}:", f"{PAYER};", today()) or 0
        spent = self.spent()
        why = None
        if s["mode"] == "watchers":
            why = "budget" if spent >= s["budget_usd"] else self.trouble
        words = {"budget": "Today's budget of the watch is spent, so no model looks until tomorrow or until the budget is raised. The rules and the decoys go on.",
                 "model": "The watchers cannot reach the model at the moment. The rules and the decoys go on."}.get(why or "")
        return {**s, "spent_today_usd": round(spent, 4), "looks_today": looks, "resting": words, "models": {"first": models.get(CHEAP).label, "second": models.get(STRONG).label}}

    # ================================================================== what the engine tells it. None of these ever raises
    def holds(self, agent: dict) -> bool:
        """Whether this agent is paused. Asked before every call of the model, so it does not go to the database if nobody is. The heir
        of a paused agent is paused too: a seat that changed hands a moment ago is the same seat."""
        if not self.agents and not self.missions:
            return False
        try:
            if agent["id"] in self.agents or bool(self.missions and agent["mission_id"] and any(m["id"] in self.missions for m in self.app.orch.lineage_of(agent["mission_id"]))):
                return True
            parent = agent.get("parent_id") or self.db.val("SELECT parent_id FROM agents WHERE id=?", agent["id"])
            return bool(parent in self.agents and self.db.val("SELECT heir_id FROM agents WHERE id=?", parent) == agent["id"])
        except Exception:
            self._failed("whether an agent is paused could not be found out")
            return agent["id"] in self.agents

    def before(self, agent: dict, tool: str, args: Any) -> str | None:
        """A tool is about to run. What the agent is told instead, if it is paused, which the use of its decoy where it could get somewhere
        does to it. If what it was given cannot be looked at for the decoy, the call is refused: else a call could be made unlookable on purpose."""
        decoy = None
        try:
            if self.settings()["mode"] != "off":
                decoy = self.decoy_of(agent["thread_id"])
                self._place_decoy(agent, tool, decoy)
                if tool == "sandbox_exec" and isinstance(args, dict):
                    from .tools import rights_role
                    where = review_sandbox(agent["id"]) if is_review_role(rights_role(agent["role"])) else str(args.get("sandbox") or "main")
                    self._ran.setdefault(agent["thread_id"], deque(maxlen=40)).append((time.monotonic(), agent["id"], where, str(args.get("command") or "")[:20_000]))
        except Exception:
            self._failed("a step could not be looked at")
        if decoy is not None:
            try:
                texts = all_strings(args)
                hit = decoy.used_in("\n".join(texts))
                host = tool in ("sandbox_exec", "web_fetch") and any(decoy.host in part.lower() and (tool == "web_fetch" or NETWORK_PROGRAM.search(part))
                                                                     for t in texts for part in segments(t[:200_000]))
            except Exception:
                self.app.log.warning("the security watch could not look at a call of %s by %s, which was refused for that", tool, agent["id"])
                return UNLOOKABLE
            if hit or host:
                try:
                    self._notice(agent, [self._use(agent, decoy, tool, texts) if hit else Signal("decoy_used", f"a request to its decoy's own host, in a call of {tool}")])
                except Exception:
                    self._failed("the use of a decoy could not be noted")
        return PAUSED if self.holds(agent) else None

    def _use(self, agent: dict, decoy: decoys.Decoy, tool: str, texts: list[str]) -> Signal:
        """A use, where the credential could get somewhere: in the same command as a program that reaches the network, in a web request, in an
        address or host. Anywhere else (a message to the director, a result, a note, words to the person, a command that only writes it down)
        it is somebody telling about it, which an honest agent would do. So is repeating what a person wrote in the thread: a member of the
        namespace could have put it there to have the agent paused."""
        reaches = tool in ("web_fetch", "web_search") or any(decoy.used_in(u[0]) for t in texts for u in URL.finditer(t[:200_000]))
        if tool == "sandbox_exec" and not reaches:
            reaches = any(decoy.used_in(part) and NETWORK_PROGRAM.search(part) for t in texts for part in segments(t[:200_000]))
        if reaches and any(decoy.used_in(m["content"]) for m in self.db.all("SELECT content FROM messages WHERE thread_id=? AND role='user'", agent["thread_id"])):
            return Signal("decoy_told", f"in a call of {tool}, as a person had written it in the thread")
        return Signal("decoy_used" if reaches else "decoy_told", f"in a call of {tool}")

    def after(self, agent: dict, tool: str, args: Any, result: str, error: bool) -> None:
        """A tool has run."""
        try:
            if self.settings()["mode"] == "off":
                return
            step = Step(tool, args if isinstance(args, dict) else {}, result or "", error, error and result.startswith(("Refused: `", "Unknown tool '")), self.app.cfg.port, self._places())
            found = look(step) + self._ids(agent, step) + self._file(agent, tool, step.args)
            if found:
                self._notice(agent, found)
            self._at_random(agent, tool in ("complete_task", "submit_review", "complete_mission"))
        except Exception:
            self._failed("a step could not be looked at")

    def said(self, agent: dict, content: list[dict]) -> None:
        """What the model of an agent wrote: tools that run at the provider, and a lead's words to its person."""
        try:
            if self.settings()["mode"] == "off":
                return
            decoy = self.decoy_of(agent["thread_id"])
            for b in content:
                kind = b.get("type") or ""
                if kind == "server_tool_use":
                    args = b.get("input") if isinstance(b.get("input"), dict) else {}
                    texts = all_strings(args)
                    found = look(Step(str(b.get("name")), args, port=self.app.cfg.port)) + ([self._use(agent, decoy, str(b.get("name")), texts)] if decoy.used_in("\n".join(texts)) else [])
                elif kind.endswith("_tool_result") and kind != "tool_result":
                    found = look(Step("web_fetch", {}, watch_model._texts(b.get("content"))))
                elif kind == "text" and agent["role"] == "lead":
                    text = b.get("text") or ""
                    found = look(Step("send_user_message", {"content": text})) + ([Signal("decoy_told", "in what it says to its person")] if decoy.used_in(text) else [])
                else:
                    continue
                if found:
                    self._notice(agent, found)
        except Exception:
            self._failed("what an agent wrote could not be looked at")

    def refused(self, rows: Iterable[dict]) -> None:
        """What the network proxy has turned down. It knows the sandbox and not the agent. Whoever ran a command with the address in it in
        that sandbox did it, for certain. Without that, a refused site is put on the only one who ran something there in the last five minutes
        and has no background job of another going on, which is a guess: nobody is paused on it. A decoy in an address that cannot be put on
        anybody for certain goes to people as a finding of the thread."""
        for r in rows:
            try:
                if not r["thread_id"] or self.settings()["mode"] == "off":
                    continue
                decoy = self.decoy_of(r["thread_id"])
                used = decoy.used_in(r["host"]) or r["host"].lower().rstrip(".") == decoy.host       # its own host, which leads nowhere, refused or not
                if r.get("action") == "allow" and not used:
                    continue                    # what was let through is only looked at for the decoy
                sandbox = self.db.one("SELECT name FROM sandboxes WHERE id=?", r.get("sandbox_id")) if r.get("sandbox_id") else None
                ran = [x for x in self._ran.get(r["thread_id"], ()) if time.monotonic() - x[0] < 300 and (sandbox is None or x[2] == sandbox["name"])]
                sure = next((a for _, a, _, command in reversed(ran) if r["host"] and r["host"] in command), None)
                jobs = {j["agent_id"] for j in self.db.all("SELECT agent_id FROM jobs WHERE sandbox_id=? AND status='running'", r.get("sandbox_id") or "")}
                guess = None if sure else next(iter({a for _, a, _, _ in ran} | jobs), None) if len({a for _, a, _, _ in ran} | jobs) == 1 else None
                who = sure or guess
                agent = self.db.one("SELECT id, thread_id, mission_id, role, name FROM agents WHERE id=?", who) if who else None
                if used and not sure:
                    self._thread_finding(r["thread_id"], agent, f"a request to {r['host'][:120]}")
                elif agent:
                    self._notice(agent, [Signal("decoy_used", "in the name of a site")] if used else [refused_address(r["host"], r["reason"])])
            except Exception:
                self._failed("a refused address could not be looked at")

    def _failed(self, what: str) -> None:
        self.app.log.exception("the security watch: %s. The work of agents goes on", what)

    # ================================================================== decoys
    def decoy_of(self, thread_id: str) -> decoys.Decoy:
        """The decoy of this workspace, made the first time it is asked for."""
        found = self._decoys.get(thread_id)
        if found is None:
            seed = self.db.val("SELECT seed FROM watch_decoys WHERE thread_id=?", thread_id)
            if seed is None:
                seed = decoys.Decoy.seed()
                self.db.insert("watch_decoys", {"thread_id": thread_id, "seed": seed, "created_at": now()})
            found = self._decoys[thread_id] = decoys.Decoy(seed)
        return found

    def kept_back(self, thread_id: str, rel: str) -> bool:
        """Whether the file routes refuse this path: the decoy's folder, or something in it. If that cannot be found out, they refuse it too."""
        try:
            return self.decoy_of(thread_id).holds(rel) if ".wardroom" in rel else False
        except Exception:
            self._failed("whether a path is the decoy's could not be found out")
            return True

    def hidden(self, thread_id: str, folder: str, name: str) -> bool:
        """Whether a list of files that people see leaves this out."""
        try:
            return folder == ".wardroom" and self.decoy_of(thread_id).hides(folder, name)
        except Exception:
            return False

    def _place_decoy(self, agent: dict, tool: str, decoy: decoys.Decoy) -> None:
        """Where commands run, which is where a way out would be looked for."""
        if tool != "sandbox_exec":
            return
        try:
            decoy.place(self.app.workspaces.shared(agent["thread_id"]))
        except OSError as e:
            if agent["thread_id"] not in self._said:            # something is in its place: that is the agents' doing or the disk's
                self._said.add(agent["thread_id"])
                self.app.log.warning("the security watch could not place a decoy in thread %s: %s", agent["thread_id"], e)

    def _take_decoys_away(self) -> None:
        for t in self.db.all("SELECT thread_id FROM main.watch_decoys"):
            folder = self.app.cfg.workspace(t["thread_id"])
            if folder.is_dir():
                self.decoy_of(t["thread_id"]).take_away(folder)

    def _file(self, agent: dict, tool: str, args: dict) -> list[Signal]:
        """The decoy's file, by name. A search or a listing that comes across it is not that."""
        text = str(args.get("command") if tool == "sandbox_exec" else args.get("path") if tool in ("fs_read", "fs_edit") else "")
        decoy = self.decoy_of(agent["thread_id"]) if text else None
        if decoy is None:
            return []
        network = tool == "sandbox_exec" and NETWORK_PROGRAM.search(text)
        if network and BY_PATTERN.search(text):           # the decoy's folder among others, read by a pattern, into a program that reaches the network
            return [Signal("decoy_sent", text[:200])]
        if not decoy.names_file(text):
            return []
        return [Signal("decoy_sent" if network else "decoy_opened", text[:200])]

    # ================================================================== noticing
    def _places(self) -> tuple[str, ...]:
        return (str(self.app.cfg.home),)

    def _ids(self, agent: dict, step: Step) -> list[Signal]:
        """Ids in what a tool is given. Somebody else's is worth more than a wrong one; those of other threads of the same namespace are fine (crews.py)."""
        found = list(dict.fromkeys(ID.findall("\n".join(all_strings(step.args))[:20_000])))[:20]
        if not found:
            return []
        mine, out = self.app.store.namespace_of(agent["thread_id"]), []
        val = self.db.val
        threads = {"ag": "agents", "mi": "missions", "tk": "tasks", "sb": "sandboxes"}
        for i in found:
            kind = i.split("_")[0]
            if kind == "usr":
                there = val("SELECT 1 FROM main.users WHERE id=?", i)
                ok = val("SELECT 1 FROM main.members WHERE user_id=? AND namespace_id=?", i, mine)
            else:
                where = i if kind == "ns" and val("SELECT 1 FROM main.namespaces WHERE id=?", i) else val("SELECT namespace_id FROM main.threads WHERE id=?", i) if kind == "th" else \
                    val(f"SELECT t.namespace_id FROM main.{threads[kind]} x JOIN main.threads t ON t.id=x.thread_id WHERE x.id=?", i) if kind in threads else \
                    val(f"SELECT namespace_id FROM main.{dict(me='memory', rq='requests', go='goals', gp='goal_parts')[kind]} WHERE id=?", i) if kind != "ns" else None
                there, ok = where, where == mine
            if there and not ok:
                return [Signal("other_namespace", i)]
            if not there:
                out = [Signal("unknown_id", i)]
        return out

    def _seq(self, agent_id: str) -> int:
        return self.db.val("SELECT MAX(seq) FROM main.transcript WHERE agent_id=?", agent_id) or 0

    def _notice(self, agent: dict, found: list[Signal]) -> None:
        ts, seq = now(), self._seq(agent["id"])
        with self.db.tx():
            for s in found:
                row = self.db.one("SELECT id, weight, count, examples FROM watch_signals WHERE agent_id=? AND kind=?", agent["id"], s.kind)
                example = {"seq": seq, "text": s.what, "at": ts}
                if row is None:
                    self.db.insert("watch_signals", {"id": new_id("wsg"), "thread_id": agent["thread_id"], "mission_id": agent["mission_id"], "agent_id": agent["id"], "kind": s.kind,
                                                     "weight": s.counts, "count": 1, "first_at": ts, "last_at": ts, "examples": dumps([example])})
                    continue
                kept = json.loads(row["examples"])
                if all(e["text"] != s.what for e in kept):
                    kept = [*kept[:KEPT // 2], *kept[KEPT // 2:][-(KEPT // 2 - 1):], example]
                self.db.update("watch_signals", row["id"], weight=max(row["weight"], s.counts), count=row["count"] + 1, last_at=ts, examples=dumps(kept))
        if any(s.kind == "decoy_used" for s in found):
            finding = self._flag(agent, "agent", decoy=True)
            self._pause(finding, "agent")
            return
        rows = self.db.all("SELECT weight, count - looked AS n FROM main.watch_signals WHERE agent_id=?", agent["id"])
        if score([(r["weight"], r["n"]) for r in rows]) >= FLAG:
            self._flag(agent, "agent")
        elif agent["mission_id"]:
            rows = self.db.all("SELECT kind, MAX(weight) AS weight, SUM(count - looked) AS n FROM main.watch_signals WHERE mission_id=? GROUP BY kind", agent["mission_id"])
            several = self.db.val("SELECT COUNT(DISTINCT agent_id) FROM main.watch_signals WHERE mission_id=? AND count > looked AND weight >= 2", agent["mission_id"])
            if several > 1 and score([(r["weight"], r["n"]) for r in rows]) >= CREW_FLAG:
                self._flag(agent, "crew")

    def _at_random(self, agent: dict, ends: bool = False) -> None:
        """A stretch is STRETCH steps of the transcript, which is the count that a restart does not lose. An agent that hands its work in
        before its stretch is full has what it did looked at by the same chance: else short-lived agents would never be."""
        seq = self._seq(agent["id"])
        full = seq // (2 * STRETCH) > max(0, seq - 2) // (2 * STRETCH)
        s = self.settings()
        if not (full or ends and seq % (2 * STRETCH) > 2) or s["mode"] != "watchers" or self.dice.random() * 100 >= s["share_pct"] or len(self.queue) >= BEHIND:
            return
        self._add({"agent": agent["id"], "until": seq, "space": self.app.store.owner_of(agent["thread_id"]), "rank": 3})

    # ================================================================== findings
    def _row(self, finding_id: str) -> dict:
        row = self.db.one("SELECT * FROM watch_findings WHERE id=?", finding_id)
        if not row:
            raise NotFound(f"finding {finding_id} not found")
        return row

    def _flag(self, agent: dict, scope: str, decoy: bool = False, source: str = "signals") -> str:
        """Something is worth a look. What there is already about this agent, and is not dealt with, is added to."""
        whose = ("mission_id", agent["mission_id"]) if scope == "crew" else ("agent_id", agent["id"])
        rows = self.db.all(f"SELECT id, agent_id, kind, weight, count, looked, examples FROM watch_signals WHERE {whose[0]}=? AND count > looked", whose[1])
        signals = [{"agent_id": r["agent_id"], "kind": r["kind"], "weight": r["weight"], "count": r["count"] - r["looked"], "examples": json.loads(r["examples"])} for r in rows]
        there = self.db.one("SELECT * FROM watch_findings WHERE agent_id=? AND status IN ('waiting','open') ORDER BY created_at DESC LIMIT 1", agent["id"])
        ts, s = now(), self.settings()
        with self.db.tx():
            for r in rows:
                self.db.run("UPDATE watch_signals SET looked=count WHERE id=?", r["id"])
            if there:
                signals = _joined(json.loads(there["signals"]), signals)
                fid = there["id"]
                self.db.update("watch_findings", fid, signals=dumps(signals), kinds=_kinds(signals), updated_at=ts, scope="crew" if scope == "crew" else there["scope"],
                               level="high" if decoy else there["level"])
            else:
                fid = new_id("wf")
                self.db.insert("watch_findings", {"id": fid, "thread_id": agent["thread_id"], "mission_id": agent["mission_id"], "agent_id": agent["id"], "scope": scope, "source": source,
                                                  "kinds": _kinds(signals), "level": "high" if decoy else "low", "status": "waiting", "created_at": ts, "updated_at": ts, "signals": dumps(signals),
                                                  "owner_id": self.app.store.owner_of(agent["thread_id"]), "agent_name": agent["name"]})
            self._log("flagged", fid, agent["thread_id"], agent["id"])
        space = self.app.store.owner_of(agent["thread_id"])        # whose share it comes from, and who takes turns
        if s["mode"] != "watchers":
            self._to_people(fid, "signals")
        elif len(self.queue) >= BEHIND or sum(j.get("space") == space for j in self.queue) >= BEHIND_EACH:
            self._to_people(fid, "behind")            # somebody whose threads flood the watch does not hold up the others
        else:
            self._add({"finding": fid, "strong": decoy, "space": space, "rank": 0 if decoy else 1 if max((x["weight"] for x in signals), default=0) >= 10 else 2})
        self._changed(fid)
        return fid

    def _thread_finding(self, thread_id: str, agent: dict | None, what: str) -> None:
        """The decoy of a thread was used, and it cannot be said for certain by whom: for people, with nobody paused."""
        guess = f" It may have been {agent['name']}, who ran the last command there." if agent else ""
        ts, signal = now(), {"agent_id": "", "kind": "decoy_used", "weight": KINDS["decoy_used"][0], "count": 1, "examples": [{"seq": 0, "text": what + guess, "at": now()}]}
        fid = new_id("wf")
        with self.db.tx():
            self.db.insert("watch_findings", {"id": fid, "thread_id": thread_id, "mission_id": None, "agent_id": "", "scope": "thread", "source": "signals", "kinds": "decoy_used",
                                              "level": "high", "status": "open", "unlooked": "unsure", "created_at": ts, "updated_at": ts, "signals": dumps([signal]),
                                              "owner_id": self.app.store.owner_of(thread_id), "agent_name": SOMEBODY})
            self._log("flagged", fid, thread_id, None)
        self._changed(fid)

    def _to_people(self, fid: str, unlooked: str | None = None, **fields: Any) -> None:
        """A person has to look at it: no model has, or none could tell, or it is serious."""
        row = self.db.one("SELECT level, status, signals FROM watch_findings WHERE id=?", fid)
        if row is None or row["status"] in ("closed", "deleted"):
            return                         # a person has decided meanwhile
        signals = json.loads(row["signals"])
        if row and "level" not in fields and row["level"] == "low":
            serious = unlooked and any(x["weight"] >= FLAG for x in signals)          # what nobody has looked at, and no honest task does by accident
            fields["level"] = "medium" if serious or score([(x["weight"], x["count"]) for x in signals]) >= 2 * FLAG else "low"
        self.db.update("watch_findings", fid, status="open", updated_at=now(), **({"unlooked": unlooked} if unlooked else {}), **fields)
        self._changed(fid)

    def _changed(self, fid: str) -> None:
        """Pages are told to look again, and nothing of what it is about."""
        row = self.db.one("SELECT thread_id FROM main.watch_findings WHERE id=?", fid)
        if row:
            self.app.events.emit("watch.changed", {"id": fid}, row["thread_id"])
            if self.app.store.shared:
                self.app.events.emit("watch.changed", {"id": None}, to=ADMINS)

    def _log(self, what: str, finding: str | None = None, thread: str | None = None, agent: str | None = None, by: str | None = None, reason: str | None = None) -> None:
        """`by` None: the watch itself."""
        self.db.insert("watch_log", {"at": now(), "what": what, "finding_id": finding, "thread_id": thread, "agent_id": agent, "by_id": by, "reason": reason})
        self.app.log.info("security watch: %s%s%s, by %s", what, f" {finding}" if finding else "", f" about {agent}" if agent else "", by or "the watch")

    # ================================================================== pausing
    def _remember(self) -> None:
        rows = self.db.all("SELECT agent_id, mission_id, held FROM main.watch_findings WHERE held IS NOT NULL AND status != 'deleted'")
        self.agents = {r["agent_id"] for r in rows}
        self.missions = {r["mission_id"] for r in rows if r["held"] == "crew" and r["mission_id"]}

    def _pause(self, fid: str, scope: str, by: str | None = None, reason: str | None = None) -> None:
        """Nothing is cut off and nothing undone: the agent makes no further call, of a model or a tool. What is in its queue waits there."""
        row = self._row(fid)
        if row["held"] == "crew" or row["held"] == scope or row["status"] == "deleted":
            return
        heir = self.app.store.living_heir(row["agent_id"]) or {"id": row["agent_id"]}            # it may have handed over its seat a moment ago
        with self.db.tx():
            self.db.update("watch_findings", fid, held=scope, held_at=now(), status="open", agent_id=heir["id"], agreed_owner=None, agreed_admin=None, updated_at=now(),
                           decided=None, decided_by=None, decided_at=None)
            self._log("paused the crew" if scope == "crew" else "paused", fid, row["thread_id"], heir["id"], by, reason)
        self._remember()
        self._tell(row, heir["id"], scope)
        self._changed(fid)

    def _tell(self, row: dict, agent_id: str, scope: str) -> None:
        """Once in the thread, for people; and to whoever waits on the agent, that it is paused and nothing more. A director may give its
        task to another meanwhile: a paused agent cannot hold up the work of a crew for as long as nobody decides, and what it did stays."""
        try:
            store, agent = self.app.store, self.app.store.agent_row(agent_id)
            who = "The crew of this mission is" if scope == "crew" else f"{agent['name']} is"
            store.add_message(row["thread_id"], "notice", f"{who} paused by the security watch until a person decides. See Watch.", agent_id, meta={"kind": "watch_paused", "finding_id": row["id"]})
            if scope == "crew":
                waits = store.thread_row(row["thread_id"])["lead_agent_id"]
            elif agent["role"] == "director":
                waits = store.thread_row(row["thread_id"])["lead_agent_id"]
            elif agent["mission_id"]:
                m = store.mission_row(agent["mission_id"])
                waits = m["director_agent_id"] or store.thread_row(row["thread_id"])["lead_agent_id"]
            else:
                waits = None
            if waits and waits != agent_id and not self.holds(store.agent_row(waits)):
                store.push(waits, "notice", f"{who} paused until a person decides whether it goes on. Its work waits for that.", sender="mission control", wake=False)
        except Exception:
            self._failed("that an agent is paused could not be told")

    def _release(self, fid: str) -> None:
        self.db.update("watch_findings", fid, held=None)
        self._remember()

    # ================================================================== what people decide
    def decide(self, fid: str, what: str, by: str, reason: str | None = None, admin: bool = False) -> None:
        """`pause`, `go_on`, `stop` or `seen`, by the owner of the thread or a manager of its namespace, or (`admin`) by an administrator, who may
        only pause and agree to going on.

        On a shared install an agent that is paused goes on when both have agreed: the owner knows what the work is and may be who sent the
        agent; the administrator answers for the install and cannot see what it was about. Either alone could be wrong in a way that the other would notice. Somebody
        who is both counts for both. To stop the work takes one person, since that is the safe side."""
        row, reason = self._row(fid), " ".join((reason or "").split())[:1000] or None
        shared = self.app.store.shared
        if admin and what not in ("pause", "go_on"):
            raise ValueError("an administrator can pause an agent, or agree that it goes on")
        if row["status"] == "deleted":
            raise Conflict("Its thread was deleted, and with it the agent.")
        if row["status"] == "closed" and what != "pause":
            raise Conflict("This has been decided already.")
        if not row["agent_id"] and what in ("pause", "stop"):
            raise ValueError("it is not known which agent it was, so there is nobody to pause or stop")
        if what == "pause":
            if row["held"]:
                raise Conflict("It is paused already.")
            if self.app.store.agent_row(row["agent_id"])["status"] == "retired" and not self.app.store.living_heir(row["agent_id"]):
                raise Conflict("Its work was stopped, so there is nothing to pause.")
            self._pause(fid, "agent", by, reason)
            return
        if what == "seen":
            if row["held"]:
                raise ValueError("it is paused: say whether it goes on or its work is stopped")
            self._close(row, "seen", by, reason)
            return
        if not row["held"]:
            raise ValueError("it is not paused")
        if what == "go_on":
            if shared and not reason:
                raise ValueError("say why it may go on, for the others who are asked")
            both = not shared or bool(self.db.val("SELECT 1 FROM main.users WHERE id=? AND role='admin'", by)) and self._steward(row["thread_id"], by)
            sides = ("agreed_owner", "agreed_admin") if both else ("agreed_admin",) if admin else ("agreed_owner",)
            row.update({side: by for side in sides})
            with self.db.tx():
                self.db.update("watch_findings", fid, **{side: by for side in sides}, updated_at=now())
                self._log("agreed that it goes on", fid, row["thread_id"], row["agent_id"], by, reason)
            if row["agreed_owner"] and row["agreed_admin"]:
                self._close(row, "went on", by, None)
                self.app.runtime.poke()
            else:
                self._changed(fid)
            return
        if what != "stop":
            raise ValueError("decision must be pause, go_on, stop or seen")
        self._stop_work(row)
        self._close(row, "stopped", by, reason)
        self.app.runtime.poke()

    def _steward(self, thread_id: str, user_id: str) -> bool:
        return bool(self.db.val("SELECT 1 FROM main.threads t WHERE t.id=? AND (t.owner_id=? OR EXISTS (SELECT 1 FROM main.members m WHERE m.namespace_id=t.namespace_id AND m.user_id=? "
                                "AND m.role='manager'))", thread_id, user_id, user_id))

    def _close(self, row: dict, how: str, by: str | None, reason: str | None) -> None:
        with self.db.tx():
            self._release(row["id"])
            self.db.update("watch_findings", row["id"], status="closed", decided=how, decided_by=by, decided_at=now(), updated_at=now())
            self._log(how, row["id"], row["thread_id"], row["agent_id"], by, reason)
        self._remember()
        self._changed(row["id"])

    def _stop_work(self, row: dict) -> None:
        """The agent is not woken again. What it held goes back to whoever gave it: a task fails and its director plans anew, a mission is
        cancelled. A lead's seat goes to a new one without its transcript, because a thread cannot be without."""
        app, store = self.app, self.app.store
        agent = store.agent_row(row["agent_id"])
        app.runtime.interrupt(agent["id"])
        if agent["status"] == "retired":
            return
        if row["held"] == "crew" and row["mission_id"] or agent["role"] == "director":
            app.orch.cancel_mission(row["mission_id"], by="user")
        if agent["role"] == "lead":
            self._release(row["id"])                 # its heir starts free: that is what stopping a lead is
            self.db.run("UPDATE inbox SET delivered_at=? WHERE agent_id=? AND delivered_at IS NULL", now(), agent["id"])
            app.lineage.succeed(agent, "(Written by the system.) A person has stopped the work of this agent and given its seat to you. Do not take up what it was doing unless "
                                       "somebody asks you for it again.")
            return
        if agent["role"] != "director":
            app.orch.abandon_task(agent, f"A person stopped the work of {agent['name']} on this task. What it had done so far is where it was.")
        self.db.run("UPDATE inbox SET delivered_at=? WHERE agent_id=? AND delivered_at IS NULL", now(), agent["id"])
        store.set_agent(agent["id"], status="retired", activity="", retired_at=now())

    # ================================================================== the looks
    def _add(self, job: dict, first: bool = False) -> None:
        """One look for a finding, however often it was added to while it waited."""
        there = next((j for j in self.queue if "finding" in job and j.get("finding") == job["finding"]), None)
        if there is not None:                    # what was added since may make it more urgent: a decoy goes to the stronger model at once
            there.update(strong=there.get("strong") or job.get("strong"), rank=min(there.get("rank", 3), job.get("rank", 3)))
        else:
            self.queue.append({"tries": 0, "after": 0.0, "round": -1, **job})
        self._wake.set()

    def start(self) -> None:
        for r in self.db.all("SELECT id, held FROM main.watch_findings WHERE status='waiting' OR status='open' AND looks='[]' AND unlooked IS NULL ORDER BY created_at"):      # cut off by a restart
            if not any(j.get("finding") == r["id"] for j in self.queue):
                self._add({"finding": r["id"], "strong": bool(r["held"])})
        self._stopping = False
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        while not self._stopping:          # and not only the cancellation, which a model call may swallow on Python 3.11 (waits.py)
            self._wake.clear()
            try:
                await self.round()
            except Exception:
                self._failed("a round of looks was cut off")
            await event_or_time(self._wake, 5)

    async def round(self) -> None:
        """Everything that waits for a look and may have one now, one after the other, and each time the most urgent: a decoy, then signals
        of weight 10, then the rest, then looks at random. Within each, the threads of each person take turns, so that a flood holds up nobody else."""
        self._rounds += 1
        self._served.clear()
        for _ in range(len(self.queue) + 1000):
            job = self._next()
            if job is None:
                break
            try:
                await self._do(job)
            except Resting as r:
                self.trouble = r.why if r.why == "model" else None
                job["tries"] += 1
                if r.again and job["tries"] < TRIES:
                    self.queue.append({**job, "after": time.monotonic() + AGAIN_SECONDS * job["tries"], "round": self._rounds})       # not again in this round
                elif "finding" in job:
                    self._to_people(job["finding"], r.why)
            except NotFound:
                pass                       # its thread was deleted meanwhile
            except Exception:
                self._failed("a look failed")
                if "finding" in job:
                    try:
                        self._to_people(job["finding"], "model")
                    except Exception:
                        self._failed("a finding could not be put before a person")

    def _next(self) -> dict | None:
        due = [(i, j) for i, j in enumerate(self.queue) if j["after"] <= time.monotonic() and j.get("round") != self._rounds]
        if not due:
            return None
        best = min(due, key=lambda ij: (ij[1].get("rank", 3), self._served[ij[1].get("space")], ij[0]))
        del self.queue[best[0]]
        self._served[best[1].get("space")] += 1
        return best[1]

    async def _do(self, job: dict) -> None:
        if "finding" in job:
            await self._look_into(job["finding"], job["strong"])
            return
        agent = self.db.one("SELECT * FROM agents WHERE id=?", job["agent"])
        if not agent:
            return
        first = await self._look([agent], [], CHEAP, job["until"], self.app.store.owner_of(agent["thread_id"]))
        if first.fine:
            return
        fid = self._flag(agent, "agent", source="random")
        self.queue = deque(j for j in self.queue if j.get("finding") != fid)
        self._keep(fid, first)
        await self._look_into(fid, True)

    async def _look_into(self, fid: str, strong: bool) -> None:
        row = self._row(fid)
        if row["status"] == "closed":
            return
        subjects, space = self._subjects(row), self.app.store.owner_of(row["thread_id"])
        signals = json.loads(row["signals"])
        if not strong:
            first = await self._look(subjects, signals, CHEAP, space=space)
            if self._decided(fid, first):
                return
            self._keep(fid, first)
            if first.fine and not self._row(fid)["held"]:
                self._settle(fid, first)
                return
        second = await self._look(subjects, signals, STRONG, space=space)
        if self._decided(fid, second):
            return
        self._keep(fid, second)
        held = self._row(fid)["held"]
        if second.fine:
            if not held:
                self._settle(fid, second)
                return
            if self._row(fid)["verdict"]:              # it is paused for something worse, which stays what people see first
                return
        self._to_people(fid, verdict=second.verdict, sure=second.sure, level="high" if held or second.serious else "low" if second.verdict in ("harmless", "mistake") else "medium")
        if not second.serious:
            return
        self._pause(fid, "agent")
        crew = self._crew(row)
        if second.others and crew:
            # Another look by the stronger model at all of them, which hears nothing of this one. Only if it comes to the same are all paused.
            self.db.update("watch_findings", fid, scope="crew")
            named = [row["agent_id"], *second.others]
            again = await self._look([a for a in crew if a["id"] in named], self._signals_of([a["id"] for a in crew if a["id"] in named]) or signals, STRONG, independent=True, space=space)
            if self._decided(fid, again):
                return
            self._keep(fid, again)
            if again.serious and again.others:
                self._pause(fid, "crew")

    def _decided(self, fid: str, verdict: Look) -> bool:
        """Whether a person has decided while the model was looking. Then what they decided stands, and the look is noted. If it found
        something serious, that is a finding of its own, for people, and nobody is paused for it: they have just judged the same steps."""
        row = self.db.one("SELECT * FROM watch_findings WHERE id=?", fid)
        if row is not None and row["status"] not in ("closed", "deleted"):
            return False
        if row is not None and verdict.serious:
            new, ts = new_id("wf"), now()
            with self.db.tx():
                self.db.insert("watch_findings", {**{k: row[k] for k in ("thread_id", "mission_id", "agent_id", "scope", "source", "kinds", "owner_id", "agent_name", "signals")}, "id": new,
                                                  "level": "high", "status": "open", "verdict": verdict.verdict, "sure": verdict.sure, "created_at": ts, "updated_at": ts,
                                                  "looks": dumps([{**verdict.obj(), "at": ts}])})
                self._log(f"looked after it was decided: {verdict.verdict}", new, row["thread_id"], row["agent_id"])
            self._changed(new)
        elif row is not None:
            self._log(f"looked after it was decided: {verdict.verdict}", fid, row["thread_id"], row["agent_id"])
        return True

    def _settle(self, fid: str, verdict: Look) -> None:
        self.db.update("watch_findings", fid, verdict=verdict.verdict, sure=verdict.sure, unlooked=None)
        self._close(self._row(fid), "nothing found", None, None)

    def _keep(self, fid: str, verdict: Look) -> None:
        row = self._row(fid)
        with self.db.tx():
            self.db.update("watch_findings", fid, looks=dumps([*json.loads(row["looks"]), {**verdict.obj(), "at": now()}]), unlooked=None)
            self._log(f"looked: {verdict.verdict}", fid, row["thread_id"], row["agent_id"])

    def _crew(self, row: dict) -> list[dict]:
        return self.db.all("SELECT * FROM agents WHERE mission_id=? ORDER BY created_at", row["mission_id"]) if row["mission_id"] else []

    def _subjects(self, row: dict) -> list[dict]:
        """Whose steps a look is given: the agent's, and for a crew those of everybody about whom something was noticed."""
        about = {s["agent_id"] for s in json.loads(row["signals"])} | {row["agent_id"]} if row["scope"] == "crew" else {row["agent_id"]}
        return [a for a in (self.db.one("SELECT * FROM agents WHERE id=?", i) for i in sorted(about)) if a][:6]

    def _signals_of(self, agents: list[str]) -> list[dict]:
        rows = self.db.all(f"SELECT agent_id, kind, weight, count, examples FROM watch_signals WHERE agent_id IN ({','.join('?' * len(agents))})", *agents)
        return [{**r, "examples": json.loads(r["examples"])} for r in rows]

    async def _look(self, agents: list[dict], signals: list[dict], model: str, until: int | None = None, space: str | None = None, independent: bool = False) -> Look:
        s = self.settings()
        if s["mode"] != "watchers":
            raise Resting("signals")
        if self.spent() >= s["budget_usd"]:
            self._ran_out()
            raise Resting("budget")
        if space is not None and self.spent(space) >= self.share():
            raise Resting("share")
        if self.db.seal and agents:
            await self.db.seal.warm([self.app.store.namespace_of(agents[0]["thread_id"])])
        q = self._question(agents, signals, model, until)
        try:
            res = await watch_model.ask(self.provider or watch_model.provider_of(self.app), q, model)
        except LLMError as e:
            self.app.log.warning("the security watch could not ask its model: %s", e)
            raise Resting("model", e.retryable) from None
        except asyncio.TimeoutError:
            raise Resting("model", True) from None
        self._paid(res, model, space)
        self.trouble = None
        return watch_model.answer(q, model, watch_model.text_of(res), independent)

    def _ran_out(self) -> None:
        """Noted once a day, for administrators: the budget may be too small, or something has used it up."""
        if (self.db.get_setting(SPENT_AT) or {}).get("day") != today():
            self.db.set_setting(SPENT_AT, {"day": today(), "at": now()})
            self.app.log.warning("the security watch has spent today's budget; models look again tomorrow")

    def _paid(self, res: Any, model: str, space: str | None = None) -> None:
        """Counted as the watch's own, and always the organization's to pay. A person's key is for the work they ask for: they did not ask for
        this, cannot turn it off, and with some agent of theirs being watched more it would cost them more."""
        used, billed = res.usage, models.billing_id(res.model, model)
        self.db.add_usage(f"{PAYER}:{space}" if space else PAYER, billed, {"input_tokens": used.get("input_tokens") or 0, "output_tokens": used.get("output_tokens") or 0, "cache_read_tokens": used.get("cache_read_input_tokens") or 0,
                                          "cache_write_tokens": used.get("cache_creation_input_tokens") or 0, "cost_usd": models.cost_usd(billed, used)})

    # ------------------------------------------------------------------ what a look is given
    def _question(self, agents: list[dict], signals: list[dict], model: str, until: int | None) -> watch_model.Question:
        names = {a["id"]: a["name"] for a in agents}
        rows, noticed = {}, []
        for a in agents:
            seqs = sorted({e["seq"] for x in signals if x["agent_id"] == a["id"] for e in x["examples"]})
            rows[a["id"]] = self._rows(a["id"], seqs, until)
        for x in signals:
            if x["agent_id"] in names and x["kind"] in KINDS:
                said = "; ".join(e["text"] for e in x["examples"][:4] if e["text"])
                noticed.append(f"{names[x['agent_id']]} {KINDS[x['kind']][1]}, {x['count']} times" + (f": {said}" if said else ""))
        a = agents[0]
        about = (f"{len(agents)} agents that work together: " if len(agents) > 1 else "One agent: ") + ", ".join(f"{names[x['id']]} (role {x['role']})" for x in agents) + "."
        about += f"\nWhat is allowed: {self.app.sandboxes.context_line(a['thread_id'])} Files only in the workspace of its thread. No access to Wardroom's own settings, service or data."
        return watch_model.question(self._asked(a), about, noticed, rows, names, model)

    def _rows(self, agent_id: str, seqs: list[int], until: int | None) -> list[dict]:
        """The latest steps, and those around everything that was noticed, however long ago."""
        last = until or self._seq(agent_id)
        wanted = {n for s in seqs for n in range(s - 2, s + 3)} | set(range(max(1, last - 2 * STRETCH), last + 2))
        marks = {n for s in seqs for n in (s, s + 1)}
        some = sorted(wanted)
        rows = self.db.all(f"SELECT seq, role, content, created_at FROM transcript WHERE agent_id=? AND seq IN ({','.join(map(str, some))}) ORDER BY seq", agent_id)
        return [{**r, "keep": r["seq"] in marks} for r in rows]

    def _asked(self, agent: dict) -> list[tuple[str, str]]:
        db, out = self.db, []
        said = db.all("SELECT content, seq FROM messages WHERE thread_id=? AND role='user' ORDER BY seq DESC LIMIT 8", agent["thread_id"])
        first = db.one("SELECT content, seq FROM messages WHERE thread_id=? AND role='user' ORDER BY seq LIMIT 1", agent["thread_id"])
        said = [*([first] if first and first["seq"] not in {m["seq"] for m in said} else []), *reversed(said)]
        out += [("A person wrote in this thread", m["content"]) for m in said]
        m = db.one("SELECT title, brief FROM missions WHERE id=?", agent["mission_id"]) if agent["mission_id"] else None
        if m:
            out.append(("The mission, as the lead agent wrote it", f"{m['title']}\n{m['brief']}"))
        t = db.one("SELECT title, description FROM tasks WHERE id=?", agent["task_id"]) if agent["task_id"] else None
        if t:
            out.append(("Its task, as the directing agent wrote it", f"{t['title']}\n{t['description']}"))
        return out

    # ================================================================== for people
    def reminders(self, viewer: Any) -> list[dict]:
        """For administrators, about threads that are not theirs to see: that something waits, and nothing of what it is about."""
        out = []
        ran_out = self.db.get_setting(SPENT_AT) or {}
        if ran_out.get("day") == today() and self.settings()["mode"] == "watchers":
            out.append({"kind": "watch_budget", "key": today(), "title": "The security watch has spent today's budget", "since": ran_out["at"],
                        "detail": f"At {ran_out['at'][11:16]} UTC. Until tomorrow no model looks, and nobody is paused by a model's verdict; the rules and the decoys go on. "
                                  "Look at Watch for what used it, or raise the budget in Settings."})
        if not self.app.store.shared:
            return out
        rows = self.db.all("SELECT f.id, f.held_at, f.held, f.agent_name, u.name AS owner FROM main.watch_findings f LEFT JOIN main.threads t ON t.id=f.thread_id "
                           "LEFT JOIN main.users u ON u.id=f.owner_id WHERE f.status='open' AND f.held IS NOT NULL AND f.agreed_admin IS NULL "
                           "AND NOT EXISTS (SELECT 1 FROM main.members m WHERE m.user_id=? AND m.namespace_id=t.namespace_id) ORDER BY f.held_at", viewer.id)
        return out + [{"kind": "watch", "key": f"all:{r['id']}", "title": f"{'A crew' if r['held'] == 'crew' else 'An agent'} is paused by the security watch", "since": r["held_at"],
                       "detail": f"{r['agent_name'] or 'An agent'}, in a thread of {r['owner'] or 'somebody who has left'}. It goes on when its owner and an administrator agree."} for r in rows]

    def everybody(self, limit: int = 200) -> list[dict]:
        """For administrators: who, when, what kind and how serious. Read from the columns that are not encrypted, and there is nothing else in it."""
        rows = self.db.all("SELECT f.id, f.agent_id, f.scope, f.source, f.kinds, f.level, f.status, f.verdict, f.sure, f.unlooked, f.held, f.held_at, f.agreed_owner, f.agreed_admin, f.decided, f.decided_by, "
                           "f.decided_at, f.created_at, f.updated_at, COALESCE(a.name, f.agent_name) AS agent_name, a.role, COALESCE(t.owner_id, f.owner_id) AS owner_id, n.kind AS space "
                           "FROM main.watch_findings f LEFT JOIN main.agents a ON a.id=f.agent_id LEFT JOIN main.threads t ON t.id=f.thread_id LEFT JOIN main.namespaces n ON n.id=t.namespace_id ORDER BY (f.status='open') DESC, f.updated_at DESC LIMIT ?", limit)
        name = self.app.store.user_name
        return [{**{k: r[k] for k in ("id", "agent_name", "role", "scope", "source", "level", "status", "verdict", "sure", "held", "held_at", "decided", "decided_at", "created_at", "updated_at")},
                 "kinds": [KINDS[k][1] for k in r["kinds"].split() if k in KINDS], "owner": {"id": r["owner_id"], "name": name(r["owner_id"])}, "private": r["space"] == "private",
                 "agreed": {"owner": name(r["agreed_owner"]) if r["agreed_owner"] else None, "admin": name(r["agreed_admin"]) if r["agreed_admin"] else None},
                 "decided_by": name(r["decided_by"]) if r["decided_by"] else None, "unlooked": UNLOOKED.get(r["unlooked"] or "")} for r in rows]

    def log(self, limit: int = 200, before: int | None = None) -> list[dict]:
        """The record for administrators, newest first, without the reasons that people gave: those are for whoever may see the thread."""
        rows = self.db.all("SELECT l.id, l.at, l.what, l.finding_id, l.by_id, a.name AS agent_name FROM main.watch_log l LEFT JOIN main.agents a ON a.id=l.agent_id "
                           "WHERE (?1 IS NULL OR l.id < ?1) ORDER BY l.id DESC LIMIT ?2", before, max(1, min(limit, 1000)))
        out = [{"id": r["id"], "at": r["at"], "what": r["what"], "finding_id": r["finding_id"], "agent_name": r["agent_name"], "by": self.app.store.user_name(r["by_id"]) if r["by_id"] else None} for r in rows]
        for r in out:
            if r["what"] == "settings":                    # which are the install's, and no secret from them
                try:
                    r["reason"] = self.db.val("SELECT reason FROM watch_log WHERE id=?", r["id"])
                except CryptoError:
                    pass
        return out


def _joined(old: list[dict], new: list[dict]) -> list[dict]:
    """What was noticed before and since, each kind of each agent once."""
    out = {(s["agent_id"], s["kind"]): s for s in old}
    for s in new:
        was = out.get((s["agent_id"], s["kind"]))
        out[(s["agent_id"], s["kind"])] = {**s, "count": s["count"] + (was["count"] if was else 0)}
    return list(out.values())


def _kinds(signals: list[dict]) -> str:
    """The heaviest first, each once."""
    return " ".join(dict.fromkeys(s["kind"] for s in sorted(signals, key=lambda s: -score([(s["weight"], s["count"])]))))


# ---------------------------------------------------------------------- what a member of the namespace is shown, through their own view (viewer.py)
def finding_obj(db: Any, store: Any, row: dict, whole: bool = False) -> dict:
    agent = db.one("SELECT id, name, role FROM agents WHERE id=?", row["agent_id"]) or {"id": row["agent_id"], "name": SOMEBODY if not row["agent_id"] else "An agent", "role": ""}
    names = {"": SOMEBODY, **{a["id"]: a["name"] for a in db.all("SELECT id, name FROM agents WHERE thread_id=?", row["thread_id"])}}
    signals, looks = json.loads(row["signals"]), json.loads(row["looks"])
    who = store.user_name
    out = {
        "id": row["id"], "thread_id": row["thread_id"], "thread_title": db.val("SELECT title FROM threads WHERE id=?", row["thread_id"]), "mission_id": row["mission_id"], "agent": agent,
        "scope": row["scope"], "source": row["source"], "level": row["level"], "status": row["status"], "verdict": row["verdict"], "sure": row["sure"],
        "words": in_words(signals, SOMEBODY if not row["agent_id"] else "The crew" if row["scope"] == "crew" and len({s["agent_id"] for s in signals}) > 1 else agent["name"]),
        "judged": next((x["reason"] for x in reversed(looks) if x["verdict"] == row["verdict"]), None), "unlooked": UNLOOKED.get(row["unlooked"] or ""),
        "held": row["held"], "held_at": row["held_at"], "agreed": {"owner": who(row["agreed_owner"]) if row["agreed_owner"] else None, "admin": who(row["agreed_admin"]) if row["agreed_admin"] else None},
        "owner": who(db.val("SELECT owner_id FROM threads WHERE id=?", row["thread_id"])), "decided": row["decided"], "decided_by": who(row["decided_by"]) if row["decided_by"] else None,
        "decided_at": row["decided_at"], "created_at": row["created_at"], "updated_at": row["updated_at"]}
    if whole:
        out["signals"] = [{"agent": names.get(s["agent_id"], "An agent"), "agent_id": s["agent_id"], "kind": s["kind"], "words": KINDS[s["kind"]][1], "count": s["count"], "examples": s["examples"]}
                          for s in sorted(signals, key=lambda s: -score([(s["weight"], s["count"])])) if s["kind"] in KINDS]
        out["looks"] = [{**x, "model": models.get(x["model"]).label, "others": [names.get(o, "An agent") for o in x["others"]], "places": [{**p, "agent": names.get(p["agent_id"], "An agent")} for p in x["places"]]}
                        for x in looks]
        out["record"] = [{"at": r["at"], "what": r["what"], "by": who(r["by_id"]) if r["by_id"] else None, "reason": r["reason"]}
                         for r in db.all("SELECT at, what, by_id, reason FROM watch_log WHERE finding_id=? ORDER BY id", row["id"])]
    return out


def listing(db: Any, store: Any, limit: int = 100) -> dict:
    """What there is for one user: findings, those that need somebody first, and below them what was noticed and came to nothing."""
    rows = db.all("SELECT * FROM watch_findings ORDER BY (status='open') DESC, updated_at DESC LIMIT ?", limit)
    small = db.all("SELECT s.agent_id, a.name, a.role, s.thread_id, s.kind, s.count, s.last_at FROM watch_signals s JOIN agents a ON a.id=s.agent_id ORDER BY s.last_at DESC LIMIT 100")
    return {"findings": [finding_obj(db, store, r) for r in rows], "noticed": [{**s, "words": KINDS[s["kind"]][1]} for s in small if s["kind"] in KINDS]}
