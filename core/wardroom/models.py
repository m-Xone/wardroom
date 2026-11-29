"""Model catalogue: ids, prices (USD per million tokens), and which optional API features each accepts."""
from __future__ import annotations

from dataclasses import dataclass

EFFORTS = ["low", "medium", "high", "xhigh", "max"]


@dataclass(frozen=True)
class Model:
    id: str
    label: str
    input: float
    output: float
    cache_read: float
    cache_write_5m: float
    cache_write_1h: float
    fallbacks: bool = True         # server-side refusal fallback ("default" routing)
    mid_system: bool = True        # {"role": "system"} messages inside messages[]
    compaction: bool = True        # server-side compaction for unbounded sessions


CATALOG: dict[str, Model] = {m.id: m for m in [
    Model("claude-opus-5-5", "Claude Opus 5.5", 4.0, 20.0, 0.20, 5.0, 8.0),
    Model("claude-fable-5-2", "Claude Fable 5.2", 8.0, 40.0, 0.20, 10.0, 16.0),
    Model("claude-sonnet-5-5", "Claude Sonnet 5.5", 2.0, 10.0, 0.10, 2.5, 4.0),
    Model("claude-haiku-5-5", "Claude Haiku 5.5", 0.10, 0.50, 0.01, 0.125, 0.20, fallbacks=False),
]}

# Not offered for selection, but a refusal fallback can be served by them, so cost tracking needs their prices.
PRICE_ONLY: dict[str, Model] = {m.id: m for m in [
    Model("claude-opus-5", "Claude Opus 5", 5.0, 25.0, 0.50, 6.25, 10.0),
    Model("claude-opus-4-8", "Claude Opus 4.8", 5.0, 25.0, 0.50, 6.25, 10.0),
    Model("claude-sonnet-5", "Claude Sonnet 5", 2.0, 10.0, 0.20, 2.5, 4.0),
]}

DEFAULT_MODEL = "claude-opus-5-5"

# How people actually say it ("switch to sonnet", "use the fast one").
ALIASES = {
    "opus": "claude-opus-5-5", "opus 5.5": "claude-opus-5-5", "opus-5-5": "claude-opus-5-5",
    "fable": "claude-fable-5-2", "fable 5.2": "claude-fable-5-2", "fable-5-2": "claude-fable-5-2",
    "sonnet": "claude-sonnet-5-5", "sonnet 5.5": "claude-sonnet-5-5", "sonnet-5-5": "claude-sonnet-5-5",
    "haiku": "claude-haiku-5-5", "haiku 5.5": "claude-haiku-5-5", "haiku-5-5": "claude-haiku-5-5",
}


def resolve(name: str) -> str | None:
    key = (name or "").strip().lower()
    if key in CATALOG:
        return key
    if key in ALIASES:
        return ALIASES[key]
    key = key.removeprefix("claude").strip(" -")
    return ALIASES.get(key)


def get(model_id: str) -> Model:
    return CATALOG.get(model_id) or PRICE_ONLY.get(model_id) or Model(model_id, model_id, 0, 0, 0, 0, 0)


def family(model_id: str) -> str:
    """'opus' for 'claude-opus-5-5': the family a model belongs to ('' if the id does not say)."""
    parts = model_id.split("-")
    return parts[1] if len(parts) > 2 and parts[0] == "claude" else ""


def billing_id(reported: str | None, requested: str) -> str:
    """The model a request is priced and recorded under. The API's own answer when it names a model we have prices
    for (a refusal fallback served by another model is priced as that model). Otherwise the model that was asked
    for: a custom endpoint may send it under another name, and a gateway may report whatever it likes."""
    return reported if reported and (reported in CATALOG or reported in PRICE_ONLY) else requested


def cost_usd(model_id: str, usage: dict) -> float:
    m = get(model_id)
    creation = usage.get("cache_creation") or {}
    write_1h = creation.get("ephemeral_1h_input_tokens") or 0
    write_total = usage.get("cache_creation_input_tokens") or 0
    write_5m = max(write_total - write_1h, 0)
    return (
        (usage.get("input_tokens") or 0) * m.input
        + (usage.get("output_tokens") or 0) * m.output
        + (usage.get("cache_read_input_tokens") or 0) * m.cache_read
        + write_5m * m.cache_write_5m
        + write_1h * m.cache_write_1h
    ) / 1_000_000
