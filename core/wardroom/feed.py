"""The feed: the activity mission control shows, read as a conversation between colleagues.

Nothing is stored as a post. Posts are built on request from the tables that already record what happened (bus,
messages, tasks, missions, agents, memory_events): feed_posts.py says how each row reads as a post and what it
answers, feed_walk.py pages through them and follows replies. This module holds the two things that are decided
when a row is WRITTEN, and the `Feed` object the API calls:

  * `reply_target`: which earlier message a bus message answers. One rule, applied by the store when the message
    is written and never by a model. A reply filed under the wrong message is worse than no threading, so the
    rule only links what is unambiguous.
  * `note_handoff`: the record of every hand-in of a task. A task row keeps only its latest result; the feed
    shows each attempt as its own post, so the earlier ones are kept (clipped) in the task's `data`.
"""
from __future__ import annotations

import base64
import json
import logging
from typing import TYPE_CHECKING, Any

from .db import DB, NotFound, dumps

if TYPE_CHECKING:
    from .app import App

BODY_MAX = 4000                # characters of a post's body
LOOK_BACK = 200                # bus messages of a thread and mission considered when looking for what one answers
HANDOFFS_KEPT = 12             # hand-ins remembered per task
TYPES = ("message", "conversation", "question", "handoff", "review", "mission", "succession", "legacy")


def clip(text: str | None, limit: int = BODY_MAX) -> tuple[str, bool]:
    text = text or ""
    return (text, False) if len(text) <= limit else (text[:limit], True)


# ====================================================================== threading of bus messages
def reaches(message: dict, agent: dict, lead_id: str | None, director_id: str | None) -> bool:
    """Whether `agent` ({id, role, mission_id}) was a recipient of the bus row `message`: addressed directly, as
    the thread's lead, as the mission's director, by role, or by a broadcast to the mission's crew."""
    to = message["to_addr"]
    if message["from_agent_id"] == agent["id"]:
        return False
    if to == agent["id"]:
        return True
    if to == "lead":
        return agent["id"] == lead_id
    if to == "director":
        return agent["id"] == director_id
    on_mission = bool(agent.get("mission_id")) and agent["mission_id"] == message["mission_id"]
    if to == "all":
        return on_mission
    if to.startswith("role:"):
        return on_mission and agent.get("role") == to[5:]
    return False


def reply_target(history: list[dict], sender: dict | None, recipient: dict | None, mission_id: str | None,
                 lead_id: str | None = None, director_id: str | None = None) -> str | None:
    """The id of the bus message that a new message from `sender` to `recipient` answers, or None.

    `history` is the thread's earlier bus rows, oldest first ({id, mission_id, from_agent_id, to_addr}, and
    `unread: True` on one the sender has been sent but not yet handed: it is still in its queue).
    `sender` and `recipient` are {id, role, mission_id}; `recipient` is None when the new message has no single
    addressee (a broadcast, a role), and such a message answers nothing.

    The answer is the most recent earlier message of the same mission that the recipient sent and the sender
    received and has read, unless the sender has already sent the recipient something since: then the question
    has had its answer and this is a new topic. Pure: it reads nothing but its arguments.
    """
    if not sender or not recipient or sender["id"] == recipient["id"]:
        return None
    for m in reversed(history):
        if m["mission_id"] != mission_id:
            continue
        if m["from_agent_id"] == sender["id"] and reaches(m, recipient, lead_id, director_id):
            return None
        if m["from_agent_id"] == recipient["id"] and reaches(m, sender, lead_id, director_id) and not m.get("unread"):
            return m["id"]
    return None


def bus_reply_to(db: DB, thread_id: str, mission_id: str | None, from_agent_id: str | None, to_addr: str) -> str | None:
    """What a message about to be written answers. Never raises: threading is a nicety of the feed, and a fault
    in it must not stand between an agent and the message it is sending."""
    try:
        return _bus_reply_to(db, thread_id, mission_id, from_agent_id, to_addr)
    except Exception:
        logging.getLogger("wardroom").exception("could not work out what a bus message answers; filing it as a new topic")
        return None


