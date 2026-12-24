"""Test setup: make the ``stoa`` package importable and run ``async def`` tests without plugins."""

from __future__ import annotations

import asyncio
import inspect
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# The app host looks up the name of its machine at every trial of its walls (stoa/walls.py). Where no name server knows that
# name, as on GitHub's Macs, it takes 35 seconds each time, and the tests of hosted apps half an hour.
socket.gethostname = lambda: "localhost"


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> bool | None:
    if not inspect.iscoroutinefunction(pyfuncitem.obj):
        return None
    arguments = {name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames}
    asyncio.run(pyfuncitem.obj(**arguments))
    return True
