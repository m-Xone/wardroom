"""What people are told about supervised access to their content (unlock/), as the main server shows it.

The unlock service writes `access_notices`; this reads them through the caller's own view (viewer.py), so a member sees the
notices of the namespaces they are in, and administrators those of emergency unlocks besides. The names of the administrators
who asked and approved are shown: people may know who read their work. What was read is listed with titles where the
reader can see them, which the email cannot do.
"""
from __future__ import annotations

import json
from typing import Any

from .db import now

RECENT_SECONDS = 14 * 86_400      # how long "needs you" keeps an ended access on the list
OF_THREAD = ("messages", "agents", "missions", "tasks", "decisions", "bus")
TITLED = ("memory", "goals", "requests")


def _what(db: Any, table: str, record: str) -> dict:
    """The thread a record belongs to, and a title, as far as the reader can see them."""
    thread = None
    if table == "threads":
        thread = record
    elif table in OF_THREAD:
        thread = db.val(f"SELECT thread_id FROM {table} WHERE id=?", record)
    elif table == "transcript":
        thread = db.val("SELECT thread_id FROM agents WHERE id=?", record.rpartition(":")[0])
    if table in TITLED:
        return {"thread_id": None, "title": db.val(f"SELECT title FROM {table} WHERE id=?", record)}
    return {"thread_id": thread, "title": db.val("SELECT title FROM threads WHERE id=?", thread) if thread else None}


def notices(v: Any, limit: int = 100) -> list[dict]:
    out = []
    for r in v.db.all("SELECT * FROM access_notices ORDER BY at DESC LIMIT ?", limit):
        d = json.loads(r["details"] or "{}")
        mail = json.loads(r["mail"] or "{}")
        opened = [{"table": t, "id": i, "at": at, **_what(v.db, t, i)} for t, i, at in (d.get("opened") or [])[:2000]]
        out.append({"id": r["id"], "kind": r["kind"], "for_admins": r["audience"] == "@admin", "namespace_id": r["namespace_id"], "at": r["at"],
                    "ends_at": r["ends_at"], "ended_at": r["ended_at"], "review_due": r["due_at"], "by": d.get("by"), "approved_by": d.get("approved_by"),
                    "emergency": d.get("emergency", False), "reason": d.get("reason"), "scope": d.get("scope"), "export": d.get("export", False),
                    "held": d.get("held"), "reviewed": d.get("reviewed"), "opened": opened,
                    # what became of the mail to the reader, at each step: "sent", or why not
                    "mail": {moment: said[v.id] for moment, said in mail.items() if v.id in said}})
    return out


def attention_items(v: Any) -> list[dict]:
    """For `attention.py`: access open now, access that ended lately, mail that did not go, and emergency unlocks to review."""
    items, at = [], now()
    recent = now(-RECENT_SECONDS)
    for n in notices(v, 50):
        thread = (n["scope"] or {}).get("thread")
        who = (n["by"] or {}).get("name", "An administrator")
        approved = f", approved by {n['approved_by']['name']}" if n["approved_by"] else ", alone, in an emergency"
        unsent = [said for said in n["mail"].values() if said != "sent"]
        mail = f" {unsent[0]}" if unsent else ""
        if n["for_admins"]:
            if n["kind"] == "emergency":
                late = n["review_due"] and n["review_due"] < at
                items.append({"kind": "emergency_review", "key": n["id"], "title": "An emergency unlock is overdue for review" if late else "An emergency unlock waits for review",
                              "detail": f"{who} opened content alone: {n['reason']}. Another administrator reviews it in the unlock service, by {n['review_due']}.",
                              "since": n["at"], "thread_id": ""})
        elif n["kind"] == "open" and (n["ends_at"] or "") > at:
            items.append({"kind": "access_open", "key": n["id"], "title": "An administrator can read here", "since": n["at"], "thread_id": thread or "",
                          "detail": f"{who}{approved}, until {n['ends_at']}: {n['reason']}.{mail}"})
        elif n["kind"] == "ended" and (n["ended_at"] or "") > recent:
            items.append({"kind": "access_read", "key": n["id"], "title": f"An administrator read {len(n['opened'])} records here", "since": n["ended_at"],
                          "thread_id": thread or "", "detail": f"{who}{approved}: {n['reason']}. Settings, Who read what, lists them.{mail}"})
    return items
