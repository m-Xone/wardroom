"""The one way in to the part that runs agents, for everything that is not that part: the web routes and what they call.

What an agent has to do is a row in the database (its inbox, its task, its status) before anything here is called. These calls
only say that there is something to see, or that a turn has to end now. So nothing is lost if one of them does not arrive: the
runtime looks by itself four times a second. The arguments are ids and the answers are plain values, and nobody gets hold of a turn:
that is what lets the agents run in another process some day (docs/SCALE.md). `test_engine.py` holds everybody to it.

The live streams are the other direction, from the agents to the web: `Events.subscribe`.
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from .app import App


class Engine:
    def __init__(self, app: "App"):
        self.app = app

    def poke(self) -> None:
        """There may be something to do: look now."""
        self.app.runtime.poke()

    def interrupt(self, agent_id: str) -> None:
        """End an agent's current turn at the next safe point, if it is in one."""
        self.app.runtime.interrupt(agent_id)

    def user_stop(self, agent_id: str) -> None:
        """The same because a person pressed stop: the watchdog leaves the agent alone until something else wakes it."""
        self.app.runtime.user_stop(agent_id)

    def retry(self, credential: str | None = None) -> None:
        """Agents that stopped on an error go on: all of them, or those whose calls use this credential (`OwnKeys.whose`)."""
        if credential is None:
            self.app.runtime.resume_errors()
        else:
            self.app.runtime.resume_errors(lambda owner: self.app.keys.whose(owner) == credential)

    def credential_changed(self, user_id: str) -> None:
        """This person saved, removed or vouched for a key of their own."""
        self.app.runtime.credential_changed(user_id)

    def at_work(self, agent_ids: Iterable[str]) -> bool:
        """Whether any of them is in a turn."""
        return any(a in self.app.runtime.turns for a in agent_ids)

    async def end_turns(self, agent_ids: Iterable[str]) -> None:
        """Break off their turns and wait until each has unwound completely, because their rows are about to go."""
        turns = [self.app.runtime.turns[a] for a in agent_ids if a in self.app.runtime.turns]
        for task in turns:
            task.cancel()
        if turns:
            await asyncio.gather(*turns, return_exceptions=True)
