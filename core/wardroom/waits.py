"""Waiting for an event or a time, whichever comes first, in a way that a cancellation always ends.

On Python 3.11 `asyncio.wait_for` can lose a cancellation that arrives just as what it waits for is done (fixed in 3.12):
a loop of `wait_for(event.wait(), t)` then never ends, and whoever cancelled it waits for ever (seen as a hang at shutdown).
`asyncio.wait` does not swallow a cancellation of the caller.
"""

from __future__ import annotations

import asyncio


async def event_or_time(event: asyncio.Event, seconds: float) -> bool:
    """True if the event was set within `seconds`."""
    waiter = asyncio.ensure_future(event.wait())
    try:
        done, _ = await asyncio.wait({waiter}, timeout=seconds)
        return bool(done)
    finally:
        waiter.cancel()
