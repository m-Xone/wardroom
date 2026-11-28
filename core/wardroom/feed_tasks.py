"""The task queue as posts: every hand-in of a task, and every review of one.

A work task and its reviews form one small thread:

    hand-in of attempt 1                     (answers nothing: it opens the thread)
      review of attempt 1                    (answers the hand-in it reviewed)
        hand-in of attempt 2                 (answers the review that sent the work back; with several, the latest)
          review of attempt 2 ...

A reviewer may be the same agent in every round (only those who objected look again), and one specialist may hold
several tasks in a row: posts are per task and per attempt, never per agent. A rejection in review closes the task
as failed; the hand-in keeps the text its author wrote and the rejection is the reviewer's post.

Two kinds of task read differently. The one task of a solo order (key `solo`) answers the mission's opening post,
because it is the whole mission. A task of kind `acceptance` is the independent check of a mission's report: one
post by the inspector, a review of the mission itself, also under the opening post.

This is the half of `Posts` (feed_posts.py) that reads the `tasks` table; a mixin only to keep the files small.
Task kinds are an open set: anything else that is neither a review nor a to-do item reads as work.
"""
from __future__ import annotations

import json
import re
from typing import Iterable

HANDED_IN = ("review", "done", "failed")
VERDICT_LINE = re.compile(r"^\s*\*\*Verdict:\s*([\w -]+?)\s*\*\*\s*", re.IGNORECASE)
REVIEW_WORDS = {"approve": "Approved {}", "revise": "Asked for changes to {}", "reject": "Rejected {}"}


