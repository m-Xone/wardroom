"""Basic protection: running agents' code on a Windows PC or a Mac that has no container engine, inside the sandbox of the
operating system itself (tier `basic`).

It is weaker than a container: it shares the machine's kernel, and the operating system decides much of what it covers. So
it is never chosen quietly. The person who uses this machine turns it on in Settings, an install that several people share
never has it, and each time it is about to be relied on it has to show that it holds: a small program is run inside that
tries what must not work. If one attempt succeeds, or cannot be made, the tier is not available and says why.

`SYSTEMS` has the systems this is built for. Each brings:

    check() -> Ready                    made afresh; raises NotSafe
    backend(cfg, ready)                 an object with the methods described in sandbox_backends.py
    clean(cfg)                          if it has one: called once when Wardroom starts, to end what a crash left running
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

if TYPE_CHECKING:
    from .config import Config

SETTING = "basic_protection"


class NotSafe(Exception):
    """This machine cannot offer it, or an attempt to get out of it was not refused. The message is for the user."""


@dataclass
class Ready:
    runtime: str                        # what holds it, in a word or two
    shell: str                          # what a command is written for: powershell | sh
    tools: dict[str, str] = field(default_factory=dict)       # program -> version, as found inside
    limits: str = ""                    # what does not work inside, for agents


@dataclass
class System:
    check: Callable[["Config"], Awaitable[Ready]]
    backend: Callable[["Config", Ready], Any]
    clean: Callable[["Config"], None] | None = None


def _mac():
    from . import basic_mac             # it imports this module
    return basic_mac


SYSTEMS: dict[str, System] = {          # sys.platform as sandbox_detect names it -> how
    "darwin": System(lambda cfg: _mac().check(cfg), lambda cfg, ready: _mac().backend(cfg, ready), lambda cfg: _mac().clean(cfg)),
}


async def check(cfg: "Config", host: str) -> tuple[Ready | None, str]:
    """(Ready, '') or (None, why not). Whatever goes wrong while checking counts as a no."""
    system = SYSTEMS.get(host)
    if system is None:
        return None, "basic protection does not exist for this system"
    try:
        return await system.check(cfg), ""
    except NotSafe as e:
        return None, str(e)
    except Exception as e:
        return None, f"basic protection could not be checked ({e.__class__.__name__}: {e})"
