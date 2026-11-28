"""Lineage as posts: an agent handing its seat over, and the lessons an agent leaves behind.

An agent is asked what to pass on each time a piece of its work settles (once per task; a director once for its
mission), so one agent may leave lessons several times. Each time is one post: the lessons it created together,
which is to say within a couple of seconds of one another. It answers what the agent had last handed in or judged
by then: the hand-in of the task that had just settled, a reviewer's or an inspector's verdict, or for a director
the report that closed its mission.

This is the half of `Posts` (feed_posts.py) that reads `agents` and `memory_events`; a mixin to keep files small.
"""
from __future__ import annotations

import re
from typing import Iterable

from . import prompts
from .db import parse_ts

FINISHED = ("done", "failed", "cancelled")
TOGETHER = 2.0                 # seconds: lessons created no further apart than this were left in one go
# feed_walk.py pages through the first lesson of each go with the same rule, in SQL.
LESSONS = ("SELECT e.id AS event_id, e.agent_id, e.ts, m.id AS memory_id, m.title, m.scope FROM memory_events e "
           "JOIN memory m ON m.id = e.memory_id WHERE e.op='created' AND m.kind='lesson' AND e.agent_id IN ({marks}) "
           "ORDER BY e.id")
FIRST_LESSON = (
    "SELECT e.agent_id, e.ts AS _ts, e.agent_id || '#legacy.' || e.id AS _pid FROM memory_events e "
    "JOIN memory m ON m.id = e.memory_id JOIN agents a ON a.id = e.agent_id "
    "WHERE e.op='created' AND m.kind='lesson' AND NOT EXISTS (SELECT 1 FROM memory_events p "
    "JOIN memory pm ON pm.id = p.memory_id WHERE p.agent_id = e.agent_id AND p.op='created' AND pm.kind='lesson' "
    f"AND p.id < e.id AND p.ts >= strftime('%Y-%m-%dT%H:%M:%fZ', e.ts, '-{TOGETHER} seconds'))")


def plain(text: str | None) -> str:
    """One line of plain text made safe to set inside Markdown ("<mission id>" must not be read as a tag)."""
    return re.sub(r"<(?=[A-Za-z/!?])", "&lt;", " ".join((text or "").split()))


class LineagePosts:
    # ------------------------------------------------------------------ agents -> succession
    def succession_posts(self, rows: list[dict]) -> list[dict]:
        self.agents([r["heir_id"] for r in rows])
        out = []
        for r in rows:
            self._agents[r["id"]] = r
            heir = self.agent(r["heir_id"])
            if r["status"] != "retired" or not r["retired_at"] or not heir:
                continue
            body = r["testament"] or "Left no testament: the seat was handed over from the system's records."
            out.append(self.make(f"{r['id']}#succession", "succession", r["retired_at"], r["thread_id"],
                                 self.author(r["id"]), body, src=r["id"], mission_id=r["mission_id"],
                                 lead_in=f"Handed over to {heir['name']}",
                                 meta={"heir": self.addressee(heir["id"]), "forced": not r["testament"]}))
        return out

    # ------------------------------------------------------------------ memory_events -> legacy
    def legacy_posts(self, agent_ids: Iterable[str]) -> list[dict]:
        """Every legacy post of these agents: one for each time an agent left lessons."""
        ids = [i for i in dict.fromkeys(agent_ids) if i]
        if not ids:
            return []
        self.agents(ids)
        marks = ",".join("?" * len(ids))
        goes: dict[str, list[list[dict]]] = {}           # agent -> its lessons, grouped by the go they were left in
        for row in self.db.all(LESSONS.format(marks=marks), *ids):
            mine = goes.setdefault(row["agent_id"], [])
            last = mine[-1][-1] if mine else None
            if last and (parse_ts(row["ts"]) - parse_ts(last["ts"])).total_seconds() <= TOGETHER:
                mine[-1].append(row)
            else:
                mine.append([row])
        out = []
        for agent_id, groups in goes.items():
            agent = self.agent(agent_id)
            if not agent:
                continue                                 # its thread was deleted: the lessons stay, the posts go
            role = prompts.role_label(agent["role"]).lower()
            where = {"thread": " (for this thread)", "mission": " (for this mission)"}
            for lessons in groups:
                ts, n = lessons[0]["ts"], len(lessons)
                # The titles, as a list; what each lesson says is in Lineage. They are plain text set into Markdown.
                body = "\n".join(f"- {plain(x['title'])}{where.get(x['scope'], '')}" for x in lessons)
                out.append(self.make(
                    f"{agent_id}#legacy.{lessons[0]['event_id']}", "legacy", ts, agent["thread_id"], self.author(agent_id),
                    body, src=agent_id, mission_id=agent["mission_id"], reply_to=self._handed_in(agent, ts),
                    lead_in=f"Left {n} lesson{'' if n == 1 else 's'} for future {role}s",
                    meta={"role": agent["role"], "lessons": [{"id": x["memory_id"], "title": x["title"],
                                                              "scope": x["scope"]} for x in lessons]}))
        return out

    def _handed_in(self, agent: dict, ts: str) -> str | None:
        """What a legacy answers: the last thing its author had handed in or judged by then, whichever of its tasks
        that was (an agent may hold several in a row, and a reviewer several rounds). For a director it is the
        report that closed its mission. None when there is no such post: the legacy then stands on its own."""
        tasks = self.db.all("SELECT id, kind, review_of FROM tasks WHERE assignee_agent_id=? OR id=?",
                            agent["id"], agent["task_id"] or "")
        works = [t["review_of"] if t["kind"] == "review" and t["review_of"] else t["id"] for t in tasks]
        mine = [p for posts in self.task_clusters(works).values() for p in posts
                if p["author"]["agent_id"] == agent["id"] and p["ts"] <= ts]
        if mine:
            return max(mine, key=lambda p: (p["ts"], p["id"]))["id"]
        if agent["mission_id"]:
            m = self.mission(agent["mission_id"])
            if m and m["director_agent_id"] == agent["id"] and m["status"] in FINISHED and (m["finished_at"] or "~") <= ts:
                return f"{m['id']}#end"
        return None
