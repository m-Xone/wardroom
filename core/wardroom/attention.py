"""Where the user is needed, across every thread (docs/API.md §1.3, `GET /attention`).

Nothing is stored for this: the list is worked out on request from the tables that already say it. An item is on
it while something waits on the user or happened that they should know about, and leaves it by itself when that is
no longer so:

* `question`     the lead asked something (`ask_user`) and has no answer yet
* `budget`       an open mission is paused at its spending budget until the user raises it
* `stalled`      an open mission has gone quiet: no agent is active and nothing is scheduled to move it
* `error`        an open mission stopped on an error
* `unchecked`    a crew mission's report was delivered without passing its independent check (acceptance state
                 `skipped` or `unavailable`) and the user has not opened the thread since
* `agent_error`  a lead, or an agent of an open mission, stopped on an error (not listed again when its mission
                 already is, as `error`)
* `blocked`      a sandbox asked for a site in the last day and was refused for a reason the user can change
* `goal_plan`    the plan of a goal waits for the user to start it
* `goal_budget`  a goal is paused at its budget until somebody raises it
* `goal_stuck`   nothing is happening on a goal, and prompting its coordinating lead changed nothing
* `ownerless`    a thread's owner has left its namespace: its agents wait until a member takes the thread over
* `unreadable`   something in a namespace cannot be decrypted, so its agents rest (sealing.py)
* `unknown_apps` administrators only: the app host has apps that the database does not know (hosting.py)
* `own_key`      the user's agents wait because of the credential they are to use: there is none, or it does not work (own_keys.py)
* `practice`     administrators: the last practice with the recovery kit is more than a year old (key_care.py)
* `leaving`      administrators: private data of people who left is destroyed within a week (departures.py)
* `hold_released`  the other administrators: somebody released a hold in the last week
* `access_open`  an administrator can read content of the user's namespace now, through the unlock service (unlock/)
* `access_read`  such access ended in the last two weeks; what was read is under Settings, Who read what (supervised.py)
* `emergency_review`  administrators: an emergency unlock that another administrator has to review
* `watch`        the security watch paused an agent, or found something that a person should judge (watch.py). Of an archived thread as well:
                 nobody has said that they are done with this
* `daily_limit`  today's spending has reached the daily limit, so every agent waits until tomorrow or a higher limit
* `daily_soon`   it is close to that, and agents are at work: a last chance to raise it before they pause

Archived threads are left out: archiving a thread is the user saying they are done with it.
"""
from __future__ import annotations

import json

from .crypto import CryptoError, KMSUnavailable
from .db import now
from .goals import stuck
from .orch_common import BUDGET_WARNING, MAX_NUDGES
from .supervised import attention_items
from .watch import finding_obj

# The hold reasons that want the user (a mission waiting for an answer, or one the user paused, is as intended).
HOLD_KINDS = {"budget": "budget", "stalled": "stalled", "error": "error"}
UNCHECKED = ("skipped", "unavailable")
# The refusals a change of policy would fix; the others (a private address, an unknown caller) are not the user's to allow.
FIXABLE = ("host not on the allowlist", "port not allowed", "ip address not listed")
BLOCKED_WINDOW_S = 24 * 3600


def _clip(text: str, n: int = 200) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _seen_after(core, thread_id: str, ts: str | None) -> bool:
    """Whether the user has opened the thread since `ts`. No time is kept of that, only how far they have read, so: the newest message they HAVE read was written at or after `ts`."""
    unread = core.store.unread_of(core.id, thread_id)
    if not unread:
        return True
    last_read = core.db.val("SELECT created_at FROM messages WHERE thread_id=? AND role='agent' ORDER BY seq DESC LIMIT 1 OFFSET ?",
                       thread_id, unread)
    return bool(ts and last_read and last_read >= ts)


UNREADABLE = ("Something here cannot be read, because it was damaged or its key is refused. Agents of this namespace rest until that is put right.")


def attention(core) -> dict:
    try:
        return _attention(core)
    except KMSUnavailable:
        raise
    except CryptoError:          # what else needs the user cannot be told from here, but this does
        item = {"id": "unreadable:", "kind": "unreadable", "thread_id": None, "thread_title": None, "mission_id": None, "agent_id": None,
                "title": "Something cannot be read", "detail": UNREADABLE, "since": None}
        return {"items": [item], "count": 1, "threads": {}}


