"""Shared goals: something too big for one crew, worked on by several threads at once.

A goal has a coordinating thread, whose lead divides it into parts (`goal_plan`). A part names what it needs from other
parts, and goes to a thread: one that exists, the coordinating thread itself, or, when none is named, a new one opened for
it. A part starts by itself as soon as everything it needs is done, and is given the results of those parts. All of that
runs on work requests (crews.py): a part is a request the coordinating lead has made, so whoever takes it on may decline,
the result comes back, and spending is under the same budgets and limits as any other mission.

    waiting   it needs a part that is not done yet, or the user wants to see the plan first
    asked     the lead of a thread has been asked and has not answered
    working   a mission is on it
    blocked   declined, failed or called off: the coordinating lead has to decide
    done, dropped

A mixin of `Orchestrator` (orchestrator.py); see orch_common.py for why.
"""
from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING

from .db import NotFound, dumps, new_id, now, parse_ts
from .orch_common import BUDGET_WARNING, MAX_NUDGES, STALL_SECONDS, OrchestrationError, excerpt

if TYPE_CHECKING:
    from .app import App

MAX_PARTS = 24                 # of one goal, over its whole life
OPEN_GOAL = ("planning", "active")
SETTLED = ("done", "dropped")
PART_OF_REQUEST = {"open": "asked", "accepted": "working", "done": "done", "declined": "blocked", "failed": "blocked", "cancelled": "blocked"}
RESULT_SHOWN = 6000            # of the result of a part, given to one that needs it


