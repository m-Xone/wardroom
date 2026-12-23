"""A loop that waits on an event ends when it is cancelled, also when the cancellation comes just as the event is set (waits.py)."""

import asyncio

from wardroom.waits import event_or_time


def test_a_cancellation_that_comes_as_the_event_is_set_is_not_lost():
    async def scenario():
        for _ in range(200):
            event = asyncio.Event()
            rounds = 0

            async def loop():
                nonlocal rounds
                while True:
                    rounds += 1
                    await event_or_time(event, 5)
                    event.clear()

            task = asyncio.create_task(loop())
            await asyncio.sleep(0)
            event.set()                     # the waiter is woken ...
            task.cancel()                   # ... and cancelled in the same moment
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
            assert task.cancelled()

    asyncio.run(scenario())


def test_it_says_whether_the_event_came():
    async def scenario():
        event = asyncio.Event()
        assert await event_or_time(event, 0.01) is False
        event.set()
        assert await event_or_time(event, 1) is True

    asyncio.run(scenario())
