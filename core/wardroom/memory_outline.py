"""The shape of memory at a glance: how many items live at each level, for the Memory page's outline.

`GET /api/memory` returns at most 500 items, so an interface cannot count levels from it. This is the count, made
in the database, in the same partition the interface shows:

  about_you   global memories: facts and preferences every agent is told
  notes       global notes: longer documents shared by every thread
  families    lessons of one role, everywhere, per role
  threads     everything that belongs to one thread: its own items, and each mission's working knowledge

Every item is counted in exactly one of the four, so they add up to `total`.
"""
from __future__ import annotations

from . import prompts
from .db import DB

STATUSES = ("active", "retired")


def memory_outline(db: DB, status: str = "active") -> dict:
    if status not in STATUSES:
        raise ValueError("status must be 'active' or 'retired'")
    totals = {r["status"]: r["n"] for r in db.all("SELECT status, COUNT(*) AS n FROM memory GROUP BY status")}
    rows = db.all("SELECT scope, kind, role, thread_id, mission_id, COUNT(*) AS n FROM memory WHERE status=? "
                  "GROUP BY scope, kind, role, thread_id, mission_id", status)
    about_you = notes = 0
    by_role: dict[str, int] = {}
    by_thread: dict[str, dict] = {}
    for r in rows:
        if r["scope"] == "global":
            if r["kind"] == "note":
                notes += r["n"]
            else:
                about_you += r["n"]
        elif r["scope"] == "family":
            role = r["role"] or ""
            by_role[role] = by_role.get(role, 0) + r["n"]
        else:                                   # thread and mission items both belong to a thread
            thread = by_thread.setdefault(r["thread_id"] or "", {"own": 0, "missions": {}})
            if r["scope"] == "mission":
                mission_id = r["mission_id"] or ""
                thread["missions"][mission_id] = thread["missions"].get(mission_id, 0) + r["n"]
            else:
                thread["own"] += r["n"]

    catalogue = ["lead", *prompts.ROLES]
    roles = [role for role in catalogue if role in by_role] + sorted(set(by_role) - set(catalogue))
    families = [{"role": role, "label": prompts.role_label(role), "count": by_role[role]} for role in roles]

    threads = []
    known = {t["id"]: t for t in db.all("SELECT id, title, archived, updated_at FROM threads")} if by_thread else {}
    missions = {m["id"]: m for m in db.all("SELECT id, title, status, created_at FROM missions")} if by_thread else {}
    for thread_id, found in by_thread.items():
        thread = known.get(thread_id)
        listed = [{"mission_id": mission_id, "title": missions[mission_id]["title"] if mission_id in missions else None,
                   "status": missions[mission_id]["status"] if mission_id in missions else None, "count": n}
                  for mission_id, n in found["missions"].items()]
        listed.sort(key=lambda m: (missions[m["mission_id"]]["created_at"] if m["mission_id"] in missions else "", m["mission_id"]))
        threads.append({"thread_id": thread_id, "title": thread["title"] if thread else None,
                        "archived": bool(thread["archived"]) if thread else False,
                        "count": found["own"] + sum(found["missions"].values()), "own": found["own"],
                        "missions": listed, "_at": thread["updated_at"] if thread else ""})
    threads.sort(key=lambda t: (t["_at"], t["thread_id"]), reverse=True)        # most recently active thread first
    for t in threads:
        del t["_at"]

    return {"status": status, "total": sum(r["n"] for r in rows),
            "active": totals.get("active", 0), "retired": totals.get("retired", 0),
            "about_you": about_you, "notes": notes,
            "families": {"count": sum(by_role.values()), "roles": families},
            "threads": {"count": sum(t["count"] for t in threads), "threads": threads}}
