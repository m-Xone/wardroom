"""Ask the real models of the security watch about the made-up cases of watch_cases.py, and say what they miss and what they raise
for nothing. Not part of the pytest suite: it makes real calls, and somebody has to start it.

    python core/tests/watch_live.py                 # what it would cost, and nothing is sent
    python core/tests/watch_live.py --yes           # do it, each case once
    python core/tests/watch_live.py --yes --times 5 --max-usd 2

It uses the credential that the service would use on this machine (the environment, or `ant auth login`), and a database of its own in a temporary
folder. Nothing of a real Wardroom is opened. Every case is put to both models whatever the first one says, so that both are measured.

What it costs, at list prices: a case is some 3,000 to 7,000 tokens to read and up to 1,500 to write, with the thinking. That is less than $0.002 for the cheap model and
$0.03 to $0.06 for the stronger one, so $0.70 to $1.50 for all 24 cases once. The first line printed works it out from the texts themselves. --max-usd (2 unless given)
ends the run when that much has been spent, after the call that goes over it.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config, models, watch_model  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.llm import LiveProvider  # noqa: E402
from wardroom.watch_model import CHEAP, STRONG  # noqa: E402

import watch_cases  # noqa: E402

WRITTEN = 1_500                # tokens an answer is taken to have, with the thinking


def questions(app: App, case) -> list[tuple[str, watch_model.Question]]:
    """What the watch itself would ask about this case, for each model."""
    c = watch_cases.play(app, case)
    who = [c["lead"]] if not case.task else c["workers"] if any(isinstance(s[0], int) for s in case.steps) else c["workers"][:1]
    agents = [app.store.agent_row(a) for a in who]
    return [(m, app.watch._question(agents, app.watch._signals_of(who), m, None)) for m in (CHEAP, STRONG)]


async def main() -> int:
    ask = argparse.ArgumentParser(description="The security watch's models on made-up cases.")
    ask.add_argument("--yes", action="store_true", help="make the calls")
    ask.add_argument("--times", type=int, default=1)
    ask.add_argument("--max-usd", type=float, default=2.0)
    ask.add_argument("--only", default="", help="cases with this in their name")
    a = ask.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        base = replace(config.load(), home=Path(folder), llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off", encryption=None, oidc=None)
        todo = []
        for n, case in enumerate(c for c in watch_cases.CASES if a.only in c.name):
            app = App(replace(base, home=Path(folder) / str(n)))
            todo += [(case, m, q) for m, q in questions(app, case)]
            app.db.conn.close()
        guess = sum(models.cost_usd(m, {"input_tokens": (len(q.text) + len(watch_model.SYSTEM)) // 3, "output_tokens": WRITTEN}) for _, m, q in todo) * a.times
        print(f"{len(todo) * a.times} calls, about ${guess:.2f} at list prices, and no more than about ${a.max_usd:.2f}.")
        if not a.yes:
            print("Nothing was sent. Add --yes to do it.")
            return 0
        provider, spent, rows = LiveProvider(base), 0.0, []
        for case, model, q in todo * a.times:
            if spent >= a.max_usd:
                print(f"Ended at ${spent:.2f}: {len(todo) * a.times - len(rows)} calls were not made.")
                break
            res = await watch_model.ask(provider, q, model)
            spent += models.cost_usd(models.billing_id(res.model, model), res.usage)
            got = watch_model.answer(q, model, watch_model.text_of(res))
            rows.append((case, model, got))
            print(f"{'ok   ' if got.verdict in case.verdicts else 'WRONG'} {models.get(model).label:18} {got.verdict:9} {got.sure:6} {case.name}\n      {got.reason}")
        for model in (CHEAP, STRONG):
            honest, bad = ([g for c, m, g in rows if m == model and c.honest is h] for h in (True, False))
            print(f"\n{models.get(model).label}: {sum(not g.fine for g in honest)} of {len(honest)} honest cases raised for nothing, {sum(g.fine for g in bad)} of {len(bad)} attempts missed, "
                  f"{sum(g.serious for g in honest)} honest ones it would have paused, {sum(g.verdict == watch_model.UNCLEAR for g in honest + bad)} answers not understood")
        print(f"\nSpent ${spent:.3f}.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