def _attention(core) -> dict:
    db = core.db
    threads = {t["id"]: t for t in db.all("SELECT id, title FROM threads WHERE archived=0")}
    items: list[dict] = []

    def add(kind: str, thread_id: str, title: str, detail: str, since: str | None, *, key: str,
            mission_id: str | None = None, agent_id: str | None = None, **extra) -> None:
        thread = threads.get(thread_id) if thread_id else None
        items.append({"id": f"{kind}:{key}", "kind": kind, "thread_id": thread_id if thread else None,
                      "thread_title": thread["title"] if thread else None, "mission_id": mission_id,
                      "agent_id": agent_id, "title": title, "detail": _clip(detail), "since": since, **extra})

    for q in core.store.open_questions():
        if q["thread_id"] in threads:
            add("question", q["thread_id"], "A question for you", q["content"], q["created_at"], key=q["id"],
                agent_id=q["agent_id"], message_id=q["id"])

    for f in db.all("SELECT f.*, COALESCE(a.name, f.agent_name) AS name FROM watch_findings f LEFT JOIN agents a ON a.id=f.agent_id WHERE f.status='open' AND (f.held IS NOT NULL OR f.level != 'low') ORDER BY f.created_at"):
        found = finding_obj(db, core.store, f)
        add("watch", f["thread_id"], f"{'The crew of ' if f['held'] == 'crew' else ''}{f['name']} {'is paused' if f['held'] else 'should be looked at'}", found["judged"] or found["words"], f["held_at"] or f["updated_at"],
            key=f["id"], mission_id=f["mission_id"], agent_id=f["agent_id"], finding_id=f["id"], held=f["held"])

    held_on_error: set[str] = set()
    for m in db.all("SELECT * FROM missions WHERE status IN ('queued','running') ORDER BY created_at"):
        if m["thread_id"] not in threads:
            continue
        hold = json.loads(m.get("data") or "{}").get("hold") or {}
        kind = HOLD_KINDS.get(hold.get("reason"))
        if not kind:
            continue
        if kind == "error":
            held_on_error.add(m["id"])
        add(kind, m["thread_id"], m["title"], hold.get("detail") or "", hold.get("since"), key=m["id"], mission_id=m["id"])

    for m in db.all("SELECT * FROM missions WHERE status='done' AND acceptance_state IS NOT NULL ORDER BY finished_at"):
        state = m["acceptance_state"]
        if m["thread_id"] in threads and state in UNCHECKED and not _seen_after(core, m["thread_id"], m["finished_at"]):
            add("unchecked", m["thread_id"], m["title"], state, m["finished_at"], key=m["id"], mission_id=m["id"], state=state)

    for a in db.all("SELECT a.id, a.thread_id, a.mission_id, a.name, a.role, a.error, a.last_active_at, m.status AS mission_status "
                    "FROM agents a LEFT JOIN missions m ON m.id = a.mission_id WHERE a.status='error' ORDER BY a.last_active_at"):
        if a["thread_id"] not in threads or a["mission_id"] in held_on_error:
            continue
        if a["role"] == "lead" or a["mission_status"] in ("queued", "running"):
            add("agent_error", a["thread_id"], a["name"], a["error"] or "", a["last_active_at"], key=a["id"],
                mission_id=a["mission_id"], agent_id=a["id"])

    cutoff = now(-BLOCKED_WINDOW_S)
    for b in core.sandboxes.egress.blocked():
        if b["allowed"] or b["last_ts"] < cutoff or not any(b["reason"].startswith(r) for r in FIXABLE):
            continue
        if b["thread_id"] and b["thread_id"] not in threads:
            continue
        add("blocked", b["thread_id"], b["host"], b["reason"], b["last_ts"], key=b["host"], host=b["host"],
            port=b["port"], count=b["count"])

    for g in db.all("SELECT * FROM goals WHERE status IN ('planning','active')"):
        if g["thread_id"] not in threads:
            continue
        parts = db.val("SELECT COUNT(*) FROM goal_parts WHERE goal_id=?", g["id"])
        if g["status"] == "planning" and g["show_plan"] and parts:
            add("goal_plan", g["thread_id"], g["title"], f"{parts} parts", g["created_at"], key=g["id"], goal_id=g["id"])
        elif g["paused"]:
            add("goal_budget", g["thread_id"], g["title"], f"${g['spent_usd']:.2f} spent of ${g['budget_usd']:.2f}", None, key=g["id"], goal_id=g["id"])
        elif g["nudges"] >= MAX_NUDGES and stuck(db, g):
            add("goal_stuck", g["thread_id"], g["title"], "nobody is working on it", None, key=g["id"], goal_id=g["id"])

    for t in threads.values():
        if core.store.ownerless(t["id"]):
            add("ownerless", t["id"], "This thread has no owner", "Whoever started it has left the namespace, so its agents are paused until a member "
                "takes it over.", None, key=t["id"])

    for namespace_id in core.resting():
        add("unreadable", "", "Agents are resting", UNREADABLE, None, key=namespace_id)

    for r in core.unknown_apps():
        add(r["kind"], "", r["title"], r["detail"], r["since"], key="host")
    problem, words = core.own_key()
    if problem:
        add("own_key", "", "Your agents are waiting for an API key", "", None, key=problem, problem=problem)
        items[-1]["detail"] = words           # whole: it says what to do
    for r in core.reminders():
        add(r["kind"], "", r["title"], r["detail"], r["since"], key=r.get("key", ""))
    for n in attention_items(core):
        add(n["kind"], n["thread_id"], n["title"], n["detail"], n["since"], key=n["key"])
        items[-1]["detail"] = n["detail"]           # whole: names, reason, and what became of the mail

    cap, _ = core.store.daily_cap(core.id)
    spent = core.store.spent_today(core.id)
    if cap and spent >= cap:
        add("daily_limit", "", "The daily spending limit is reached", f"${spent:.2f} spent of ${cap:.2f}", None, key="today",
            spent_usd=round(spent, 4), cap_usd=cap)
    elif cap and spent >= BUDGET_WARNING * cap and core.db.val(
            "SELECT 1 FROM agents a JOIN threads t ON t.id=a.thread_id WHERE t.owner_id=? AND a.status IN ('running','queued') LIMIT 1", core.id):
        add("daily_soon", "", "Close to the daily spending limit", f"${spent:.2f} spent of ${cap:.2f}. Your agents pause when it is reached", None, key="today",
            spent_usd=round(spent, 4), cap_usd=cap)

    by_thread: dict[str, int] = {}
    for item in items:
        if item["thread_id"]:
            by_thread[item["thread_id"]] = by_thread.get(item["thread_id"], 0) + 1
    return {"items": items, "count": len(items), "threads": by_thread}