class GoalsMixin:
    app: "App"

    # ================================================================== reading
    def _goal(self, goal_id: str) -> dict:
        row = self.db.one("SELECT * FROM goals WHERE id=?", goal_id)
        if not row:
            raise NotFound(f"goal {goal_id} not found")
        return row

    def _parts(self, goal_id: str) -> list[dict]:
        return self.db.all("SELECT * FROM goal_parts WHERE goal_id=? ORDER BY created_at, rowid", goal_id)

    def goal_of(self, thread_id: str) -> dict | None:
        """The open goal a thread coordinates, or else the one it is doing a part of."""
        return self.db.one("SELECT * FROM goals WHERE thread_id=? AND status IN ('planning','active')", thread_id) or self.db.one(
            "SELECT g.* FROM goals g JOIN goal_parts p ON p.goal_id=g.id WHERE p.thread_id=? AND g.status IN ('planning','active') "
            "ORDER BY p.updated_at DESC LIMIT 1", thread_id)

    def _coordinated_by(self, agent: dict) -> dict:
        g = self.db.one("SELECT * FROM goals WHERE thread_id=? AND status IN ('planning','active')", agent["thread_id"])
        if not g:
            raise OrchestrationError("this thread coordinates no open goal")
        return g

    def goal_board(self, thread_id: str) -> str | None:
        g = self.goal_of(thread_id)
        if not g:
            return None
        lines = [f"# Goal: {g['title']}", g["brief"], f"\nDone when: {g['done_when']}", ""]
        if g["budget_usd"]:
            lines.append(f"Spent ${g['spent_usd']:.2f} of the ${g['budget_usd']:.2f} the user allows for all of its missions together."
                         + (" It is PAUSED at that budget; only the user can raise it." if g["paused"] else "") + "\n")
        if g["thread_id"] != thread_id:
            lead = self.store.thread_row(g["thread_id"])["lead_agent_id"]
            lines.append(f"Coordinated by the lead {lead}, whom `send_message` reaches.\n")
        for p in self._parts(g["id"]):
            needs = json.loads(p["depends_on"])
            title = self.db.val("SELECT title FROM threads WHERE id=?", p["thread_id"]) if p["thread_id"] else None
            where = ("in this thread" if p["thread_id"] == thread_id else f"in \"{title}\" ({p['thread_id']})") if title else "in a thread of its own, not opened yet"
            lines.append(f"- **{p['key']}** {p['title']}: {p['status']}, {where}" + (f"; needs {', '.join(needs)}" if needs else "")
                         + (f"\n  {excerpt(p['note'], 600)}" if p["note"] else ""))
        return "\n".join(lines)

    # ================================================================== starting and planning
    def open_goal(self, thread_id: str, title: str, brief: str, done_when: str, created_by: str | None, show_plan: bool = False,
                  budget_usd: float | None = None) -> dict:
        thread = self.store.thread_row(thread_id)
        if not (title or "").strip() or not (brief or "").strip():
            raise OrchestrationError("a goal needs a title and a brief")
        if self.db.val("SELECT 1 FROM goals WHERE thread_id=? AND status IN ('planning','active')", thread_id):
            raise OrchestrationError("this thread coordinates a goal already: finish that one first, or add parts to it")
        if self.goal_of(thread_id):
            raise OrchestrationError("this thread is doing a part of a goal, which is not divided into goals again. If the part is too big, tell "
                                     "the goal's coordinating lead")
        row = {"id": new_id("go"), "namespace_id": thread["namespace_id"], "thread_id": thread_id, "title": title.strip()[:200], "brief": brief.strip(),
               "done_when": (done_when or "").strip() or "The brief is met.", "status": "planning", "show_plan": 1 if show_plan else 0,
               "budget_usd": self._money(self.store.limits(thread["owner_id"])["goal_budget_usd"] if budget_usd is None else budget_usd),
               "created_by": created_by, "created_at": now()}
        self.db.insert("goals", row)
        self._goal_changed(row["id"])
        return row

    def new_goal(self, user_id: str, title: str, brief: str, done_when: str, namespace_id: str | None, show_plan: bool, budget_usd: float | None = None) -> str:
        """A goal the user gives directly: the thread that coordinates it is opened, and its lead woken to plan it."""
        thread = self.store.create_thread(title, user_id, namespace_id)
        g = self.open_goal(thread["id"], title, brief, done_when, user_id, show_plan, budget_usd)
        self.store.push(thread["lead_agent_id"], "goal", f"This thread coordinates a goal: {title}\n\nThe user's message has the brief. Done when: {g['done_when']}\n\n"
                        "Divide it into parts with `goal_plan`" + (". The user wants to see the plan before any work starts." if show_plan else "."),
                        sender="mission control", data={"goal_id": g["id"]}, wake=False)
        self.app.post_user_message(thread["id"], f"**Goal: {title}**\n\n{brief}" + (f"\n\nDone when: {done_when}" if done_when else ""), user_id)
        return g["id"]

    def plan_goal(self, agent: dict, parts: list) -> dict:
        g = self._coordinated_by(agent)
        have = {p["key"]: p for p in self._parts(g["id"])}
        if not isinstance(parts, list) or not parts:
            raise OrchestrationError("give at least one part")
        if len(have) + len(parts) > MAX_PARTS:
            raise OrchestrationError(f"a goal has at most {MAX_PARTS} parts and this one has {len(have)}. Fewer, larger parts: each gets a crew of its own")
        thread = self.store.thread_row(g["thread_id"])
        rows, keys = [], {str(p.get("key") or "").strip() for p in parts if isinstance(p, dict)}
        for n, p in enumerate(parts, 1):
            if not isinstance(p, dict) or not all(str(p.get(k) or "").strip() for k in ("key", "title", "brief", "done_when")):
                raise OrchestrationError(f"part {n} needs a key, a title, a brief and `done_when`. Nothing was added")
            key = str(p["key"]).strip()[:60]
            if key in have or key in {r["key"] for r in rows}:
                raise OrchestrationError(f"the key '{key}' is taken. Nothing was added")
            needs = list(dict.fromkeys(str(d).strip() for d in p.get("depends_on") or []))
            unknown = [d for d in needs if d not in have and d not in keys or d == key]
            if unknown:
                raise OrchestrationError(f"part '{key}' depends on {', '.join(unknown)}, which is no other part of this goal. Nothing was added")
            there = str(p.get("thread") or "").strip() or None
            if there and there not in ("here", thread["id"]):
                there = self._reachable(thread, there)["id"]
            elif there:
                there = thread["id"]
            rows.append({"id": new_id("gp"), "goal_id": g["id"], "namespace_id": g["namespace_id"], "key": key, "title": str(p["title"]).strip()[:200],
                         "brief": str(p["brief"]).strip(), "done_when": str(p["done_when"]).strip(), "depends_on": dumps(needs), "thread_id": there,
                         "status": "waiting", "created_at": now(), "updated_at": now()})
        self._refuse_circle({**{k: json.loads(p["depends_on"]) for k, p in have.items()}, **{r["key"]: json.loads(r["depends_on"]) for r in rows}})
        with self.db.tx():
            for r in rows:
                self.db.insert("goal_parts", r)
            self.db.update("goals", g["id"], ready_told=0, nudges=0)
            if g["status"] == "planning" and not g["show_plan"]:
                self.db.update("goals", g["id"], status="active")
        self._advance(g["id"])
        self._goal_changed(g["id"])
        note = ("The user asked to see the plan before work starts. Tell them what the parts are and why, briefly; they start it with a button on the goal."
                if g["status"] == "planning" and g["show_plan"] else
                "Parts that need nothing have started; the others start by themselves. You are woken as each one ends, and when all are done.")
        return {"goal_id": g["id"], "parts": [{"key": p["key"], "status": p["status"], "thread": p["thread_id"]} for p in self._parts(g["id"])], "note": note}

    @staticmethod
    def _refuse_circle(needs: dict[str, list[str]]) -> None:
        settled: set[str] = set()
        while len(settled) < len(needs):
            ready = [k for k, ds in needs.items() if k not in settled and set(ds) <= settled]
            if not ready:
                raise OrchestrationError(f"these parts wait for each other: {', '.join(sorted(set(needs) - settled))}. Nothing was changed")
            settled.update(ready)

    def start_goal(self, goal_id: str) -> dict:
        """The user has seen the plan."""
        g = self._goal(goal_id)
        if g["status"] != "planning" or not self._parts(goal_id):
            raise OrchestrationError("there is no plan waiting to be started" if g["status"] == "planning" else f"this goal is {g['status']}")
        self.db.update("goals", goal_id, status="active", show_plan=0)
        self.store.push(self.store.thread_row(g["thread_id"])["lead_agent_id"], "notice", "The user has started the plan of the goal.", wake=False)
        self._advance(goal_id)
        self._goal_changed(goal_id)
        return goal_obj(self.db, self._goal(goal_id))

    # ================================================================== parts under way
    def _advance(self, goal_id: str) -> None:
        """Start every part whose needs are met, and tell the coordinating lead when nothing is left to do."""
        g = self._goal(goal_id)
        if g["status"] != "active" or g["paused"]:
            return
        parts = {p["key"]: p for p in self._parts(goal_id)}
        for p in parts.values():
            if p["status"] == "waiting" and all(parts[d]["status"] in SETTLED for d in json.loads(p["depends_on"]) if d in parts):
                try:
                    self._start_part(g, p, parts)
                except (OrchestrationError, NotFound) as e:           # its thread has been archived or deleted since, for one
                    self._block(p, str(e))
        self.app.runtime.poke()
        if parts and all(p["status"] in SETTLED for p in self._parts(goal_id)) and not g["ready_told"]:
            self.db.update("goals", goal_id, ready_told=1)
            self.store.push(self.store.thread_row(g["thread_id"])["lead_agent_id"], "goal_ready",
                            f"Every part of the goal \"{g['title']}\" is done.\n\n{self.goal_board(g['thread_id'])}\n\n"
                            "Check that together they meet what the goal is done when, not only that each part says it is finished: read the results, look at "
                            "the files, try what can be tried. If something is missing or does not fit together, add a part with `goal_plan`. "
                            "When it holds, call `goal_finish` with the report for the user.", sender="mission control", data={"goal_id": goal_id})

    def _block(self, p: dict, why: str) -> None:
        self.db.update("goal_parts", p["id"], status="blocked", note=why, updated_at=now())
        g = self._goal(p["goal_id"])
        self.store.push(self.store.thread_row(g["thread_id"])["lead_agent_id"], "notice",
                        f"Part {p['key']} \"{p['title']}\" of the goal could not start: {why}\n\nDecide with `goal_update`: give it to another thread, change it, or drop it.",
                        sender="mission control", data={"goal_id": g["id"]})

    def _part_brief(self, g: dict, p: dict, parts: dict[str, dict]) -> str:
        out = [p["brief"], f"## The goal this is part of: {g['title']}\n{g['brief']}\n\nThe whole is done when: {g['done_when']}"]
        for d in json.loads(p["depends_on"]):
            need = parts.get(d)
            if need and need["status"] == "done":
                out.append(f"## Already done, and needed here: {need['title']}\n{excerpt(need['result'], RESULT_SHOWN)}\n\n"
                           f"Its files: `fs_import` with thread \"{need['thread_id']}\"." if need["thread_id"] != p["thread_id"] else
                           f"## Already done, and needed here: {need['title']}\n{excerpt(need['result'], RESULT_SHOWN)}\n\nIts files are in this workspace.")
        others = [f"- {o['key']}: {o['title']} ({o['status']})" for o in parts.values() if o["id"] != p["id"]]
        if others:
            out.append("## The other parts\nOther crews are doing these. Do not do them here; `goal_board` shows how they stand, and their agents can be asked.\n" + "\n".join(others))
        return "\n\n".join(out)

    def _start_part(self, g: dict, p: dict, parts: dict[str, dict]) -> None:
        home = self.store.thread_row(g["thread_id"])
        lead = self.store.agent_row(home["lead_agent_id"])
        opened = not p["thread_id"]
        if opened:                               # a thread of its own, on the account of whoever the goal belongs to
            thread = self.store.create_thread(p["title"], home["owner_id"], g["namespace_id"])
            self.app.events.emit("thread.created", {"thread": self.store.thread_obj(thread["id"])}, thread["id"])
            p = {**p, "thread_id": thread["id"]}
            self.db.update("goal_parts", p["id"], thread_id=thread["id"], opened=1)
            self.store.push(thread["lead_agent_id"], "notice", f"This thread was opened for one part of a goal that the thread \"{home['title']}\" coordinates: "
                            f"{p['title']}. The mission has been started for you and its result goes back there by itself. `goal_board` shows the whole.", wake=False)
        elif p["thread_id"] != home["id"]:
            self._reachable(home, p["thread_id"])
        brief = self._part_brief(g, p, parts)
        row = {"id": new_id("rq"), "namespace_id": g["namespace_id"], "from_thread_id": home["id"], "from_agent_id": lead["id"], "to_thread_id": p["thread_id"],
               "title": p["title"], "brief": brief, "done_when": p["done_when"], "status": "open", "part_id": p["id"], "created_at": now()}
        there = self.store.thread_row(p["thread_id"])
        with self.db.tx():
            self.db.insert("requests", row)
            self.db.update("goal_parts", p["id"], request_id=row["id"], note=None, updated_at=now())
            if opened or there["id"] == home["id"] or p["opened"]:        # nobody to ask: the thread is there for this
                m = self.submit(there["id"], p["title"], brief, lead["id"] if there["id"] == home["id"] else there["lead_agent_id"], done_when=p["done_when"])
                self.store.patch_mission_data(m["id"], request=row["id"])
                self.db.update("missions", m["id"], goal_id=g["id"])
                self.db.update("requests", row["id"], status="accepted", mission_id=m["id"], answered_at=now())
            else:
                self._ask(lead, home, there, row)
        self._request_changed(row["id"])

    def _part_moved(self, r: dict) -> None:
        """The request a part runs on has changed: so has the part."""
        p = self.db.one("SELECT * FROM goal_parts WHERE id=?", r["part_id"]) if r.get("part_id") else None
        if not p or p["request_id"] != r["id"] or p["status"] == "dropped":
            return
        status = PART_OF_REQUEST.get(r["status"])
        if not status or status == p["status"]:
            return
        note = {"declined": f"Declined: {r['answer']}", "failed": "It failed.", "cancelled": "It was called off."}.get(r["status"])
        self.db.update("goal_parts", p["id"], status=status, note=note, updated_at=now(), **({"finished_at": now()} if status == "done" else {}))
        if status == "done":
            self._advance(p["goal_id"])
        self._goal_changed(p["goal_id"])

    def update_part(self, agent: dict, key: str, action: str, thread: str | None = None, brief: str | None = None, done_when: str | None = None) -> dict:
        """The coordinating lead's decision about a part that is blocked or has not started."""
        g = self._coordinated_by(agent)
        p = self.db.one("SELECT * FROM goal_parts WHERE goal_id=? AND key=?", g["id"], (key or "").strip())
        if not p:
            raise OrchestrationError(f"no part '{key}' in this goal")
        if p["status"] == "dropped" or (p["status"] == "done" and action == "drop"):
            raise OrchestrationError(f"that part is {p['status']}")
        if action == "drop":
            self._stop_part(p)
            self.db.update("goal_parts", p["id"], status="dropped", updated_at=now(), finished_at=now())
        elif action == "retry":
            if p["status"] in ("asked", "working"):
                raise OrchestrationError(f"that part is {p['status']}: message whoever has it, or drop it and add another")
            home = self.store.thread_row(g["thread_id"])
            fields: dict = {"status": "waiting", "note": None, "updated_at": now(), "request_id": None, "result": None, "finished_at": None}
            if (thread or "").strip():
                t = thread.strip()
                fields.update(thread_id=None if t == "new" else home["id"] if t in ("here", home["id"]) else self._reachable(home, t)["id"], opened=0)
            for name, value in (("brief", brief), ("done_when", done_when)):
                if (value or "").strip():
                    fields[name] = value.strip()
            self.db.update("goal_parts", p["id"], **fields)
        else:
            raise OrchestrationError("action must be 'retry' or 'drop'")
        self.db.update("goals", g["id"], ready_told=0, nudges=0)
        self._advance(g["id"])
        self._goal_changed(g["id"])
        now_ = self.db.one("SELECT key, status, thread_id FROM goal_parts WHERE id=?", p["id"])
        return {"part": now_["key"], "status": now_["status"], "thread": now_["thread_id"]}

    def _stop_part(self, p: dict) -> None:
        """Whatever is being done about a part is not needed any more. A mission in somebody's own thread is theirs to stop."""
        r = self.db.one("SELECT * FROM requests WHERE id=?", p["request_id"]) if p["request_id"] else None
        if not r:
            return
        self.db.update("goal_parts", p["id"], request_id=None)
        g = self._goal(p["goal_id"])
        if r["status"] == "open":
            self.withdraw_request(r["id"])
        elif r["status"] == "accepted" and (p["opened"] or r["to_thread_id"] == g["thread_id"]):
            self.db.update("requests", r["id"], status="cancelled", finished_at=now())       # first: nobody needs to be told of what they decided
            self.cancel_mission(r["mission_id"], by="goal")
            self._request_changed(r["id"])

    # ================================================================== the budget
    @staticmethod
    def _money(value: float) -> float:
        return round(max(0.0, min(float(value or 0), 100_000.0)), 2)

    def goal_paused(self, mission_id: str) -> bool:
        return bool(self.db.val("SELECT g.paused FROM missions m JOIN goals g ON g.id=m.goal_id WHERE m.id=? AND g.status='active'", mission_id))

    def _account_goal(self, mission_id: str) -> None:
        """After every model call of a mission that is part of a goal. What the missions of the goal have cost together is
        kept on the goal (Store.add_usage). At its budget all of them pause, whoever's threads they are in."""
        g = self.db.one("SELECT g.* FROM missions m JOIN goals g ON g.id=m.goal_id WHERE m.id=?", mission_id)
        if not g or g["status"] != "active" or not g["budget_usd"] or g["paused"]:
            return
        lead = self.store.thread_row(g["thread_id"])["lead_agent_id"]
        spent, budget = g["spent_usd"], g["budget_usd"]
        if spent >= budget:
            self.db.update("goals", g["id"], paused=1)
            for a in self.db.all("SELECT a.id FROM agents a JOIN missions m ON m.id=a.mission_id WHERE m.goal_id=? AND a.status='queued'", g["id"]):
                self.store.set_agent(a["id"], status="waiting", activity="paused at the goal's budget")
            self.store.add_message(g["thread_id"], "notice", f"Goal paused at its budget: ${spent:.2f} spent of ${budget:.2f}. Nothing was cancelled.",
                                   meta={"kind": "goal_hold", "goal_id": g["id"], "budget_usd": budget})
            self.store.push(lead, "mission_hold", f"The goal \"{g['title']}\" is paused: its missions have spent ${spent:.2f} of its ${budget:.2f} budget together "
                            f"(estimated at list prices). Nothing was cancelled.\n\n{self.goal_board(g['thread_id'])}\n\nOnly the user can raise the budget, on the "
                            "goal's page; you cannot. Tell them what is done, what is left and what you think that will cost.", sender="mission control", data={"goal_id": g["id"]})
            self._goal_changed(g["id"])
        elif spent >= BUDGET_WARNING * budget and not g["warned"]:
            self.db.update("goals", g["id"], warned=1)
            self.store.push(lead, "notice", f"The goal \"{g['title']}\" has used {int(BUDGET_WARNING * 100)}% of its budget: ${spent:.2f} of ${budget:.2f}. At 100% every crew "
                            "on it pauses. Look at what is still to come, and drop or shrink what is not needed.", sender="mission control", data={"goal_id": g["id"]}, wake=False)

    def set_goal_budget(self, goal_id: str, budget_usd: float) -> dict:
        """The user's control, like a mission's budget: no agent tool reaches it. 0 removes it."""
        g = self._goal(goal_id)
        if g["status"] not in OPEN_GOAL:
            raise OrchestrationError(f"this goal is {g['status']}")
        budget = self._money(budget_usd)
        resumed = bool(g["paused"]) and (not budget or g["spent_usd"] < budget)
        self.db.update("goals", goal_id, budget_usd=budget, warned=0, paused=0 if resumed else g["paused"])
        if resumed:
            limit = f"a budget of ${budget:.2f}" if budget else "no budget limit"
            self.store.add_message(g["thread_id"], "notice", f"Goal resumed with {limit}.", meta={"kind": "goal_resumed", "goal_id": goal_id})
            self.store.push(self.store.thread_row(g["thread_id"])["lead_agent_id"], "notice", f"The user raised the goal's budget: it now has {limit} "
                            f"(${g['spent_usd']:.2f} spent so far). Its crews carry on by themselves.", sender="mission control", wake=False)
            for m in self.db.all("SELECT id FROM missions WHERE goal_id=? AND status='running'", goal_id):
                self.schedule(m["id"])
            self._advance(goal_id)
            self.app.runtime.poke()
        self._goal_changed(goal_id)
        return goal_obj(self.db, self._goal(goal_id))

    # ================================================================== the end
    def finish_goal(self, agent: dict, report: str) -> dict:
        g = self._coordinated_by(agent)
        parts = self._parts(g["id"])
        left = [p["key"] for p in parts if p["status"] not in SETTLED]
        if left or not parts:
            raise OrchestrationError(f"parts not settled yet: {', '.join(left)}. Wait for them, or drop what is not needed" if left else "the goal has no parts yet: plan it with `goal_plan`")
        if not (report or "").strip():
            raise OrchestrationError("the report is what the user gets: say what was achieved, where it is, and what is open")
        self.db.update("goals", g["id"], status="done", report=report.strip(), finished_at=now())
        self.store.add_message(g["thread_id"], "notice", f"Goal reached: {g['title']}", meta={"kind": "goal_finished", "goal_id": g["id"], "status": "done"})
        self._goal_changed(g["id"])
        return {"goal": g["title"], "status": "done", "note": "Now tell the user, outcome first."}

    def close_goal(self, goal_id: str) -> dict:
        """The user calls it off. Work under way in threads of its own stops; what other people's threads took on is theirs."""
        g = self._goal(goal_id)
        if g["status"] not in OPEN_GOAL:
            raise OrchestrationError(f"this goal is {g['status']}")
        self.db.update("goals", goal_id, status="closed", finished_at=now())
        for p in self._parts(goal_id):
            if p["status"] not in SETTLED:
                self._stop_part(p)
                self.db.update("goal_parts", p["id"], status="dropped", updated_at=now())
        self.store.push(self.store.thread_row(g["thread_id"])["lead_agent_id"], "notice", f"The user called off the goal \"{g['title']}\". Nothing more is to be done for it.", wake=False)
        self.store.add_message(g["thread_id"], "notice", f"Goal called off: {g['title']}", meta={"kind": "goal_finished", "goal_id": goal_id, "status": "closed"})
        self._goal_changed(goal_id)
        return goal_obj(self.db, self._goal(goal_id))

    def _goals_of_deleted(self, thread_id: str) -> None:
        for g in self.db.all("SELECT * FROM goals WHERE thread_id=?", thread_id):
            for p in self._parts(g["id"]):
                if p["status"] not in SETTLED and g["status"] in OPEN_GOAL and p["thread_id"] != thread_id:
                    self._stop_part(p)
            self.db.run("DELETE FROM goal_parts WHERE goal_id=?", g["id"])
            self.db.run("DELETE FROM goals WHERE id=?", g["id"])
            self.app.events.emit("goal.deleted", {"id": g["id"]}, to=g["namespace_id"])

    # ================================================================== keeping it moving
    def _quiet_goals(self) -> None:
        """A goal on which nothing is happening, with a lead that is not doing anything about it: prompt the lead, MAX_NUDGES times at most.
        After that it is on the list of what needs the user (attention.py)."""
        def look(g: dict) -> None:
            if g["nudges"] >= MAX_NUDGES or self.daily_hold(g["thread_id"]) or self.model_away(g["thread_id"]) or self.store.ownerless(g["thread_id"]) or not stuck(self.db, g):
                return
            lead = self.store.agent_row(self.store.thread_row(g["thread_id"])["lead_agent_id"])
            if lead["status"] in ("running", "queued", "error") or self._waiting_on_something(lead["id"]) or self.store.open_questions(g["thread_id"]) \
                    or time.time() - parse_ts(lead["last_active_at"]).timestamp() < STALL_SECONDS:
                return
            self.db.update("goals", g["id"], nudges=g["nudges"] + 1)
            self.store.push(lead["id"], "nudge", f"Nothing is happening on the goal this thread coordinates.\n\n{self.goal_board(g['thread_id'])}\n\n"
                            "Decide the next step: plan parts with `goal_plan`, give a blocked one another try or drop it with `goal_update`, or finish with "
                            "`goal_finish`. If only the user can decide, ask them with `ask_user`.", sender="mission control", data={"goal_id": g["id"]})
        self._each(self.db.all("SELECT * FROM goals WHERE status='active' OR (status='planning' AND show_plan=0)"), look)

    def _goal_changed(self, goal_id: str) -> None:
        g = self._goal(goal_id)
        self.app.events.emit("goal.changed", {"goal": goal_obj(self.db, g)}, to=g["namespace_id"])