def _bus_reply_to(db: DB, thread_id: str, mission_id: str | None, from_agent_id: str | None, to_addr: str) -> str | None:
    """Gather what `reply_target` needs, and ask it.

    "The same mission" means the mission the exchange belongs to. A crew member's messages carry its own mission.
    The lead belongs to none, and a message it sends is filed under whichever mission was most recent, so what the
    lead says to a crew member counts as part of that member's mission, here and in the history."""
    if not from_agent_id:
        return None                                   # the user: nothing on the bus is addressed to them
    facts = "SELECT id, role, mission_id FROM agents WHERE id=?"
    sender = db.one(facts, from_agent_id)
    lead_id = db.val("SELECT lead_agent_id FROM threads WHERE id=?", thread_id)
    directors = {r["id"]: r["director_agent_id"] for r in db.all(
        "SELECT id, director_agent_id FROM missions WHERE thread_id=?", thread_id)}
    single = lead_id if to_addr == "lead" else directors.get(mission_id) if to_addr == "director" else to_addr
    recipient = db.one(facts, single) if single and single != "all" and not single.startswith("role:") else None
    if not sender or not recipient:
        return None
    crew = {r["id"]: r["mission_id"] for r in db.all(
        "SELECT id, mission_id FROM agents WHERE thread_id=? AND mission_id IS NOT NULL", thread_id)}
    rows = db.all("SELECT id, mission_id, from_agent_id, to_addr, body FROM bus WHERE thread_id=? AND from_agent_id IN (?, ?) "
                  "ORDER BY created_at DESC, rowid DESC LIMIT ?", thread_id, sender["id"], recipient["id"], LOOK_BACK)
    # What the sender has been sent and not yet handed: it is writing without having read those, so it cannot be
    # answering them. (Its queue is handed over between model calls, never during the one it is sending from.)
    waiting = set()
    for item in db.all("SELECT body, data FROM inbox WHERE agent_id=? AND delivered_at IS NULL AND kind='message'", sender["id"]):
        try:
            waiting.add((json.loads(item["data"] or "{}").get("from_agent_id"), item["body"]))
        except (ValueError, AttributeError):
            continue
    for row in rows:
        row["mission_id"] = crew.get(row["from_agent_id"]) or crew.get(row["to_addr"]) or row["mission_id"]
        row["unread"] = (row["from_agent_id"], row["body"]) in waiting
    mission_id = sender["mission_id"] or recipient["mission_id"] or mission_id
    return reply_target(rows[::-1], sender, recipient, mission_id, lead_id, directors.get(mission_id))


def outside_reply_to(db: DB, from_agent_id: str | None, to_addr: str) -> str | None:
    """The same, for a message to an agent of another thread: the last one it sent the sender, unless the sender has
    already written back since."""
    last = db.one("SELECT id, from_agent_id FROM bus WHERE other_thread_id IS NOT NULL AND ((from_agent_id=? AND to_addr=?) OR (from_agent_id=? AND to_addr=?)) "
                  "ORDER BY created_at DESC, rowid DESC LIMIT 1", from_agent_id, to_addr, to_addr, from_agent_id)
    return last["id"] if last and last["from_agent_id"] == to_addr else None


# ====================================================================== the record of hand-ins
def note_handoff(db: DB, task_id: str, fields: dict, stamp: str) -> dict:
    """Called by `Store.set_task` with the fields it is about to write. When they carry a result (a specialist
    handing in, a reviewer submitting) the hand-in is added to the task's `data.handoffs`:
    [{attempt, ts, agent_id, status}], oldest first. The latest entry's text is the row's `result`; an earlier
    entry is given the text it had (`body`, clipped) at the moment the row is about to lose it. Never raises:
    whatever is wrong with the record, the task is still written exactly as the caller asked."""
    if fields.get("result") is None:
        return fields
    try:
        return _note_handoff(db, task_id, fields, stamp)
    except Exception:
        logging.getLogger("wardroom").exception("could not record the hand-in of task %s for the feed", task_id)
        return fields


