"""Holds, spending ceilings and the watchdog: the part of the orchestrator that deals with a mission that is not
moving, whether on purpose (a budget, a question, a stop from the user) or not (an error, a stall).

A hold records why an open mission is deliberately not being driven forward. It lives in the mission's data, is
shown in the UI, and never cancels anything.
  budget   paused at its spending budget; only the user lifts it (set_budget)
  waiting  the lead has a question open to the user on this mission's behalf (ask_user), or a crew member
           asked the lead something and has had no reply yet
  paused   the user stopped an agent that still owns open work
  error    an agent that owns open work stopped on an error it could not get past
  stalled  nobody is active and prompting changed nothing
Every hold except `budget` lifts by itself as soon as any agent on the mission is working again.

A mixin of `Orchestrator` (orchestrator.py); see orch_common.py for why.
"""
from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Callable

from .crypto import CryptoError
from .db import NotFound, day_start, dumps, now, parse_ts
from .orch_common import (BUDGET_WARNING, MAX_NUDGES, STALL_SECONDS, TASK_QUIET_SECONDS, WAIT_REMINDER_SECONDS,
                          excerpt, finish_tool, task_data)
from .store import OPEN_MISSION

if TYPE_CHECKING:
    from .app import App


class WatchdogMixin:
    app: "App"

    # ================================================================== holds
    @staticmethod
    def _hold_reason(m: dict) -> str | None:
        return (json.loads(m.get("data") or "{}").get("hold") or {}).get("reason")

    def _hold(self, m: dict, reason: str, detail: str = "") -> bool:
        """Put a mission on hold. Returns True when the reason is new (so whoever needs telling is told once)."""
        current = self.store.mission_data(m["id"]).get("hold") or {}
        if current.get("reason") == reason and current.get("detail") == detail:
            return False
        since = current.get("since") if current.get("reason") == reason else now()
        self.store.patch_mission_data(m["id"], hold={"reason": reason, "detail": detail, "since": since})
        return current.get("reason") != reason

    def _tell_lead(self, m: dict, body: str, wake: bool = True) -> None:
        lead = self.store.thread_row(m["thread_id"])["lead_agent_id"]
        self.store.push(lead, "mission_hold", body, sender="mission control", data={"mission_id": m["id"]}, wake=wake)
        up = self.parent_of(m)
        boss = self.store.mission_row(up["mission"])["director_agent_id"] if up else None
        if boss:                      # a workstream's director answers to the director above it, who can do something about it
            self.store.push(boss, "mission_hold", body, sender="mission control", data={"mission_id": m["id"]}, wake=wake)

    def _board(self, mission_id: str) -> str:
        rows = self.db.all("SELECT key, title, status FROM tasks WHERE mission_id=? AND kind='work' ORDER BY created_at, rowid", mission_id)
        return "\n".join(f"- {r['key']} {r['title']}: {r['status']}" for r in rows) or "(no tasks planned yet)"

    # ================================================================== spending ceilings
    def daily_hold(self, thread_id: str) -> bool:
        """True while the spending of this thread's user today is at or over their daily ceiling."""
        owner = self.store.owner_of(thread_id)
        cap, _ = self.store.daily_cap(owner)
        return bool(cap) and self.store.spent_today(owner) >= cap

    def spending_hold(self, agent: dict) -> str | None:
        """Why this agent may not call the model right now: 'watch', 'unreadable', 'ownerless', 'away', 'daily', 'own_key', 'budget', or None."""
        if self.app.watch.holds(agent):
            return "watch"                # the security watch or a person has paused it, and people decide when it goes on (watch.py)
        if self.store.owner_rests(agent["thread_id"]):
            return "unreadable"           # what they allow to be spent cannot be read
        if self.store.ownerless(agent["thread_id"]):
            return "ownerless"            # whoever pays for this thread has left; somebody has to take it over
        if self.store.owner_away(agent["thread_id"]):
            return "away"                 # it goes on when they next sign in
        if self.daily_hold(agent["thread_id"]):
            return "daily"
        if self.app.keys.trouble(self.store.owner_of(agent["thread_id"])):
            return "own_key"              # there is no credential that it may use: whoever it works for has to do something (own_keys.py)
        if agent["mission_id"] and self.goal_paused(agent["mission_id"]):
            return "budget"
        if agent["mission_id"] and any(self._hold_reason(m) == "budget" for m in self.lineage_of(agent["mission_id"])):
            return "budget"            # its own mission's, or that of a mission it is a workstream of
        return None

    def announce_daily_hold(self, thread_id: str) -> None:
        """Say once per thread, per day, per ceiling that agents are paused, where the user will look for a reply."""
        owner = self.store.owner_of(thread_id)
        cap, shared = self.store.daily_cap(owner)
        day = day_start()
        key = (thread_id, day, cap)
        if key in self._daily_announced:
            return
        self._daily_announced.add(key)
        meta = {"kind": "daily_limit", "cap": cap}
        if self.db.val("SELECT COUNT(*) FROM messages WHERE thread_id=? AND role='notice' AND created_at >= ? AND meta=?",
                       thread_id, day, dumps(meta)):
            return
        self.store.add_message(thread_id, "notice",
                               f"Daily spending limit reached: ${self.store.spent_today(owner):.2f} of ${cap:.2f} today (estimated at "
                               "list prices). Your agents are paused until midnight, or until "
                               f"{'an administrator raises the limit for everyone' if shared else 'you raise the limit in Settings'}.", meta=meta)

    def announce_own_key(self, thread_id: str) -> None:
        """Say once for each key that agents wait for one. What is wrong with it is for its owner alone (attention.py)."""
        owner = self.store.owner_of(thread_id)
        meta = {"kind": "own_key", "key": self.db.val("SELECT version FROM own_keys WHERE user_id=?", owner) or "none"}
        key = (thread_id, meta["key"])
        if key in self._keys_announced:
            return
        self._keys_announced.add(key)
        if self.db.val("SELECT COUNT(*) FROM messages WHERE thread_id=? AND role='notice' AND meta=?", thread_id, dumps(meta)):
            return
        who = self.store.user_name(owner)
        self.store.add_message(thread_id, "notice", (f"The agents here use the API key of {who}, who owns this thread, and wait until there is one that works. {who} is told what to do."
                                                     if self.store.is_shared(thread_id) else "Your agents wait for an API key. What to do is under what needs you, and in Settings, Your API key.")
                               + " Nothing has failed or been cancelled.", meta=meta)

    def model_away(self, thread_id: str) -> bool:
        """Whether the model cannot be called for this thread for now, so that nobody there is to be prompted."""
        if self.store.owner_rests(thread_id):
            return True                   # nothing of theirs can be opened, their key included
        owner = self.store.owner_of(thread_id)
        return self.app.keys.whose(owner) in self.app.runtime.outages or bool(self.app.keys.trouble(owner))

    def account(self, agent: dict) -> None:
        """Called after every model call: warn whoever drives the mission (its director; the specialist of a solo
        order) as the budget runs down, and pause the mission when it is spent."""
        for m in self.lineage_of(agent["mission_id"]) if agent["mission_id"] else []:
            self._account(m)
        if agent["mission_id"]:
            self._account_goal(agent["mission_id"])

    def _account(self, m: dict) -> None:
        data = json.loads(m["data"] or "{}")
        budget = float(data.get("budget_usd") or 0)
        if m["status"] != "running" or not budget or self._hold_reason(m) == "budget":
            return
        spent = self.store.mission_spent(m["id"])
        if spent >= budget:
            self._hold(m, "budget", f"${spent:.2f} spent of a ${budget:.2f} budget")
            for mission_id in self.store.mission_family(m["id"]):
                for a in self.db.all("SELECT id FROM agents WHERE mission_id=? AND status='queued'", mission_id):
                    self.store.set_agent(a["id"], status="waiting", activity="paused at the mission budget")
            self.store.add_message(m["thread_id"], "notice", f"Mission paused at its budget: {m['title']}",
                                   meta={"kind": "mission_hold", "mission_id": m["id"], "reason": "budget",
                                         "spent_usd": spent, "budget_usd": budget})
            self._tell_lead(m, f"Mission \"{m['title']}\" is paused: it has spent ${spent:.2f} of its ${budget:.2f} budget "
                               "(estimated at list prices). Nothing was cancelled and the work so far is in the workspace.\n\n"
                               f"{self._board(m['id'])}\n\n"
                               "Only the user can raise the budget, with the button on the pause notice in this thread or in "
                               "mission control; you cannot. Tell them it is paused, what is done and what is left, and "
                               "that they can raise the budget (a small amount is enough to let the crew wrap up and report) "
                               "or have you cancel it.")
        elif spent >= BUDGET_WARNING * budget and data.get("budget_warned") != budget:
            self.store.patch_mission_data(m["id"], emit=False, budget_warned=budget)
            steward = self._steward(m)
            if steward:
                self.store.push(steward, "notice",
                                f"This mission has used ${spent:.2f} of its ${budget:.2f} budget. At ${budget:.2f} it is paused until "
                                "the user raises it. Finish what the brief most needs, cancel what it can do without, and deliver "
                                "the report while there is budget left to write it.", sender="mission control", wake=False)

    def set_budget(self, mission_id: str, budget_usd: float) -> dict:
        """The user's control (UI or API only; no agent tool reaches this). 0 removes the budget."""
        m = self.store.mission_row(mission_id)
        if m["status"] not in OPEN_MISSION:
            raise ValueError(f"mission is already {m['status']}")
        budget = round(max(0.0, float(budget_usd)), 2)
        spent = self.store.mission_spent(mission_id)
        resumed = self._hold_reason(m) == "budget" and (not budget or spent < budget)
        changes: dict = {"budget_usd": budget}
        if resumed:
            changes["hold"] = None
        self.store.patch_mission_data(mission_id, **changes)
        if resumed:
            limit = f"a budget of ${budget:.2f}" if budget else "no budget limit"
            self.store.add_message(m["thread_id"], "notice", f"Mission resumed with {limit}: {m['title']}",
                                   meta={"kind": "mission_resumed", "mission_id": mission_id, "budget_usd": budget})
            steward = self._steward(m)
            if steward:
                # A director is woken to pick the mission up. A specialist working alone is woken only if its task is
                # still its to finish: one that is waiting on its reviewers has nothing to pick up.
                wake = bool(m["director_agent_id"]) or bool(self.db.val(
                    "SELECT COUNT(*) FROM tasks WHERE assignee_agent_id=? AND status='running'", steward))
                self.store.push(steward, "notice",
                                f"The user raised this mission's budget: it now has {limit} (${spent:.2f} spent so far). "
                                "It was paused; pick up where the crew left off.", sender="mission control", wake=wake)
            self._tell_lead(m, f"The user raised the budget of mission \"{m['title']}\" ({limit}); it is running again.", wake=False)
            for family in self.store.mission_family(mission_id):
                self.schedule(family)
            self.app.runtime.poke()
        return self.store.mission_obj(mission_id)

    # ================================================================== questions
    def _owns_open_work(self, a: dict) -> bool:
        if a["role"] == "director":
            return True
        return bool(a["task_id"]) and self.db.val("SELECT status FROM tasks WHERE id=?", a["task_id"]) == "running"

    def _crew_question(self, m: dict, agents: list[dict]) -> dict | None:
        """The crew's latest message to the lead, answered or not."""
        ids = [a["id"] for a in agents]
        marks = ",".join("?" * len(ids))
        return self.db.one(f"SELECT *, rowid AS rid FROM bus WHERE thread_id=? AND to_addr='lead' AND from_agent_id IN ({marks}) "
                           "ORDER BY rowid DESC LIMIT 1", m["thread_id"], *ids)

    def _open_question(self, m: dict, agents: list[dict]) -> dict | None:
        """The crew's latest message to the lead, if neither the lead nor the user has said anything to the crew since."""
        ids = [a["id"] for a in agents]
        marks = ",".join("?" * len(ids))
        q = self._crew_question(m, agents)
        if not q:
            return None
        lead = self.store.thread_row(m["thread_id"])["lead_agent_id"]
        answered = self.db.val(f"SELECT COUNT(*) FROM bus WHERE thread_id=? AND rowid > ? AND (from_agent_id=? OR from_agent_id IS NULL) "
                               f"AND (mission_id=? OR to_addr IN ({marks}))", m["thread_id"], q["rid"], lead, m["id"], *ids)
        return None if answered else q

    def missions_waiting_on_lead(self, thread_id: str) -> list[str]:
        """Running missions in this thread whose crew has put a question to the lead and had no reply. A question the
        lead then asks the user is tied to these, so they keep waiting whatever the lead tells the crew meanwhile."""
        out = []
        # The lead often acknowledges the crew ("I'll ask") in the same breath as asking the user, and that reply
        # must not untie the question. So a crew message also counts while nothing has been said in the conversation
        # since it arrived: the question now being asked is then the lead's first word to the user about it.
        spoken = self.db.val("SELECT MAX(created_at) FROM messages WHERE thread_id=? AND role IN ('agent','user')", thread_id) or ""
        for m in self.db.all("SELECT * FROM missions WHERE thread_id=? AND status='running' ORDER BY created_at", thread_id):
            agents = self.db.all("SELECT * FROM agents WHERE mission_id=?", m["id"])
            q = self._crew_question(m, agents) if agents else None
            if q and (q["created_at"] > spoken or self._open_question(m, agents)):
                out.append(m["id"])
        return out

    def _user_question(self, m: dict) -> dict | None:
        """A question the lead has open to the user on this mission's behalf."""
        for q in self.store.open_questions(m["thread_id"]):
            if m["id"] in (q["meta"].get("mission_ids") or []):
                return q
        return None

    def _question_reminders(self) -> None:
        """If the user asked for it in Settings: once a question has sat unanswered for that long, have the lead
        remind them, once. The question itself stays open in the thread with its options."""
        def look(q: dict) -> None:
            minutes = int(self.store.limits(self.store.owner_of(q["thread_id"])).get("question_reminder_minutes") or 0)
            if not minutes or self.daily_hold(q["thread_id"]) or self.model_away(q["thread_id"]):
                return
            age = time.time() - parse_ts(q["created_at"]).timestamp()
            if q["meta"].get("reminded_at") or age < minutes * 60:
                return
            thread = self.db.one("SELECT lead_agent_id, archived FROM threads WHERE id=?", q["thread_id"])
            if not thread or thread["archived"]:
                return
            if self.store.agent_row(thread["lead_agent_id"])["status"] in ("running", "queued"):
                return            # it is mid-turn, possibly on this very thing; look again on the next round
            self.store.set_message_meta(q["id"], {**q["meta"], "reminded_at": now()})
            self.store.push(thread["lead_agent_id"], "question_reminder",
                            f"The user has not answered the question you put to them {int(age // 60)} minutes ago, and has "
                            "asked in Settings to be reminded once when that happens:\n\n"
                            f"{excerpt(q['content'], 1500)}\n\n"
                            "Remind them now in a sentence or two: what you need from them and what is waiting on it. The "
                            "question and its options are still open in the thread, so do not call `ask_user` again.",
                            sender="mission control", data={"question_id": q["id"]})
        self._each(self.store.open_questions(), look)

    def _question_defaults(self) -> None:
        """A question may say what the lead will assume if it is not answered by a certain time. That time has come."""
        def look(q: dict) -> None:
            default = q["meta"].get("default") or {}
            if not default.get("at") or default["at"] > now():
                return
            if not int(self.store.limits(self.store.owner_of(q["thread_id"])).get("question_defaults", 1) or 0) or self.daily_hold(q["thread_id"]) or self.model_away(q["thread_id"]):
                return
            self.app._close_question(q, default["option"], "default", default["option"])
            self.store.add_message(q["thread_id"], "notice", f"No answer by the time given, so the lead goes on with: {default['option']}. "
                                   "Write in the thread to change that.", meta={"kind": "question_default", "question_id": q["id"]})
            lead = self.store.thread_row(q["thread_id"])["lead_agent_id"]
            self.store.push(lead, "notice", f"The user has not answered your question \"{excerpt(' '.join(q['content'].split()), 400)}\" by the time you "
                                            f"gave, so the default you named applies: \"{default['option']}\". This is not the user's decision: tell "
                                            "whoever was waiting, and keep what is done because of it easy to undo.", sender="mission control",
                            data={"question_id": q["id"]})
        self._each(self.store.open_questions(), look)

    def _progress_marker(self, mission_id: str) -> str:
        """Changes whenever the mission's tasks or conversation change. A prompt that produces no change leaves it alone,
        which is what lets the prompt counter reset on real progress without resetting on the prompts themselves."""
        row = self.db.one("SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), '') AS u FROM tasks WHERE mission_id=?", mission_id)
        return f"{row['n']}:{row['u']}:{self.db.val('SELECT COUNT(*) FROM bus WHERE mission_id=?', mission_id)}"

    # ================================================================== watchdog
    def _each(self, rows: list[dict], look: Callable[[dict], None]) -> None:
        """Look at each on its own: what cannot be opened of one person must not keep the rest from being looked at."""
        for row in rows:
            try:
                look(row)
            except NotFound:
                if not (self.db.seal and self.db.seal.broken):      # left out since the list was made
                    raise
            except CryptoError as e:
                if self.db.seal.concerns(e) is None:
                    raise
                self.app.runtime.leave_out(e)

    def watchdog(self) -> None:
        """Missions must not silently stall, and must not be pushed or closed while they are legitimately waiting.

        A mission that has gone quiet is sorted into one of: paused on a spending limit or by the user (left alone),
        stopped on an error (the lead is told once), waiting on an answer from the lead or the user (left alone, with
        one reminder to the lead), or stuck (its assignees, then its director, are prompted; if that changes nothing
        it is parked and the lead is told). Nothing here cancels work: a held mission carries on the moment any of
        its agents is woken."""
        self._question_reminders()
        self._question_defaults()
        self._quiet_goals()
        self._unanswered_requests()

        def look(m: dict) -> None:
            data = json.loads(m["data"] or "{}")
            hold = data.get("hold") or {}
            if hold.get("reason") == "budget" or self.daily_hold(m["thread_id"]) or self.model_away(m["thread_id"]) or self.store.ownerless(m["thread_id"]) or self.store.owner_away(m["thread_id"]) or self.goal_paused(m["id"]):
                return
            agents = self.db.all("SELECT * FROM agents WHERE mission_id=?", m["id"])
            if not agents:
                self.schedule(m["id"])      # a mission with tasks and nobody on them yet: staff what is ready
                return
            if any(a["status"] in ("running", "queued") for a in agents) or self.children_of(m["id"]) or self.awaits_request(m["id"]):
                if hold:
                    self.store.patch_mission_data(m["id"], hold=None)
                else:
                    self._quiet_tasks(m)    # others are busy, which must not hide one that has stopped
                return
            # Only items that will wake someone count as pending work. A broadcast (wake=0) is read whenever its
            # recipient next runs, so it must not make a quiet mission look busy.
            if self.db.val("SELECT COUNT(*) FROM inbox WHERE delivered_at IS NULL AND wake=1 AND agent_id IN "
                           "(SELECT id FROM agents WHERE mission_id=?)", m["id"]):
                return
            newest = max(parse_ts(a["last_active_at"]).timestamp() for a in agents)
            if time.time() - newest < STALL_SECONDS:
                return
            self._sort_quiet(m, data, hold, agents)
        self._each(self.db.all("SELECT * FROM missions WHERE status='running'"), look)

    def _nudges(self, t: dict, agent_id: str) -> tuple[dict, int]:
        """(task data, prompts so far). The count starts again once the agent has done something since the last
        prompt beyond answering it, so a long task is never out of prompts because of trouble days ago."""
        data = task_data(t)
        steps = self.db.val("SELECT COUNT(*) FROM transcript WHERE agent_id=?", agent_id) or 0
        if data.get("nudges") and steps - int(data.get("nudged_at_step", steps)) > 2:
            data["nudges"] = 0
        data["nudged_at_step"] = steps
        return data, int(data.get("nudges") or 0)

    def _waiting_on_something(self, agent_id: str) -> bool:
        """Something will wake this agent by itself: an item in its queue, a wake-up it set, a job it is waiting for."""
        return bool(self.db.val("SELECT COUNT(*) FROM inbox WHERE agent_id=? AND delivered_at IS NULL AND wake=1", agent_id)
                    or self.db.val("SELECT COUNT(*) FROM schedules WHERE agent_id=? AND enabled=1", agent_id)
                    or self.app.jobs.awaited_by(agent_id))

    def _quiet_tasks(self, m: dict) -> None:
        for t in self.db.all("SELECT t.*, a.status AS a_status, a.last_active_at AS a_last, a.name AS a_name FROM tasks t JOIN agents a ON "
                             "a.id=t.assignee_agent_id WHERE t.mission_id=? AND t.status='running' AND a.status IN ('idle','waiting')", m["id"]):
            if task_data(t).get("workstream"):
                continue                 # its director waits for a crew of its own, which is watched as a mission
            aid = t["assignee_agent_id"]
            if time.time() - parse_ts(t["a_last"]).timestamp() < TASK_QUIET_SECONDS or self._waiting_on_something(aid) \
                    or self.store.agent_state(aid).get("stopped_by_user"):
                continue
            data, n = self._nudges(t, aid)
            if n < MAX_NUDGES:
                data["nudges"] = n + 1
                self.db.update("tasks", t["id"], data=dumps(data))
                self._nudge_assignee(t)
            elif not data.get("stuck_told"):
                data["stuck_told"] = True
                self.db.update("tasks", t["id"], data=dumps(data))
                self._notify_director(m, f"Task {t['key']} \"{t['title']}\" is stuck: {t['a_name']} has done nothing for "
                                         f"{int((time.time() - parse_ts(t['a_last']).timestamp()) // 60)} minutes and did not act on "
                                         f"{MAX_NUDGES} prompts. Message it, or replace the task with `plan_tasks` and `replaces`.", t)

    def _nudge_assignee(self, t: dict) -> None:
        self.store.push(t["assignee_agent_id"], "nudge",
                        f"Your task {t['key']} \"{t['title']}\" is still open and nothing is in progress. If you are "
                        f"waiting on someone, message them now. Otherwise finish the work and call `{finish_tool(t)}`"
                        + ("." if finish_tool(t) == "submit_review" else
                           " (use status 'failed' with an explanation if you cannot)."))

    def _sort_quiet(self, m: dict, data: dict, hold: dict, agents: list[dict]) -> None:
        """One mission that has been completely quiet for a while: find out why, and act on it."""
        # A retired agent owns nothing: its heir holds the seat and is in this list in its own right.
        owners = [a for a in agents if a["status"] != "retired" and self._owns_open_work(a)]

        errored = [a for a in owners if a["status"] == "error"]
        if errored:
            a = errored[0]
            new = self._hold(m, "error", f"{a['name']}: {excerpt(a['error'] or 'stopped on an error', 300)}")
            # A credential problem stops the lead too, and the thread already carries a notice about it.
            if new and any(self.store.agent_state(x["id"]).get("error_kind") != "auth" for x in errored):
                self._tell_lead(m, f"Mission \"{m['title']}\" is stopped: {a['name']} hit an error it could not get past "
                                   f"({excerpt(a['error'] or 'unknown error', 400)}). Nothing was cancelled. If the cause is "
                                   f"fixed, message {a['name']} to try again; otherwise cancel the mission. Tell the user.")
            return

        stopped = [a for a in owners if self.store.agent_state(a["id"]).get("stopped_by_user")]
        if stopped:
            self._hold(m, "paused", "you stopped " + ", ".join(a["name"] for a in stopped))
            return            # the user's stop stands until they, or a colleague with a reason, message the agent

        asked = self._user_question(m)
        if asked:
            # Explicit: the mission waits for exactly as long as the question is open, whatever is said meanwhile.
            self._hold(m, "waiting", f"The lead asked you: {' '.join(asked['content'].split())[:200]}")
            return
        question = self._open_question(m, agents)
        if question:
            self._hold(m, "waiting", f"{question['from_name']} asked: {' '.join(question['body'].split())[:200]}")
            age = time.time() - parse_ts(question["created_at"]).timestamp()
            if age > WAIT_REMINDER_SECONDS and data.get("wait_reminded") != question["id"]:
                self.store.patch_mission_data(m["id"], emit=False, wait_reminded=question["id"])
                self._tell_lead(m, f"The crew on mission \"{m['title']}\" is still waiting for an answer to a question "
                                   f"{question['from_name']} sent you {int(age // 60)} minutes ago:\n\n{excerpt(question['body'], 2000)}\n\n"
                                   f"Answer {question['from_name']} with `send_message` if you can. If only the user can "
                                   "answer, put it to them with `ask_user`, which also keeps the mission waiting until they do.")
            return

        if hold and hold.get("reason") != "stalled":
            self.store.patch_mission_data(m["id"], hold=None)      # whatever it was held for no longer applies
        self._unstick(m, data)

    def _unstick(self, m: dict, data: dict) -> None:
        """Nobody is active and nothing explains it. Staff what is ready, prompt whoever holds open work, then
        whoever drives the mission; if that changes nothing, park it and tell the lead."""
        # Safety net: a ready task that was not staffed when it became ready (the agent it is meant for was busy
        # then, or staffing failed part-way) is picked up here, so it can never be what a mission is stuck on.
        self.schedule(m["id"])
        if self.db.val("SELECT COUNT(*) FROM agents WHERE mission_id=? AND status IN ('running','queued')", m["id"]):
            return
        marker = self._progress_marker(m["id"])
        stall = data.get("stall") or {}
        if stall.get("marker") != marker:
            stall = {"marker": marker, "nudges": 0}
        nudged = False
        for t in self.db.all("SELECT * FROM tasks WHERE mission_id=? AND status='running' AND assignee_agent_id IS NOT NULL", m["id"]):
            if task_data(t).get("workstream") or self._waiting_on_something(t["assignee_agent_id"]):
                nudged = True             # it will be woken without our help
                continue
            tdata, n = self._nudges(t, t["assignee_agent_id"])
            if n < MAX_NUDGES:
                tdata["nudges"] = n + 1
                self.db.update("tasks", t["id"], data=dumps(tdata))
                self._nudge_assignee(t)
                nudged = True
        if nudged:
            return
        if self._inspection_pending(m["id"]):
            # The inspector owns the open work here, so this is not a stalled mission and must not be parked as one.
            # An inspector that will not answer cannot be allowed to hold the report back either: deliver it, and say
            # that it was not checked.
            self._inspection_unavailable(m, f"the inspector did not deliver a verdict, though it was prompted {MAX_NUDGES} times")
            return
        if not m["director_agent_id"]:
            # A solo order: there is nobody between the specialist (or its reviewers) and the lead to prompt.
            if self._hold(m, "stalled", "nobody on it is active and prompts changed nothing"):
                stuck = [r["name"] for r in self.db.all(
                    "SELECT a.name FROM tasks t JOIN agents a ON a.id = t.assignee_agent_id WHERE t.mission_id=? AND "
                    "t.status='running' ORDER BY t.created_at, t.rowid", m["id"])]
                who = ", ".join(stuck) or self.db.val("SELECT name FROM agents WHERE id=?", self._steward(m) or "") or "its specialist"
                self._tell_lead(m, f"Solo order \"{m['title']}\" has gone quiet: {who} did not act on {MAX_NUDGES} prompts and "
                                   f"nobody on it is active. Nothing was cancelled.\n\n{self._board(m['id'])}\n\n"
                                   f"Message {who} to get it moving again, or cancel the mission (and resubmit it as a crew "
                                   "mission if it needs someone to plan around a problem). Tell the user if they are waiting "
                                   "on this work.")
            return
        if self._waiting_on_something(m["director_agent_id"]):
            return
        if stall["nudges"] < MAX_NUDGES:
            stall["nudges"] += 1
            self.store.patch_mission_data(m["id"], emit=False, stall=stall)
            self.store.push(m["director_agent_id"], "nudge",
                            f"No agent on this mission is active and nothing is queued.\n\n{self._board(m['id'])}\n\n"
                            "Decide the next step: plan or re-plan tasks, or call `complete_mission` if the goal is met. If "
                            "you cannot go on without a decision from the user, send the question to `lead` and end your "
                            "turn; the mission then waits until the lead comes back to you.")
        elif self._hold(m, "stalled", "no agent is active and prompts changed nothing"):
            self._tell_lead(m, f"Mission \"{m['title']}\" has gone quiet: no agent is active and its director did not act "
                               f"on {MAX_NUDGES} prompts. Nothing was cancelled.\n\n{self._board(m['id'])}\n\n"
                               "Message the director to get it moving again, or cancel the mission. Tell the user if "
                               "they are waiting on this work.")
