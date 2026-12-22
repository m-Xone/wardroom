"""What the whole install uses, for administrators: tokens, how much of what was read came from the prompt cache, and cost.

Numbers and names of people only. It is read from `usage_daily`, which says nothing about what the work was and stays when
a thread is deleted. Days are the machine's own, as they are for the daily limit.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

from . import models
from .db import LOCAL, today
from .own_keys import ORGANIZATION
from .watch import PAYER

if TYPE_CHECKING:
    from .app import App

TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
SUMS = ", ".join(f"COALESCE(SUM({c}),0) AS {c}" for c in ("requests", *TOKENS, "cost_usd"))
MAX_DAYS = 366


def figures(rows: list[dict]) -> dict:
    """Added up. Each row is of one model. `uncached_cost_usd` is what the same tokens would have cost without a cache."""
    out: dict = {k: sum(r[k] for r in rows) for k in ("requests", *TOKENS)}
    out["cost_usd"] = round(sum(r["cost_usd"] for r in rows), 4)
    read = out["input_tokens"] + out["cache_read_tokens"] + out["cache_write_tokens"]
    out["prompt_tokens"] = read
    out["cached_pct"] = round(100 * out["cache_read_tokens"] / read, 1) if read else None
    out["uncached_cost_usd"] = round(sum(
        ((r["input_tokens"] + r["cache_read_tokens"] + r["cache_write_tokens"]) * m.input + r["output_tokens"] * m.output) / 1e6
        for r in rows for m in [models.get(r["model"])]), 4)
    return out


def fleet(core: "App", days: int = 30) -> dict:
    """The last `days` days, today included: in total, by day, by model and by person, with the total of as many days before."""
    days = max(1, min(days, MAX_DAYS))
    last = date.fromisoformat(today())
    first, before = last - timedelta(days=days - 1), last - timedelta(days=2 * days - 1)
    db = core.db

    def rows(by: str, since: date, until: date) -> list[dict]:
        return db.all(f"SELECT {by} AS by_what, model, {SUMS} FROM usage_daily WHERE day >= ? AND day <= ? GROUP BY 1, model", since.isoformat(), until.isoformat())

    def split(by: str) -> dict[str, list[dict]]:
        found: dict[str, list[dict]] = {}
        for r in rows(by, first, last):
            found.setdefault(r["by_what"], []).append(r)
        return found
    # The looks of the security watch are counted by namespace, so that each has its share (watch.py); here they are one line.
    by_day, by_user, by_model = split("day"), split(f"CASE WHEN substr(user_id, 1, {len(PAYER)})='{PAYER}' THEN '{PAYER}' ELSE user_id END"), split("model")
    names = {u["id"]: u for u in db.all("SELECT id, name, email FROM users")}
    people = [{"id": u, "name": "Security watch" if u == PAYER else names.get(u, {}).get("name") or ("You" if u == LOCAL else None), **({"watch": True} if u == PAYER else {}), "email": names.get(u, {}).get("email"), **figures(r)}
              for u, r in by_user.items()]
    # Whose credential paid, by name. On a local install there is only one.
    paid = {"by_credential": sorted(({"name": "The organization" if u == ORGANIZATION else names.get(u, {}).get("name"), "organization": u == ORGANIZATION, **figures(r)}
                                     for u, r in split("paid_by").items()), key=lambda r: (-r["cost_usd"], r["name"] or ""))} if core.store.shared else {}
    states = {r["status"]: r["n"] for r in db.all("SELECT status, COUNT(*) AS n FROM agents WHERE status IN ('running','queued') GROUP BY status")}
    return {
        "days": days, "from": first.isoformat(), "to": last.isoformat(),
        "total": figures([r for each in by_day.values() for r in each]),
        "before": figures(rows("model", before, first - timedelta(days=1))),
        "by_day": [{"day": d, **figures(by_day.get(d, []))} for d in ((first + timedelta(days=n)).isoformat() for n in range(days))],
        "by_model": sorted(({"model": m, "label": models.get(m).label, **figures(r)} for m, r in by_model.items()), key=lambda r: (-r["cost_usd"], r["model"])),
        **paid,
        "people": sorted(people, key=lambda r: (-r["cost_usd"], r["id"])),
        "now": {"running_agents": states.get("running", 0), "queued_agents": states.get("queued", 0),
                "running_missions": db.val("SELECT COUNT(*) FROM missions WHERE status='running'"),
                "queued_missions": db.val("SELECT COUNT(*) FROM missions WHERE status='queued'")}}