def _note_handoff(db: DB, task_id: str, fields: dict, stamp: str) -> dict:
    row = db.one("SELECT kind, attempt, assignee_agent_id, status, result, data FROM tasks WHERE id=?", task_id)
    if not row or row["kind"] == "todo":
        return fields
    data = json.loads(fields["data"] if isinstance(fields.get("data"), str) else row["data"] or "{}")
    if not isinstance(data, dict):
        return fields
    attempt = fields.get("attempt") or row["attempt"] or 1
    log = [e for e in data.get("handoffs") or [] if isinstance(e, dict)]
    handed_in = next((e for e in log if e.get("attempt") == attempt), None)
    if handed_in and row["status"] != "running":
        # Not a hand-in. A task is handed in from `running`; here something else is rewriting the result of an
        # attempt that is already in (a rejection in review appends its findings to it). The hand-in stays as it
        # was, with the text its author wrote.
        if "body" not in handed_in:
            handed_in["body"], handed_in["truncated"] = clip(row["result"])
        data["handoffs"] = log
        return {**fields, "data": dumps(data)}
    log = [e for e in log if e.get("attempt") != attempt]
    for entry in log:
        if "body" not in entry:
            entry["body"], entry["truncated"] = clip(row["result"])
    log.append({"attempt": attempt, "ts": stamp, "agent_id": fields.get("assignee_agent_id") or row["assignee_agent_id"],
                "status": fields.get("status") or row["status"]})
    data["handoffs"] = log[-HANDOFFS_KEPT:]
    return {**fields, "data": dumps(data)}


# ====================================================================== cursors
def sort_key(post: dict) -> tuple[str, str]:
    return post["ts"], post["id"]


def encode_cursor(ts: str, post_id: str) -> str:
    return base64.urlsafe_b64encode(f"{ts}|{post_id}".encode()).decode().rstrip("=")


def decode_cursor(text: str | None) -> tuple[str, str] | None:
    """An opaque cursor back to (ts, post id). None for no cursor; ValueError (HTTP 400) for one we never issued."""
    if not text:
        return None
    try:
        ts, _, post_id = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode().partition("|")
    except (ValueError, UnicodeDecodeError):
        ts = post_id = ""
    if not ts or not post_id:
        raise ValueError("unknown cursor")
    return ts, post_id


def public(post: dict) -> dict:
    """A post as the API returns it: without the builder's private keys."""
    return {k: v for k, v in post.items() if not k.startswith("_")}


# ====================================================================== the API's entry points
class Feed:
    def __init__(self, app: "App"):
        self.app = app

    def page(self, *, thread_id: str | None = None, mission_id: str | None = None, agent_id: str | None = None,
             types: list[str] | None = None, q: str | None = None, before: str | None = None,
             after: str | None = None, limit: int = 60, ids: list[str] | None = None) -> dict:
        """One page of the feed, newest first. See docs/API.md for the contract."""
        from .feed_walk import Walk
        if before and after:
            raise ValueError("give 'before' or 'after', not both")
        unknown = [t for t in types or [] if t not in TYPES]
        if unknown:
            raise ValueError(f"unknown post type '{unknown[0]}'. Types: {', '.join(TYPES)}")
        walk = Walk(self.app)
        scope = walk.scope(thread_id, mission_id, agent_id, set(types) if types else None, (q or "").strip() or None)
        limit = max(1, min(int(limit), 200))
        if ids is not None:
            posts = sorted(walk.load(ids[:200]).values(), key=sort_key, reverse=True)
            more, top, bottom = False, None, None
        else:
            posts, more, top, bottom = walk.window(scope, decode_cursor(before), decode_cursor(after), limit)
        context = walk.decorate(posts)
        return {"posts": [public(p) for p in posts], "context": [public(p) for p in context], "has_more": more,
                "newest": encode_cursor(*top) if top else after or None,
                "oldest": encode_cursor(*bottom) if bottom else before or None}

    def thread(self, post_id: str) -> dict:
        """The whole thread of replies a post belongs to: its top post, and every reply oldest first."""
        from .feed_walk import Walk
        walk = Walk(self.app)
        post = walk.load([post_id]).get(post_id)
        if not post:
            raise NotFound(f"post {post_id} not found")
        walk.decorate([post])
        root = walk.posts[post["root"]]
        replies = sorted((p for p in walk.posts.values() if p["root"] == root["id"] and p["id"] != root["id"]),
                         key=lambda p: (p["ts"], p["_depth"], p["id"]))
        return {"root": public(root), "replies": [public(p) for p in replies], "focus": post_id}

    def check_reply(self, post_id: Any, thread_id: str) -> str | None:
        """Validate the post a message from the user says it answers. None for no reply; ValueError if it is not
        a post of this thread."""
        if post_id is None or post_id == "":
            return None
        from .feed_walk import Walk
        post = Walk(self.app).load([str(post_id)]).get(str(post_id))
        if not post or post["thread_id"] != thread_id:
            raise ValueError("'reply_to' is not a post in this thread")
        return post["id"]
