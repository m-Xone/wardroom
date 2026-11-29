"""Guards shared by every core test.

Wardroom can read Claude Code's settings file, and can set variables in its own process (wardroom/endpoint.py).
No test may come near the real settings file of the machine it runs on, and no test may leave a variable behind
for the next one. Both are made true here, for every test, rather than left to each test to remember.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import api, procenv  # noqa: E402


@pytest.fixture(scope="session")
def _no_claude_config(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("no-claude-config")


@pytest.fixture(autouse=True)
def _own_environment(monkeypatch, _no_claude_config):
    # Where Claude Code's settings would be looked for by default: an empty folder made for this test run, never
    # the home directory of whoever runs the tests. A test that wants a file there says where itself.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(_no_claude_config))
    monkeypatch.setattr(api, "AUTH_REQUIRED", False)       # test_access.py turns it back on
    yield
    procenv.restore_all()       # runs before monkeypatch puts its own changes back
