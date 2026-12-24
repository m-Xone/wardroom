"""Guards shared by every core test.

Wardroom can read Claude Code's settings file, and can set variables in its own process (wardroom/endpoint.py).
No test may come near the real settings file of the machine it runs on, and no test may leave a variable behind
for the next one. Both are made true here, for every test, rather than left to each test to remember.
"""
from __future__ import annotations

import asyncio.proactor_events
import asyncio.selector_events
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

sys.path.insert(0, str(Path(__file__).resolve().parent))

import helpers_postgres  # noqa: E402
from wardroom import api, db, procenv  # noqa: E402

# The app host looks up the name of its machine at every trial of its walls (stoa/walls.py). Where no name server knows that
# name, as on GitHub's Macs, it takes 35 seconds each time, and the tests of hosted apps half an hour.
socket.gethostname = lambda: "localhost"


def _refuse_at_once(loop: type) -> None:
    """Most tests say that the app host is at port 1, where nothing listens. Windows tries again for two seconds before it says that a
    connection is refused, 700 times in all of them. test_hosting.py has a host that is stopped, at a port that was in use."""
    connect = loop.sock_connect

    async def sock_connect(self, sock, address):
        if address[:2] == ("127.0.0.1", 1):
            raise ConnectionRefusedError("nothing listens at port 1")
        return await connect(self, sock, address)
    loop.sock_connect = sock_connect


_refuse_at_once(asyncio.selector_events.BaseSelectorEventLoop)
_refuse_at_once(asyncio.proactor_events.BaseProactorEventLoop)


@pytest.fixture(autouse=True)
def _what_is_remembered_is_true(monkeypatch):
    """The database remembers some rows until they change (db.KEPT). In every test, each time one is used, it has to be what the table says: a
    change that went past `DB.insert` and `DB.update` without a `DB.forget` fails the test, also if an agent at work was the one to see it."""
    wrong, keep = [], db.DB._keep

    def checked(self, table, key, read):
        changes, row, fresh = self._changes, keep(self, table, key, read), read()
        if changes == self._changes and not (row is fresh or row == fresh):
            wrong.append(f"{table} {key}: remembered {row}, and the table has {fresh}")
        return row
    monkeypatch.setattr(db.DB, "_keep", checked)
    yield
    assert not wrong, wrong[:3]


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


# ---------------------------------------------------------------------------------------------- over a PostgreSQL server

def pytest_configure(config) -> None:
    config.addinivalue_line("markers", "sqlite_only: about the file that SQLite keeps, or something that needs it; not run over PostgreSQL")


def pytest_collection_modifyitems(items) -> None:
    if helpers_postgres.URL:
        for item in items:
            if item.get_closest_marker("sqlite_only"):
                item.add_marker(pytest.mark.skip(reason="about SQLite"))


@pytest.fixture(scope="session")
def _databases():
    if not helpers_postgres.URL:
        yield None
        return
    databases = helpers_postgres.Databases()
    helpers_postgres.take_over(databases)
    yield databases
    databases.end()


@pytest.fixture(autouse=True)
def _own_databases(_databases, request, monkeypatch):
    if helpers_postgres.COPIES and _databases is not None and request.module.__name__ in ("test_crypto_keyring", "test_crypto_values"):
        monkeypatch.setattr(request.module, "KeyStore", helpers_postgres.key_store(_databases))          # the keys on the server as well
        monkeypatch.setattr(request.module, "KEYS_AT", _databases.empty, raising=False)
    yield
    if _databases is not None:
        _databases.forget()
