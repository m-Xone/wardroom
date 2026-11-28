"""How each recorded row reads as a post in the feed, and which post it answers.

One `Posts` object serves one request: it caches the agents, threads and missions the builders look up, and
keeps every post it has built by id. Each builder takes raw rows of one table and returns posts:

  bus                     message       what one agent sent another (or you sent an agent)
  messages                conversation  what you and the lead said to each other
                          question      a question the lead put to you
                          mission       a pause at the budget, and you lifting it (the two notices worth a post)
  tasks                   handoff       a specialist handing in a task, once per attempt
                          review        a reviewer's verdict on one hand-in
  missions                mission       the crew being commissioned; the report at the end
  agents                  succession    a retiring agent handing its seat over
  memory_events           legacy        the lessons an agent left for its successors

A post's `reply_to` is decided here and nowhere else; feed_walk.py finds a post's replies by asking these same
builders, so the two directions cannot disagree. Keys that start with "_" are private to the feed modules.
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Iterable

from . import prompts
from .feed import clip
from .feed_tasks import TaskPosts

if TYPE_CHECKING:
    from .app import App

USER = {"kind": "user", "agent_id": None, "name": "You", "role": "user", "generation": None, "status": None}
SYSTEM = {"kind": "system", "agent_id": None, "name": "Wardroom", "role": None, "generation": None, "status": None}
YOU = {"name": "you"}
EVERYONE = {"name": "everyone"}
FINISHED = ("done", "failed", "cancelled")
HANDED_IN = ("review", "done", "failed")
# What a message from the lead may be answering: something you said, its own question, or the end of a mission
# (whose report it is then relaying). Which of them it is, `Posts._anchor` decides.
ANCHORS = ("SELECT id, thread_id, seq, role, content, meta, created_at FROM messages WHERE thread_id=? AND seq<? AND "
           "(role='user' OR (role='agent' AND meta LIKE '%\"kind\":\"question\"%') "
           "OR (role='notice' AND meta LIKE '%\"kind\":\"mission_finished\"%')) ORDER BY seq DESC LIMIT ? OFFSET ?")
MESSAGES = (
    "SELECT m.*, m.created_at AS _ts, m.id AS _pid, "
    "CASE WHEN m.role='user' AND m.reply_to IS NULL THEN (SELECT p.id FROM messages p WHERE p.thread_id=m.thread_id "
    "AND p.seq<m.seq AND p.seq>=m.seq-40 AND p.role='agent' AND p.meta LIKE '%\"via\":\"message\"%' "
    "AND NOT EXISTS (SELECT 1 FROM messages u WHERE u.thread_id=m.thread_id AND u.seq>p.seq AND u.seq<m.seq "
    "AND u.role='user' AND u.meta NOT LIKE '%\"kind\":\"answer\"%') "
    "ORDER BY p.seq DESC LIMIT 1) END AS closed_id FROM messages m WHERE ")
POSTED = ("(m.role IN ('user','agent') OR (m.role='notice' AND (m.meta LIKE '%\"kind\":\"mission_hold\"%' "
          "OR m.meta LIKE '%\"kind\":\"mission_resumed\"%')))")
LESSONS = ("SELECT e.agent_id, e.ts, m.id AS memory_id, m.title, m.content, m.scope FROM memory_events e "
           "JOIN memory m ON m.id = e.memory_id WHERE e.op='created' AND m.kind='lesson' AND e.agent_id IN ({marks}) "
           "ORDER BY e.id")


def marks(values: Iterable) -> str:
    return ",".join("?" for _ in values)


def plain(text: str | None) -> str:
    """One line of plain text made safe to set inside Markdown."""
    return re.sub(r"<(?=[A-Za-z/!?])", "&lt;", " ".join((text or "").split()))


def loads(text: str | None) -> dict:
    try:
        value = json.loads(text or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class Posts(TaskPosts):
    def __init__(self, app: "App"):
        self.db, self.store = app.db, app.store
        self.posts: dict[str, dict] = {}                # every post built in this request
        self.missing: set[str] = set()                  # ids asked for that are not posts
        self._agents: dict[str, dict | None] = {}
        self._threads: dict[str, dict | None] = {}
        self._missions: dict[str, dict | None] = {}
        self._clusters: dict[str, list[dict]] = {}      # work task id -> the posts of that task
        self._seats: dict[tuple, list[dict]] = {}
        self._read: dict[str, str | None] = {}          # message id -> when the lead was handed it

    # ------------------------------------------------------------------ shared lookups
    def _fetch(self, cache: dict, table: str, ids: Iterable) -> None:
        want = [i for i in dict.fromkeys(ids) if i and i not in cache]
        for start in range(0, len(want), 400):
            part = want[start:start + 400]
            for row in self.db.all(f"SELECT * FROM {table} WHERE id IN ({marks(part)})", *part):
                cache[row["id"]] = row
            for i in part:
                cache.setdefault(i, None)

    def agents(self, ids: Iterable) -> None:
        self._fetch(self._agents, "agents", ids)

    def agent(self, agent_id: str | None) -> dict | None:
        self.agents([agent_id])
        return self._agents.get(agent_id) if agent_id else None

    def thread(self, thread_id: str | None) -> dict | None:
        self._fetch(self._threads, "threads", [thread_id])
        return self._threads.get(thread_id) if thread_id else None

    def mission(self, mission_id: str | None) -> dict | None:
        self._fetch(self._missions, "missions", [mission_id])
        return self._missions.get(mission_id) if mission_id else None

    def seat(self, thread_id: str, role: str, ts: str, mission_id: str | None = None) -> str | None:
        """Who held a seat (a thread's lead, a mission's director) when something was said. The agents of a seat
        succeed one another, so it is the last of them that existed by then."""
        key = (thread_id, role, mission_id)
        if key not in self._seats:
            self._seats[key] = self.db.all(
                "SELECT id, created_at FROM agents WHERE thread_id=? AND role=? AND (? IS NULL OR mission_id=?) "
                "ORDER BY created_at, rowid", thread_id, role, mission_id, mission_id)
        holders = self._seats[key]
        by_then = [h for h in holders if h["created_at"] <= ts]
        return (by_then[-1] if by_then else holders[0])["id"] if holders else None

    def author(self, agent_id: str | None, name: str | None = None) -> dict:
        """An agent as the author of a post. One that no longer exists keeps the name the row recorded."""
        row = self.agent(agent_id)
        if not row:
            return {"kind": "agent", "agent_id": None, "name": name or "An agent", "role": None, "generation": None,
                    "status": None} if agent_id else dict(SYSTEM)
        return {"kind": "agent", "agent_id": row["id"], "name": row["name"], "role": row["role"],
                "generation": row["generation"] or 1, "status": row["status"]}

    def addressee(self, agent_id: str | None, name: str | None = None) -> dict:
        row = self.agent(agent_id)
        return {"agent_id": row["id"], "name": row["name"], "role": row["role"]} if row else {"name": name or "an agent"}

    def make(self, post_id: str, kind: str, ts: str, thread_id: str, author: dict, body: str | None = "", *,
             src: str, mission_id: str | None = None, to: list | None = None, lead_in: str = "",
             reply_to: str | None = None, meta: dict | None = None, truncated: bool = False,
             extra: dict | None = None) -> dict:
        """Build a post once: asking for one that already exists in this request returns that same object, so
        every list that holds it sees what is later worked out about it (its root, its replies)."""
        if post_id in self.posts:
            return self.posts[post_id]
        text, cut = clip(body)
        post = {"id": post_id, "type": kind, "ts": ts, "thread_id": thread_id,
                "thread_title": (self.thread(thread_id) or {}).get("title") or "", "mission_id": mission_id,
                "author": author, "to": to or [], "lead_in": lead_in, "body": text, "truncated": cut or bool(truncated),
                "reply_to": reply_to, "root": post_id, "reply_count": 0, "meta": meta or {},
                "_src": src, "_depth": 0, **(extra or {})}
        self.posts[post_id] = post
        return post

    # ------------------------------------------------------------------ bus -> message
    def bus_posts(self, rows: list[dict]) -> list[dict]:
        self.agents([r["from_agent_id"] for r in rows] + [r["to_addr"] for r in rows])
        out = []
        for r in rows:
            to, name = r["to_addr"], r["to_name"]
            if to == "all":
                addressed = [EVERYONE]
            elif to == "lead":
                addressed = [self.addressee(self.seat(r["thread_id"], "lead", r["created_at"]), name)]
            elif to == "director":
                held = self.seat(r["thread_id"], "director", r["created_at"], r["mission_id"]) if r["mission_id"] else None
                addressed = [self.addressee(held, name)]
            elif to.startswith("role:"):
                addressed = [{"name": name, "role": to[5:]}]
            else:
                addressed = [self.addressee(to, name)]
            author = self.author(r["from_agent_id"], r["from_name"]) if r["from_agent_id"] else dict(USER)
            out.append(self.make(r["id"], "message", r["created_at"], r["thread_id"], author, r["body"], src=r["id"],
                                 mission_id=r["mission_id"], to=addressed, reply_to=r.get("reply_to")))
        return out

    # ------------------------------------------------------------------ messages -> conversation, question, mission
    def message_rows(self, where: str, *params) -> list[dict]:
        return self.db.all(MESSAGES + where, *params)

    def _read_at(self, said: dict) -> str | None:
        """When the lead was handed something said in the conversation (a message from you, a mission's report):
        the moment its queue item was delivered. None while it is still waiting in the queue."""
        if said["id"] not in self._read:
            tid, meta = said["thread_id"], loads(said["meta"])
            queued = "SELECT delivered_at, data FROM inbox WHERE thread_id=? AND kind=? AND created_at>=? "
            if said["role"] == "notice":
                rows = self.db.all(queued + "ORDER BY id LIMIT 8", tid, "mission_report", said["created_at"])
                rows = [r for r in rows if loads(r["data"]).get("mission_id") == meta.get("mission_id")]
            elif meta.get("kind") == "answer":
                rows = self.db.all(queued + "AND sender='user' ORDER BY id LIMIT 8", tid, "user_message", said["created_at"])
                rows = [r for r in rows if loads(r["data"]).get("question_id") == meta.get("question_id")]
            else:
                rows = self.db.all(queued + "AND sender='user' AND body=? ORDER BY id LIMIT 1", tid, "user_message",
                                   said["created_at"], said["content"])
            self._read[said["id"]] = rows[0]["delivered_at"] if rows else None
        return self._read[said["id"]]

    def _anchor(self, message: dict) -> dict | None:
        """What a message from the lead answers: the latest thing said before it that the lead had been handed by
        the time it spoke. A message of yours that arrived while the lead was still writing is not what it was
        answering, however close above it sits; nor is a mission report the lead had not read yet."""
        for limit, offset in ((3, 0), (9, 3)):           # nearly always the nearest one; look further back only if not
            found = self.db.all(ANCHORS, message["thread_id"], message["seq"], limit, offset)
            for said in found:
                if said["role"] == "agent":
                    return said                          # its own question: it certainly knew of that
                read = self._read_at(said)
                if read and read < message["created_at"]:
                    return said
            if len(found) < limit:
                break
        return None

    def message_posts(self, rows: list[dict]) -> list[dict]:
        near = [r["closed_id"] for r in rows if r.get("closed_id")]
        related = {r["id"]: r for r in self.db.all(
            f"SELECT id, role, meta FROM messages WHERE id IN ({marks(near)})", *near)} if near else {}
        self.agents([r["agent_id"] for r in rows])
        out = []
        for r in rows:
            meta, tid = loads(r["meta"]), r["thread_id"]
            kind, common = meta.get("kind"), {"src": r["id"], "extra": {"_seq": r["seq"]}}
            if r["role"] == "user":
                parent = r.get("reply_to") or (meta.get("question_id") if kind == "answer" else None)
                asked = loads((related.get(r.get("closed_id")) or {}).get("meta"))
                answer = asked.get("answer") or {}
                # Typed in the conversation while a question was open: the system took it as the answer.
                if not parent and asked.get("kind") == "question" and answer.get("via") == "message" \
                        and answer.get("text") == r["content"][:4000] and (asked.get("answered_at") or "") >= r["created_at"]:
                    parent = r["closed_id"]
                lead = self.seat(tid, "lead", r["created_at"])
                out.append(self.make(r["id"], "conversation", r["created_at"], tid, dict(USER), r["content"],
                                     to=[self.addressee(lead)] if lead else [], reply_to=parent, **common))
            elif r["role"] == "agent" and kind == "question":
                out.append(self.make(r["id"], "question", r["created_at"], tid, self.author(r["agent_id"]), r["content"],
                                     to=[YOU], lead_in="Asked you a question", mission_id=(meta.get("mission_ids") or [None])[0],
                                     meta={"question": self.store.message_obj(r)}, **common))
            elif r["role"] == "agent":
                if r["id"] in self.posts:                # built already in this request: do not look its answer up again
                    out.append(self.posts[r["id"]])
                    continue
                anchor = self._anchor(r)
                parent = mission_id = None
                if anchor and anchor["role"] == "notice":
                    mission_id = loads(anchor["meta"]).get("mission_id")
                    parent = f"{mission_id}#end" if mission_id else None
                elif anchor:
                    parent = anchor["id"]
                out.append(self.make(r["id"], "conversation", r["created_at"], tid, self.author(r["agent_id"]), r["content"],
                                     to=[YOU], reply_to=parent, mission_id=mission_id, src=r["id"],
                                     extra={"_seq": r["seq"], "_anchor_seq": anchor["seq"] if anchor else 0}))
            elif kind in ("mission_hold", "mission_resumed") and self.mission(meta.get("mission_id")):
                m = self.mission(meta["mission_id"])
                detail = {"mission": self.mission_meta(m)}
                if kind == "mission_hold":
                    spent, budget = meta.get("spent_usd"), meta.get("budget_usd")
                    body = f"${spent:.2f} spent of a ${budget:.2f} budget. Nothing was cancelled." \
                        if isinstance(spent, (int, float)) and isinstance(budget, (int, float)) else ""
                    author = self.author(m["director_agent_id"]) if m["director_agent_id"] else dict(SYSTEM)
                    lead_in = "Paused at its budget"
                else:
                    budget = meta.get("budget_usd")
                    lead_in = f"Raised the budget to ${budget:.2f}" if isinstance(budget, (int, float)) and budget else \
                        "Removed the budget limit"
                    body, author = "The crew is carrying on.", dict(USER)
                out.append(self.make(r["id"], "mission", r["created_at"], tid, author, body, lead_in=lead_in,
                                     mission_id=m["id"], reply_to=f"{m['id']}#start", meta=detail, **common))
        return out

    # ------------------------------------------------------------------ missions -> mission
    def mission_meta(self, row: dict) -> dict:
        obj = self.store.mission_obj(row)
        return {k: obj[k] for k in ("id", "title", "status", "hold", "counts", "spent_usd", "budget_usd", "mode",
                                    "acceptance", "done_when") if k in obj}

    def mission_posts(self, rows: list[dict], which: tuple[str, ...] = ("start", "end")) -> list[dict]:
        self.agents([r[k] for r in rows for k in ("created_by", "director_agent_id")])
        out = []
        for r in rows:
            self._missions[r["id"]] = r
            meta = {"mission": self.mission_meta(r)}
            title, brief = " ".join(r["title"].split()), r["brief"] or ""
            if "start" in which:
                by = self.author(r["created_by"]) if self.agent(r["created_by"]) else \
                    dict(USER) if r["created_by"] == "user" else dict(SYSTEM)
                repeats = " ".join(brief.split()).startswith(title.rstrip("…"))      # a title cut from the brief itself
                out.append(self.make(f"{r['id']}#start", "mission", r["created_at"], r["thread_id"], by, brief,
                                     src=r["id"], mission_id=r["id"], meta=meta,
                                     lead_in="Commissioned a crew" if repeats else f"Commissioned a crew: {title}"))
            if "end" in which and r["status"] in FINISHED and r["finished_at"]:
                done = r["status"] == "done"
                by = self.author(r["director_agent_id"]) if done and r["director_agent_id"] else dict(SYSTEM)
                lead_in = {"done": "Delivered", "failed": "Could not complete", "cancelled": "Cancelled"}[r["status"]]
                out.append(self.make(f"{r['id']}#end", "mission", r["finished_at"], r["thread_id"], by, r["report"],
                                     src=r["id"], mission_id=r["id"], meta=meta, lead_in=f"{lead_in}: {title}",
                                     reply_to=f"{r['id']}#start"))
        return out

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
        """One post per agent that has left lessons: all of them, dated when it left the first."""
        ids = [i for i in dict.fromkeys(agent_ids) if i]
        if not ids:
            return []
        self.agents(ids)
        left: dict[str, list[dict]] = {}
        for row in self.db.all(LESSONS.format(marks=marks(ids)), *ids):
            left.setdefault(row["agent_id"], []).append(row)
        out = []
        for agent_id, lessons in left.items():
            agent = self.agent(agent_id)
            if not agent:
                continue                                 # its thread was deleted: the lessons stay, the post goes
            ts = lessons[0]["ts"]
            where = {"thread": " (for this thread)", "mission": " (for this mission)"}
            # The titles, as a list; what each lesson says is in Lineage. They are plain text set into Markdown.
            body = "\n".join(f"- {plain(x['title'])}{where.get(x['scope'], '')}" for x in lessons)
            role = prompts.role_label(agent["role"]).lower()
            n = len(lessons)
            out.append(self.make(f"{agent_id}#legacy", "legacy", ts, agent["thread_id"], self.author(agent_id), body,
                                 src=agent_id, mission_id=agent["mission_id"], reply_to=self._handed_in(agent, ts),
                                 lead_in=f"Left {n} lesson{'' if n == 1 else 's'} for future {role}s",
                                 meta={"role": agent["role"], "lessons": [{"id": x["memory_id"], "title": x["title"],
                                                                           "scope": x["scope"]} for x in lessons]}))
        return out

    def _handed_in(self, agent: dict, ts: str) -> str | None:
        """What a legacy answers: the agent's own latest hand-in or verdict before it, or for a director the
        report that closed its mission."""
        if agent["task_id"]:
            task = self.db.one("SELECT id, kind, review_of FROM tasks WHERE id=?", agent["task_id"])
            if not task:
                return None
            work = task["review_of"] if task["kind"] == "review" and task["review_of"] else task["id"]
            mine = [p for p in self.task_clusters([work]).get(work, [])
                    if p["_src"] == task["id"] and p["author"]["agent_id"] == agent["id"] and p["ts"] <= ts]
            return max(mine, key=lambda p: (p["ts"], p["id"]))["id"] if mine else None
        if agent["role"] == "director" and agent["mission_id"]:
            m = self.mission(agent["mission_id"])
            if m and m["status"] in FINISHED and m["finished_at"] and m["finished_at"] <= ts:
                return f"{m['id']}#end"
        return None
