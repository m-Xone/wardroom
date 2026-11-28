"""Paging through the feed, and following replies.

A page is a merge of the sources, each read newest first through an index a chunk at a time, so a request reads
about as many rows as it returns however long the history is. Replies are found by asking, for a set of posts,
"which rows could answer these?" and keeping the ones whose own `reply_to` (decided in feed_posts.py) says so.
"""
from __future__ import annotations

import heapq
from dataclasses import dataclass
from typing import Callable, Iterator

from .feed import sort_key
from .feed_lineage import FIRST_LESSON
from .feed_posts import MESSAGES, POSTED, Posts, marks

CHUNK = 80                     # rows read from one source at a time
SCAN_CAP = 1500                # posts one filtered request looks at before answering "there may be more"
NODE_CAP = 4000                # posts of reply threads one request will load
MAX_DEPTH = 200                # replies to replies followed upward

@dataclass(frozen=True)
class Scope:
    thread_id: str | None
    mission_id: str | None
    agent_id: str | None
    types: frozenset[str] | None
    q: str | None
    hidden: frozenset[str]          # archived threads, left out of the view of every thread


class Walk(Posts):
    # ------------------------------------------------------------------ what is asked for
    def scope(self, thread_id: str | None, mission_id: str | None, agent_id: str | None, types: set[str] | None,
              q: str | None) -> Scope:
        """Unknown ids are a 404. A mission or an agent belongs to one thread, so either narrows the read to it."""
        if agent_id:
            thread_id = thread_id or self.store.agent_row(agent_id)["thread_id"]
        if mission_id:
            thread_id = thread_id or self.store.mission_row(mission_id)["thread_id"]
        hidden: frozenset[str] = frozenset()
        if thread_id:
            self.store.thread_row(thread_id)
        else:
            hidden = frozenset(r["id"] for r in self.db.all("SELECT id FROM threads WHERE archived=1"))
        return Scope(thread_id, mission_id, agent_id, frozenset(types) if types else None, q.lower() if q else None, hidden)

    def keep(self, post: dict, scope: Scope) -> bool:
        if post["thread_id"] in scope.hidden or (scope.types and post["type"] not in scope.types):
            return False
        if scope.mission_id and post["mission_id"] != scope.mission_id:
            return False
        if scope.agent_id and post["author"]["agent_id"] != scope.agent_id:
            # not the agent's own post: keep it only if it answers one that is
            parent = self.load([post["reply_to"]]).get(post["reply_to"]) if post["reply_to"] else None
            if not parent or parent["author"]["agent_id"] != scope.agent_id:
                return False
        if scope.q:
            words = [post["body"], post["lead_in"], post["author"]["name"], *(t.get("name") or "" for t in post["to"])]
            if scope.q not in " ".join(w or "" for w in words).lower():
                return False
        return True

    # ------------------------------------------------------------------ one page
    def window(self, scope: Scope, before: tuple | None, after: tuple | None, limit: int) -> tuple:
        """(posts newest first, whether there are more that way, newest (ts, id) covered, oldest covered).

        `before` pages into the past and is exact. `after` returns what is newer than a cursor, oldest of it
        first when there is more than a page: it includes posts with the cursor's own timestamp, because two
        posts written in the same millisecond have no order a reader could have relied on."""
        newer = after is not None
        cursor = after if newer else before
        found: list[dict] = []
        more, edge, scanned = False, None, 0
        for post in heapq.merge(*self.streams(scope, cursor, newer), key=sort_key, reverse=not newer):
            if newer and post["id"] == cursor[1]:
                continue
            if self.keep(post, scope):
                if len(found) == limit:
                    more = True
                    break
                found.append(post)
            scanned += 1
            if scanned >= SCAN_CAP:
                more, edge = True, post         # a rare search: answer with what was found and where to go on from
                break
        if not found and not edge:
            return [], False, None, None
        far = sort_key(edge or found[-1])
        if newer:                                     # never hand back a cursor behind the one that was given
            return found[::-1], more, max(far, cursor), sort_key(found[0]) if found else None
        return found, more, sort_key(found[0]) if found else None, far

    def streams(self, scope: Scope, cursor: tuple | None, newer: bool) -> list[Iterator[dict]]:
        def wanted(*kinds: str) -> bool:
            return not scope.types or bool(scope.types & set(kinds))
        out = []
        if wanted("message"):
            out.append(self._source("SELECT b.*, b.created_at AS _ts, b.id AS _pid FROM bus b WHERE 1=1",
                                    "b.created_at", "b.id", "b.thread_id", self.bus_posts, scope, cursor, newer))
        if wanted("conversation", "question", "mission"):
            out.append(self._source(MESSAGES + POSTED, "m.created_at", "m.id", "m.thread_id", self.message_posts,
                                    scope, cursor, newer))
        if wanted("handoff", "review"):
            out.append(self._tasks(scope, cursor, newer))
        if wanted("mission"):
            out.append(self._source("SELECT *, created_at AS _ts, id || '#start' AS _pid FROM missions WHERE 1=1",
                                    "created_at", "id || '#start'", "thread_id",
                                    lambda rows: self.mission_posts(rows, ("start",)), scope, cursor, newer))
            out.append(self._source("SELECT *, finished_at AS _ts, id || '#end' AS _pid FROM missions "
                                    "WHERE finished_at IS NOT NULL AND status IN ('done','failed','cancelled')",
                                    "finished_at", "id || '#end'", "thread_id",
                                    lambda rows: self.mission_posts(rows, ("end",)), scope, cursor, newer))
        if wanted("succession"):
            out.append(self._source("SELECT *, retired_at AS _ts, id || '#succession' AS _pid FROM agents "
                                    "WHERE retired_at IS NOT NULL AND status='retired'", "retired_at",
                                    "id || '#succession'", "thread_id", self.succession_posts, scope, cursor, newer))
        if wanted("legacy"):
            # A row is the first lesson of one go; the builder returns every legacy of its agent, so keep that one.
            out.append(self._source(FIRST_LESSON, "e.ts", "e.agent_id || '#legacy.' || e.id", "a.thread_id",
                                    lambda rows: [p for p in self.legacy_posts(r["agent_id"] for r in rows)
                                                  if p["id"] in {r["_pid"] for r in rows}], scope, cursor, newer))
        return out

    def _source(self, select: str, ts: str, pid: str, thread: str, build: Callable[[list[dict]], list[dict]],
                scope: Scope, cursor: tuple | None, newer: bool) -> Iterator[dict]:
        """The posts of one table in feed order, read a chunk at a time by (timestamp, post id)."""
        op, way = (">", "ASC") if newer else ("<", "DESC")
        first = True
        while True:
            sql, params = select, []
            if scope.thread_id:
                sql += f" AND {thread}=?"
                params.append(scope.thread_id)
            if cursor and newer and first:
                sql += f" AND {ts} >= ?"
                params.append(cursor[0])
            elif cursor:
                sql += f" AND {ts} {op}= ? AND ({ts} {op} ? OR {pid} {op} ?)"
                params += [cursor[0], cursor[0], cursor[1]]
            rows = self.db.all(f"{sql} ORDER BY {ts} {way}, {pid} {way} LIMIT {CHUNK}", *params)
            yield from sorted(build(rows), key=sort_key, reverse=not newer)
            if len(rows) < CHUNK:
                return
            cursor, first = (rows[-1]["_ts"], rows[-1]["_pid"]), False

    def _tasks(self, scope: Scope, cursor: tuple | None, newer: bool) -> Iterator[dict]:
        """Hand-ins and reviews in feed order. A task row holds several posts, each dated no later than the row's
        `updated_at`, so rows are read most recently updated first and a post is released once no unread row
        could still hold a newer one."""
        base, params = "SELECT * FROM tasks WHERE kind != 'todo'", []
        if scope.thread_id:
            base += " AND thread_id=?"
            params.append(scope.thread_id)
        if newer:
            rows = self.db.all(base + " AND updated_at >= ?", *params, cursor[0])
            yield from sorted((p for p in self.task_posts(rows) if p["ts"] >= cursor[0]), key=sort_key)
            return
        if cursor:
            base += " AND created_at <= ?"
            params.append(cursor[0])
        held: list[dict] = []
        at = None
        while True:
            sql, args = base, list(params)
            if at:
                sql += " AND updated_at <= ? AND (updated_at < ? OR id < ?)"
                args += [at[0], at[0], at[1]]
            rows = self.db.all(f"{sql} ORDER BY updated_at DESC, id DESC LIMIT {CHUNK}", *args)
            held += [p for p in self.task_posts(rows) if not cursor or sort_key(p) < cursor]
            held.sort(key=sort_key, reverse=True)
            if len(rows) < CHUNK:
                yield from held
                return
            at = (rows[-1]["updated_at"], rows[-1]["id"])
            ready = [p for p in held if p["ts"] > at[0]]
            held = held[len(ready):]
            yield from ready

    # ------------------------------------------------------------------ posts by id
    def load(self, ids: list) -> dict[str, dict]:
        """The posts with these ids that exist, by id."""
        asked = [i for i in dict.fromkeys(ids) if isinstance(i, str) and i]
        groups: dict[str, list[str]] = {}
        for post_id in asked:
            if post_id not in self.posts and post_id not in self.missing:
                groups.setdefault(post_id.split("_", 1)[0], []).append(post_id.split("#", 1)[0])
        for prefix, rows in groups.items():
            rows = list(dict.fromkeys(rows))
            if prefix == "bm":
                self.bus_posts(self.db.all(f"SELECT * FROM bus WHERE id IN ({marks(rows)})", *rows))
            elif prefix == "msg":
                self.message_posts(self.message_rows(f"m.id IN ({marks(rows)}) AND {POSTED}", *rows))
            elif prefix == "tk":
                self.task_posts(self.db.all(f"SELECT * FROM tasks WHERE id IN ({marks(rows)})", *rows))
            elif prefix == "mi":
                self.mission_posts(self.db.all(f"SELECT * FROM missions WHERE id IN ({marks(rows)})", *rows))
            elif prefix == "ag":
                self.succession_posts(self.db.all(f"SELECT * FROM agents WHERE id IN ({marks(rows)})", *rows))
                self.legacy_posts(rows)
        self.missing.update(i for i in asked if i not in self.posts)
        return {i: self.posts[i] for i in asked if i in self.posts}

    # ------------------------------------------------------------------ replies
    def children(self, parents: list[dict]) -> list[dict]:
        """The posts that directly answer any of `parents`."""
        ids = {p["id"] for p in parents}
        found: list[dict] = []
        listed = list(ids)
        for start in range(0, len(listed), 400):
            part = listed[start:start + 400]
            found += self.bus_posts(self.db.all(f"SELECT * FROM bus WHERE reply_to IN ({marks(part)})", *part))
            found += self.message_posts(self.message_rows(f"m.reply_to IN ({marks(part)})", *part))
        for p in parents:
            src, tid = p["_src"], p["thread_id"]
            if p["type"] == "question" or (p["type"] == "conversation" and p["author"]["kind"] == "user"):
                found += self._said_after(src)
                asked =p["meta"].get("question", {}).get("meta", {}) if p["type"] == "question" else {}
                if asked.get("status") == "answered":      # its answer: chosen (it names the question), or typed
                    found += self.message_posts(self.message_rows(
                        "m.thread_id=? AND m.seq>? AND m.role='user' AND (m.meta LIKE ? OR m.created_at<=?) "
                        "ORDER BY m.seq LIMIT 40", tid, p["_seq"], f'%"question_id":"{src}"%', asked.get("answered_at") or ""))
            elif p["type"] == "mission" and p["id"] == f"{src}#start":
                found += self.mission_posts([m for m in [self.mission(src)] if m], ("end",))
                # the independent checks of its report, and for a solo order the one task that is the mission
                found += self.task_posts(self.db.all(
                    "SELECT * FROM tasks WHERE mission_id=? AND (kind='acceptance' OR (kind='work' AND key='solo'))", src))
                found += self.message_posts(self.message_rows(
                    f"m.thread_id=? AND m.role='notice' AND m.meta LIKE ? AND {POSTED}", tid, f'%"mission_id":"{src}"%'))
            elif p["type"] == "mission" and p["id"] == f"{src}#end":
                for notice in self.db.all("SELECT id FROM messages WHERE thread_id=? AND role='notice' AND meta LIKE ? "
                                          "AND meta LIKE '%\"kind\":\"mission_finished\"%'", tid, f'%"mission_id":"{src}"%'):
                    found += self._said_after(notice["id"])
                found += self.legacy_posts([(self.mission(src) or {}).get("director_agent_id")])
            elif p["type"] in ("handoff", "review"):
                # the end of a mission follows the check of its report, or in a solo order the hand-in of its one task
                if "acceptance" in p["meta"] or (p["meta"].get("task") or {}).get("key") == "solo":
                    found += self.mission_posts([m for m in [self.mission(p["mission_id"])] if m], ("end",))
                found += self.task_clusters([p["_work"]])[p["_work"]]
                found += self.legacy_posts([p["author"]["agent_id"]])
        seen: set[str] = set()
        return [c for c in found if c["reply_to"] in ids and not (c["id"] in seen or seen.add(c["id"]))]

    def _said_after(self, message_id: str) -> list[dict]:
        """What the lead said that could be answering one message of a conversation: from the moment it was handed
        that message, up to its first reply to something later. (Once the lead has been handed something newer,
        nothing it says afterwards goes back to the older message; and before it was handed this one, nothing it
        said was about it.)"""
        said = self.db.one("SELECT id, thread_id, seq, role, content, meta, created_at FROM messages WHERE id=?", message_id)
        read = said and (said["created_at"] if said["role"] == "agent" else self._read_at(said))
        out: list[dict] = []
        at = said["seq"] if read else None
        while at is not None and len(out) < 400:
            rows = self.message_rows("m.thread_id=? AND m.seq>? AND m.created_at>? AND m.role='agent' ORDER BY m.seq LIMIT 20",
                                     said["thread_id"], at, read)
            posts = self.message_posts(rows)
            out += posts
            at = None if len(rows) < 20 or any(p.get("_anchor_seq", 0) > said["seq"] for p in posts) else rows[-1]["seq"]
        return out

    def decorate(self, posts: list[dict]) -> list[dict]:
        """Work out `root` and `reply_count` for these posts and everything in their threads of replies. Returns
        the context a reader needs beside them: each one's top post and parent, and the first two replies of each
        thread, where those are not among `posts` themselves."""
        self.load([p["reply_to"] for p in posts if p["reply_to"]])
        known: dict[str, dict] = {}
        for post in posts:                               # upward: every ancestor, to the top
            chain: list[dict] = []
            while post["id"] not in known:
                known[post["id"]] = post
                chain.append(post)
                parent = self.load([post["reply_to"]]).get(post["reply_to"]) if post["reply_to"] else None
                if not parent or parent["id"] in {c["id"] for c in chain} or len(chain) > MAX_DEPTH:
                    post["reply_to"] = None              # what it answered is gone: it stands on its own
                    break
                post = parent
        kids: dict[str, list[dict]] = {}
        for post in known.values():
            if post["reply_to"]:
                kids.setdefault(post["reply_to"], []).append(post)
        frontier = list(known.values())
        while frontier and len(known) < NODE_CAP:        # downward: every reply, and replies to those
            fresh = [c for c in self.children(frontier) if c["id"] not in known]
            for child in fresh:
                known[child["id"]] = child
                kids.setdefault(child["reply_to"], []).append(child)
            frontier = fresh
        context: dict[str, dict] = {}
        for top in [p for p in known.values() if not p["reply_to"]]:
            order, stack = [], [(top, 0)]
            while stack:
                post, depth = stack.pop()
                post["root"], post["_depth"] = top["id"], depth
                order.append(post)
                stack += [(c, depth + 1) for c in kids.get(post["id"], [])]
            for post in reversed(order):                 # children are counted before their parents
                post["reply_count"] = sum(c["reply_count"] + 1 for c in kids.get(post["id"], []))
            first = sorted(order[1:], key=lambda p: (p["ts"], p["_depth"], p["id"]))[:2]
            context.update((p["id"], p) for p in [top, *first])
        mine = {p["id"] for p in posts}
        for post in posts:
            if post["reply_to"]:
                context[post["reply_to"]] = known[post["reply_to"]]
        return sorted((p for p in context.values() if p["id"] not in mine), key=sort_key, reverse=True)
