"""Model catalogue: ids, prices (USD per million tokens), context windows, and which optional API features each accepts."""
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
    compaction: bool = True        # the API writes summaries of long sessions (compaction.py)
    window: int = 1_000_000        # tokens a request and its answer may take up together
    long_over: int = 0             # a request with a longer prompt than this is priced ...
    long_times: float = 1.0        # ... at this many times the prices above, all of it; 0 = never


CATALOG: dict[str, Model] = {m.id: m for m in [
    Model("claude-opus-5-5", "Claude Opus 5.5", 4.0, 20.0, 0.20, 5.0, 8.0),
    Model("claude-fable-5-2", "Claude Fable 5.2", 8.0, 40.0, 0.20, 10.0, 16.0),
    Model("claude-sonnet-5-5", "Claude Sonnet 5.5", 2.0, 10.0, 0.10, 2.5, 4.0),
    Model("claude-haiku-5-5", "Claude Haiku 5.5", 0.10, 0.50, 0.01, 0.125, 0.20, fallbacks=False, long_over=100_000, long_times=5.0),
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
    return CATALOG.get(model_id) or PRICE_ONLY.get(model_id) or Model(model_id, model_id, 0, 0, 0, 0, 0, window=200_000)


ANSWER_TOKENS = 64_000         # what one answer may take up (`max_tokens`)
ROUND_TOKENS = 36_000          # ... and what comes back from the tools it calls: more than one result at its longest


def room(model_id: str, wanted: int) -> int:
    """The size at which a session is summarised: what was asked for, or less if the model could not then answer once more
    and take in the results."""
    return min(wanted, get(model_id).window - ANSWER_TOKENS - ROUND_TOKENS)


def family(model_id: str) -> str:
    """'opus' for 'claude-opus-5-5': the family a model belongs to ('' if the id does not say)."""
    parts = model_id.split("-")
    return parts[1] if len(parts) > 2 and parts[0] == "claude" else ""


def billing_id(reported: str | None, requested: str) -> str:
    """The model a request is priced and recorded under. The API's own answer when it names a model we have prices
    for (a refusal fallback served by another model is priced as that model). Otherwise the model that was asked
    for: a custom endpoint may send it under another name, and a gateway may report whatever it likes."""
    return reported if reported and (reported in CATALOG or reported in PRICE_ONLY) else requested


def prompt_tokens(usage: dict) -> int:
    """All the input of one request, whether it came from the prompt cache or not."""
    return sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def _iterations(usage: dict, kind: str) -> list[dict]:
    return [i for i in usage.get("iterations") or [] if isinstance(i, dict) and i.get("type") == kind]


def summary_usage(usage: dict) -> list[dict]:
    """What writing summaries took. The API reports it in `iterations` alone and leaves it out of the totals."""
    return _iterations(usage, "compaction")


def context_tokens(usage: dict) -> tuple[int, int]:
    """(prompt, prompt and answer) of the last time the model was run for this request. A request that searches the web
    runs it several times, and its totals are the sum of them all, which is not how large the session is."""
    last = ([i for i in usage.get("iterations") or [] if isinstance(i, dict) and i.get("type") in ("message", "fallback_message")] or [usage])[-1]
    prompt = prompt_tokens(last)
    return prompt, prompt + int(last.get("output_tokens") or 0)


def cost_usd(model_id: str, usage: dict) -> float:
    """What a request cost at list prices, the summaries written in it included."""
    m, turns = get(model_id), _iterations(usage, "message")
    # One by one only where that matters and the list is the whole story: with a refusal fallback in it, it is not.
    each = turns if m.long_over and len(turns) > 1 and len(turns) + len(summary_usage(usage)) == len(usage["iterations"]) else [usage]
    return sum(_priced(m, part) for part in (*each, *summary_usage(usage)))


def _priced(m: Model, usage: dict) -> float:
    creation = usage.get("cache_creation") or {}
    write_1h = creation.get("ephemeral_1h_input_tokens") or 0
    write_total = usage.get("cache_creation_input_tokens") or 0
    write_5m = max(write_total - write_1h, 0)
    times = m.long_times if m.long_over and prompt_tokens(usage) > m.long_over else 1.0
    return times * (
        (usage.get("input_tokens") or 0) * m.input
        + (usage.get("output_tokens") or 0) * m.output
        + (usage.get("cache_read_input_tokens") or 0) * m.cache_read
        + write_5m * m.cache_write_5m
        + write_1h * m.cache_write_1h
    ) / 1_000_000
