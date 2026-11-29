"""What the parts of the orchestrator share: its error type, its constants, and a few text helpers.

The orchestrator is one class, `Orchestrator` (orchestrator.py), assembled from mixins so that no file grows past
what can be read in one sitting: reviews.py, acceptance.py, solo.py and watchdog.py. They all import from here, and
orchestrator.py re-exports these names for everything else.
"""
from __future__ import annotations

import json

STALL_SECONDS = 120            # how long a mission may be completely quiet before the watchdog looks at it
TASK_QUIET_SECONDS = 600       # how long one task's assignee may sit still, whatever the rest of the crew is doing
MAX_NUDGES = 3                 # prompts to a stuck assignee or director before giving up on prompting
WAIT_REMINDER_SECONDS = 1800   # an unanswered question to the lead earns it one reminder after this long
BUDGET_WARNING = 0.8           # the director is told when this share of the mission budget is spent
MAX_INSPECTIONS = 2            # independent checks of one mission's report; after that it is delivered as it stands

OPEN_TASK = "status NOT IN ('done','failed','cancelled')"
JUDGING_KINDS = ("review", "acceptance")      # task kinds that end with submit_review instead of complete_task


class OrchestrationError(Exception):
    """Raised for invalid requests by agents; surfaced to them as a tool error they can correct."""


def excerpt(text: str | None, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + f"\n… [truncated, {len(text) - limit} more characters; use get_task for the full text]"


def quoted(text: str | None, limit: int = 6000) -> str:
    """Somebody else's words, set off as a Markdown quotation so they cannot be mistaken for the writer's own."""
    text = (text or "").strip() or "(nothing was written)"
    if len(text) > limit:
        text = text[:limit] + f"\n… [{len(text) - limit} more characters]"
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def task_data(task: dict) -> dict:
    return json.loads(task.get("data") or "{}")


def finish_tool(task: dict) -> str:
    """The tool that hands in a task of this kind."""
    return "submit_review" if task["kind"] in JUDGING_KINDS else "complete_task"
