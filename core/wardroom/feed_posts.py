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
from typing import TYPE_CHECKING, Iterable

from . import prompts
from .feed import clip
from .feed_lineage import LineagePosts
from .feed_tasks import TaskPosts

if TYPE_CHECKING:
    from .app import App

USER = {"kind": "user", "agent_id": None, "name": "You", "role": "user", "generation": None, "status": None}
SYSTEM = {"kind": "system", "agent_id": None, "name": "Wardroom", "role": None, "generation": None, "status": None}
YOU = {"name": "you"}
EVERYONE = {"name": "everyone"}
FINISHED = ("done", "failed", "cancelled")
# What a message from the lead may be answering: something you said, its own question, or the end of a mission
# (whose report it is then relaying). Which of them it is, `Posts._anchor` decides.
ANCHORS = ("SELECT id, thread_id, seq, role, content, meta, created_at FROM messages WHERE thread_id=? AND seq<? AND "
           "(role='user' OR (role='agent' AND kind='question') "
           "OR (role='notice' AND kind='mission_finished')) ORDER BY seq DESC LIMIT ? OFFSET ?")
MESSAGES = (
    "SELECT m.*, m.created_at AS _ts, m.id AS _pid, "
    "CASE WHEN m.role='user' AND m.reply_to IS NULL THEN (SELECT p.id FROM messages p WHERE p.thread_id=m.thread_id "
    "AND p.seq<m.seq AND p.seq>=m.seq-40 AND p.role='agent' AND p.answered_via='message' "
    "AND NOT EXISTS (SELECT 1 FROM messages u WHERE u.thread_id=m.thread_id AND u.seq>p.seq AND u.seq<m.seq "
    "AND u.role='user' AND COALESCE(u.kind,'')!='answer') "
    "ORDER BY p.seq DESC LIMIT 1) END AS closed_id FROM messages m WHERE ")
POSTED = ("(m.role IN ('user','agent') OR (m.role='notice' AND m.kind IN ('mission_hold','mission_resumed')))")


def marks(values: Iterable) -> str:
    return ",".join("?" for _ in values)


def loads(text: str | None) -> dict:
    try:
        value = json.loads(text or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class Posts(TaskPosts, LineagePosts):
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
                if r.get("other_thread_id"):         # an agent of another thread
                    addressed[0]["thread"] = {"id": r["other_thread_id"], "title": (self.thread(r["other_thread_id"]) or {}).get("title") or "another thread"}
            author = self.author(r["from_agent_id"], r["from_name"]) if r["from_agent_id"] else dict(USER, name=r["from_name"] or "You")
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
                out.append(self.make(r["id"], "conversation", r["created_at"], tid,
                                     dict(USER, name=meta["by"]["name"], user_id=meta["by"]["id"]) if meta.get("by") else dict(USER), r["content"],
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
        return {k: obj[k] for k in ("id", "title", "status", "hold", "counts", "spent_usd", "budget_usd", "mode", "role",
                                    "acceptance", "done_when") if k in obj}

    def solo(self, mission_id: str | None) -> bool:
        """Whether a mission is a solo order: one specialist, one task, no director."""
        m = self.mission(mission_id)
        return bool(m) and loads(m["data"]).get("mode") == "solo"

    def mission_posts(self, rows: list[dict], which: tuple[str, ...] = ("start", "end")) -> list[dict]:
        self.agents([r[k] for r in rows for k in ("created_by", "director_agent_id")])
        out = []
        for r in rows:
            self._missions[r["id"]] = r
            meta = {"mission": self.mission_meta(r)}
            solo = loads(r["data"]).get("mode") == "solo"
            title, brief = " ".join(r["title"].split()), r["brief"] or ""
            if "start" in which:
                by = self.author(r["created_by"]) if self.agent(r["created_by"]) else \
                    dict(USER) if r["created_by"] == "user" else dict(SYSTEM)
                opening = "Commissioned a crew"
                if solo:                                 # no crew and no director: the lead sent one specialist
                    role = prompts.role_label(loads(r["data"]).get("role") or "specialist").lower()
                    opening = f"Sent {'an' if role[:1] in 'aeiou' else 'a'} {role} to do this alone"
                repeats = " ".join(brief.split()).startswith(title.rstrip("…"))      # a title cut from the brief itself
                out.append(self.make(f"{r['id']}#start", "mission", r["created_at"], r["thread_id"], by, brief,
                                     src=r["id"], mission_id=r["id"], meta=meta,
                                     lead_in=opening if repeats else f"{opening}: {title}"))
            if "end" in which and r["status"] in FINISHED and r["finished_at"]:
                by, lead_in, body = self._ending(r, meta["mission"], solo, title)
                # It follows what let it out: the last independent check of its report (accepted, sent back for the
                # last time, or impossible to carry out); in a solo order, the specialist's last hand-in. Failing
                # either, the opening post.
                led_to = [c for c in self.task_posts(self.db.all(
                    "SELECT * FROM tasks WHERE mission_id=? AND " + ("kind='work' AND key='solo'" if solo else "kind='acceptance'"),
                    r["id"])) if c["ts"] <= r["finished_at"]]
                after = max(led_to, key=lambda c: (c["ts"], c["id"]))["id"] if led_to else f"{r['id']}#start"
                out.append(self.make(f"{r['id']}#end", "mission", r["finished_at"], r["thread_id"], by, body,
                                     src=r["id"], mission_id=r["id"], meta=meta, lead_in=lead_in, reply_to=after))
        return out

    def _ending(self, r: dict, mission: dict, solo: bool, title: str) -> tuple[dict, str, str]:
        """Who closes a mission in the feed, in what words, and with what text."""
        status, body = r["status"], r["report"] or ""
        if status != "done":
            by, lead_in = dict(SYSTEM), f"{'Could not complete' if status == 'failed' else 'Cancelled'}: {title}"
        elif solo:
            by, lead_in = dict(SYSTEM), "Reported back to the lead"
        else:
            # A report that went out without being accepted says so here, as a check that failed: `skipped` is one
            # the last inspection sent back, `unavailable` one whose inspection could not be carried out.
            check = (mission.get("acceptance") or {}).get("state")
            lead_in = {"skipped": "Delivered without passing its independent check",
                       "unavailable": "Delivered unchecked, because its independent check could not be carried out",
                       }.get(check, "Delivered") + f": {title}"
            by = self.author(r["director_agent_id"]) if r["director_agent_id"] else dict(SYSTEM)
        if solo:
            # The one task of a solo order is the mission: its hand-in already carries the report (or the reason it
            # failed), under the name of the specialist who wrote it. This post only says that it reached the lead.
            task = self.db.one("SELECT assignee_agent_id, result FROM tasks WHERE mission_id=? AND kind='work' AND key='solo' "
                               "ORDER BY created_at, rowid LIMIT 1", r["id"]) or {}
            if status == "done" and task.get("assignee_agent_id"):
                by = self.author(task["assignee_agent_id"])
            if (task.get("result") or "").strip() == body.strip():
                body = ""
        return by, lead_in, body
