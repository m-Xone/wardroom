"""The one place that changes this process's environment variables, and remembers what they were.

Wardroom lets its user set named variables for the service (endpoint.py). They are put into `os.environ`, where
the Anthropic SDK and Python's HTTP stack read what they understand. Two things follow from that, and both live
here because the environment belongs to the process, not to any one object in it:

* the value a variable had before Wardroom overrode it is remembered (in memory only, "was not set" included), so
  that removing the override puts it back;
* programs the service starts (the container engine's command line, and through it sandboxes, the egress proxy and
  previews) are given the environment the service was *started* with: `child_env()`. Nothing set in Settings
  reaches them.
"""
from __future__ import annotations

import os

# name (as the operating system keys it) -> what the process had before the override; None = it was not set
_ORIGINALS: dict[str, str | None] = {}


def _key(name: str) -> str:
    """Windows keeps one variable per name whatever its case, so that is how overrides are keyed there."""
    return name.upper() if os.name == "nt" else name


def set_overrides(desired: dict[str, str]) -> None:
    """Make `desired` the complete set of overridden variables: set each one, and restore every variable that was
    overridden before and is not in it any more."""
    wanted = {_key(name): value for name, value in desired.items()}
    for key in [k for k in _ORIGINALS if k not in wanted]:
        original = _ORIGINALS.pop(key)
        if original is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = original
    for key, value in wanted.items():
        if key not in _ORIGINALS:
            _ORIGINALS[key] = os.environ.get(key)      # remembered the first time a name is overridden
        os.environ[key] = value


def restore_all() -> None:
    """Undo every override: the environment is what the process was started with."""
    set_overrides({})


def overridden(name: str) -> bool:
    return _key(name) in _ORIGINALS


def process_value(name: str) -> str | None:
    """What the process was started with for this name (None = not set), whether or not it is overridden now."""
    key = _key(name)
    return _ORIGINALS[key] if key in _ORIGINALS else os.environ.get(key)


def child_env() -> dict[str, str]:
    """The environment for a program this service starts: the service's own, with every override taken back out."""
    env = dict(os.environ)
    for key, original in _ORIGINALS.items():
        if original is None:
            env.pop(key, None)
        else:
            env[key] = original
    return env