def stuck(db, g: dict) -> bool:
    """Nobody is on any part, and no part is going to start by itself."""
    states = [r["status"] for r in db.all("SELECT status FROM goal_parts WHERE goal_id=?", g["id"])]
    return g["status"] in OPEN_GOAL and not g["paused"] and not any(s in ("asked", "working") for s in states)


def goal_obj(db, g: dict) -> dict:
    parts = []
    for p in db.all("SELECT * FROM goal_parts WHERE goal_id=? ORDER BY created_at, rowid", g["id"]):
        r = db.one("SELECT mission_id FROM requests WHERE id=?", p["request_id"]) if p["request_id"] else None
        t = db.one("SELECT t.title, t.owner_id, u.name FROM threads t LEFT JOIN users u ON u.id=t.owner_id WHERE t.id=?", p["thread_id"]) if p["thread_id"] else None
        cost = 0.0
        if r and r["mission_id"]:
            ids, i = [r["mission_id"]], 0
            while i < len(ids):
                ids += [x["id"] for x in db.all("SELECT id FROM missions WHERE parent_mission_id=?", ids[i])]
                i += 1
            cost = sum(json.loads(a["usage"] or "{}").get("cost_usd", 0) for a in db.all(f"SELECT usage FROM agents WHERE mission_id IN ({','.join('?' * len(ids))})", *ids))
        parts.append({"id": p["id"], "key": p["key"], "title": p["title"], "brief": p["brief"], "done_when": p["done_when"], "status": p["status"],
                      "depends_on": json.loads(p["depends_on"]), "note": p["note"], "thread_id": p["thread_id"], "thread_title": t["title"] if t else None,
                      "owner": {"id": t["owner_id"], "name": t["name"]} if t else None, "mission_id": r["mission_id"] if r else None,
                      "spent_usd": round(cost, 4), "updated_at": p["updated_at"], "finished_at": p["finished_at"]})
    return {"id": g["id"], "namespace_id": g["namespace_id"], "thread_id": g["thread_id"], "title": g["title"], "brief": g["brief"], "done_when": g["done_when"],
            "status": g["status"], "show_plan": bool(g["show_plan"]), "report": g["report"], "created_at": g["created_at"], "finished_at": g["finished_at"],
            "budget_usd": g["budget_usd"], "spent_usd": round(g["spent_usd"], 4), "paused": bool(g["paused"]), "parts": parts}