def _data(row: dict) -> dict:
    try:
        value = json.loads(row.get("data") or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def task_name(row: dict) -> str:
    """A task as it is named in a sentence: its title, led by its key when that is a plain number ("T3 Build")."""
    title = " ".join((row["title"] or "").split())
    return f"{row['key']} {title}" if re.fullmatch(r"T\d+", row["key"] or "") else title


def review_attempt(row: dict) -> int:
    """Which attempt of its target a review task looked at."""
    attempt = _data(row).get("attempt")
    return attempt if isinstance(attempt, int) and attempt > 0 else 1


def handoff_log(row: dict, reviews: list[dict]) -> list[dict]:
    """Every hand-in of a work task, oldest first: [{attempt, ts, agent_id, status, body, truncated}].

    Normally this is the record `feed.note_handoff` keeps in the task's data. A result that reached the row
    without being recorded (a database written before the record existed) still gets its one post: for the
    attempt the row's result belongs to, dated when its reviews were filed, or when the row last changed."""
    log = sorted((dict(e) for e in _data(row).get("handoffs") or []
                  if isinstance(e, dict) and e.get("ts") and isinstance(e.get("attempt"), int)), key=lambda e: e["attempt"])
    if log and "body" not in log[-1]:
        log[-1]["body"] = row["result"]
    on_row = row["attempt"] if row["status"] in HANDED_IN else row["attempt"] - 1
    if row["result"] is not None and on_row >= 1 and all(e["attempt"] != on_row for e in log):
        filed = [r["created_at"] for r in reviews if review_attempt(r) == on_row]
        log.append({"attempt": on_row, "ts": min(filed + [row["updated_at"]]), "agent_id": row["assignee_agent_id"],
                    "status": row["status"] if row["status"] in HANDED_IN else "review", "body": row["result"]})
        log.sort(key=lambda e: e["attempt"])
    return log


class TaskPosts:
    def task_posts(self, rows: list[dict]) -> list[dict]:
        """The posts that come from exactly these task rows (their threads are built whole, and remembered)."""
        def work_of(r: dict) -> str:
            return r["review_of"] if r["kind"] == "review" and r["review_of"] else r["id"]
        rows = [r for r in rows if r["kind"] != "todo"]
        clusters = self.task_clusters([work_of(r) for r in rows])
        ids = {r["id"] for r in rows}
        return [p for work in dict.fromkeys(work_of(r) for r in rows) for p in clusters.get(work, []) if p["_src"] in ids]

    def task_clusters(self, work_ids: Iterable[str]) -> dict[str, list[dict]]:
        """work task id -> every post of that task and its reviews, linked to one another."""
        asked = [i for i in dict.fromkeys(work_ids) if i]
        want = [i for i in asked if i not in self._clusters]
        for start in range(0, len(want), 300):
            part = want[start:start + 300]
            marks = ",".join("?" * len(part))
            work: dict[str, dict] = {}
            reviews: dict[str, list[dict]] = {}
            for row in self.db.all(f"SELECT * FROM tasks WHERE id IN ({marks}) OR review_of IN ({marks}) "
                                   "ORDER BY created_at, rowid", *part, *part):
                if row["kind"] == "review" and row["review_of"] in part:
                    reviews.setdefault(row["review_of"], []).append(row)
                elif row["kind"] != "todo":
                    work[row["id"]] = row
            for work_id in part:
                self._clusters[work_id] = self._task_thread(work_id, work.get(work_id), reviews.get(work_id, []))
        return {i: self._clusters[i] for i in asked}

    def _check_post(self, t: dict) -> list[dict]:
        """The independent check of a mission's report (a task of kind `acceptance`): the inspector's verdict, as
        a review of the mission itself. It answers the mission's opening post."""
        if t["status"] not in ("done", "failed") or t["result"] is None:
            return []
        data = _data(t)
        entry = (data.get("handoffs") or [{}])[-1]
        entry = entry if isinstance(entry, dict) else {}
        mission = self.mission(t["mission_id"])
        text = t["result"] or ""
        said = VERDICT_LINE.match(text)
        verdict = None if t["status"] == "failed" else str(data.get("verdict") or (said.group(1) if said else "")).lower() or None
        lead_in = {"approve": "Checked the mission independently: accepted",
                   "revise": "Checked the mission independently: sent it back"}.get(
            verdict, "Could not check the mission independently" if t["status"] == "failed" else "Checked the mission independently")
        by = entry.get("agent_id") or t["assignee_agent_id"]
        director = mission["director_agent_id"] if mission else None
        return [self.make(
            t["id"], "review", min(entry.get("ts") or t["updated_at"], t["updated_at"]), t["thread_id"], self.author(by),
            VERDICT_LINE.sub("", text, count=1), src=t["id"], mission_id=t["mission_id"], lead_in=lead_in,
            reply_to=f"{mission['id']}#start" if mission else None, to=[self.addressee(director)] if director else [],
            extra={"_work": t["id"], "_attempt": 1},
            meta={"task": {"id": t["id"], "key": t["key"], "title": t["title"], "kind": t["kind"], "status": t["status"],
                           "attempt": t["attempt"]},
                  "review": {"verdict": verdict}, "acceptance": {"round": data.get("round")}})]

    def _task_thread(self, work_id: str, work: dict | None, reviews: list[dict]) -> list[dict]:
        if work and work["kind"] == "acceptance":
            return self._check_post(work)
        log = handoff_log(work, reviews) if work else []
        logged = {r["id"]: (_data(r).get("handoffs") or [{}])[-1] for r in reviews}
        self.agents([e.get("agent_id") for e in log] + [r["assignee_agent_id"] for r in reviews]
                    + [e.get("agent_id") for e in logged.values() if isinstance(e, dict)])
        handoffs: dict[int, dict] = {}
        name = task_name(work) if work else ""
        for n, e in enumerate(log):
            failed = e.get("status") == "failed"
            lead_in = f"Could not finish {name}" if failed else f"Finished {name}" if n == 0 else f"Revised {name}"
            handoffs[e["attempt"]] = self.make(
                f"{work['id']}#{e['attempt']}", "handoff", min(e["ts"], work["updated_at"]), work["thread_id"],
                self.author(e.get("agent_id") or work["assignee_agent_id"]), e.get("body"), src=work["id"],
                mission_id=work["mission_id"], lead_in=lead_in, truncated=bool(e.get("truncated")),
                extra={"_work": work_id, "_attempt": e["attempt"]},
                meta={"task": {"id": work["id"], "key": work["key"], "title": work["title"], "kind": work["kind"],
                               "status": work["status"], "attempt": e["attempt"]}})
        verdicts: dict[int, list[dict]] = {}
        out = list(handoffs.values())
        for r in reviews:
            if r["status"] not in ("done", "failed") or r["result"] is None:
                continue
            data, entry = _data(r), logged[r["id"]] if isinstance(logged[r["id"]], dict) else {}
            attempt, target = review_attempt(r), handoffs.get(review_attempt(r))
            text = r["result"] or ""
            said = VERDICT_LINE.match(text)
            verdict = None if r["status"] == "failed" else str(data.get("verdict") or (said.group(1) if said else "")).lower() or None
            subject = name or " ".join((r["title"] or "").split())
            lead_in = REVIEW_WORDS[verdict].format(subject) if verdict in REVIEW_WORDS else \
                f"Could not review {subject}" if r["status"] == "failed" else f"Reviewed {subject}"
            about = work or r
            post = self.make(
                r["id"], "review", min(entry.get("ts") or r["updated_at"], r["updated_at"]), r["thread_id"],
                self.author(entry.get("agent_id") or r["assignee_agent_id"]), VERDICT_LINE.sub("", text, count=1),
                src=r["id"], mission_id=r["mission_id"], lead_in=lead_in, reply_to=target["id"] if target else None,
                to=[{k: target["author"][k] for k in ("agent_id", "name", "role")}] if target and target["author"]["agent_id"] else [],
                extra={"_work": work_id, "_attempt": attempt},
                meta={"task": {"id": about["id"], "key": about["key"], "title": about["title"], "kind": about["kind"],
                               "status": about["status"], "attempt": attempt},
                      "review": {"verdict": verdict}})
            out.append(post)
            if verdict and verdict != "approve":
                verdicts.setdefault(attempt, []).append(post)
        attempts = sorted(handoffs)
        if attempts and work["key"] == "solo" and self.solo(work["mission_id"]):
            # A solo order is one task and nothing else: its hand-in answers the post that dispatched it.
            handoffs[attempts[0]]["reply_to"] = f"{work['mission_id']}#start"
        for before, attempt in zip(attempts, attempts[1:]):
            sent_back = verdicts.get(before)
            handoffs[attempt]["reply_to"] = max(sent_back, key=lambda p: (p["ts"], p["id"]))["id"] if sent_back \
                else handoffs[before]["id"]
        return out
