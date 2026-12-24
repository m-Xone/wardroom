"""The rows that the database remembers until they change (db.KEPT). conftest.py compares each one with the table in every test."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import db as dbmod  # noqa: E402
from wardroom.db import DB  # noqa: E402

from helpers_lineage import crew  # noqa: E402
from test_long_mission import make_app  # noqa: E402
from test_sealing import FILE, cfg_at, close  # noqa: E402


@pytest.fixture
def asked(monkeypatch):
    """What the database was really asked for."""
    monkeypatch.setenv("WARDROOM_ENCRYPTION", "off")          # what an encrypted install remembers has a test of its own
    seen, execute = [], DB._execute

    def counted(self, sql, params, fetch=""):
        seen.append(sql)
        return execute(self, sql, params, fetch)
    monkeypatch.setattr(DB, "_execute", counted)
    monkeypatch.setattr(DB, "_keep", KEEP)          # without the comparison, which asks as well
    return seen


KEEP = DB._keep


def test_a_row_is_read_once_and_follows_every_change(tmp_path, asked):
    app = make_app(tmp_path)
    worker = crew(app)["worker"]
    app.store.agent_row(worker)
    asked.clear()
    app.db.update("agents", worker, turns=7, activity="thinking")
    row = app.store.agent_row(worker)
    assert (row["turns"], row["activity"]) == (7, "thinking") and asked == []
    row["turns"] = 99                                              # whoever has it may do with it as they like
    assert app.store.agent_row(worker)["turns"] == 7
    app.store.patch_agent_state(worker, elder=True)
    assert app.store.agent_state(worker)["elder"] is True
    app.db.run("UPDATE agents SET turns=8 WHERE id=?", worker)
    assert app.store.agent_row(worker)["turns"] == 8
    assert app.store.agent_row(worker) == app.db.one("SELECT * FROM agents WHERE id=?", worker)


def test_settings_are_read_once_and_a_new_limit_holds_at_once(tmp_path, asked):
    app = make_app(tmp_path)
    app.store.limits("local")
    asked.clear()
    assert app.store.limits("local") and asked == []
    app.db.set_user_setting("local", "limits", {"daily_budget_usd": 3})
    app.db.set_setting("limits", {"daily_budget_per_user_usd": 2})
    assert app.store.daily_cap("local") == (2.0, True)
    assert app.db.get_setting("nothing") is None
    app.db.set_setting("nothing", 1)
    assert app.db.get_setting("nothing") == 1


def test_what_is_taken_back_is_forgotten(tmp_path):
    app = make_app(tmp_path)
    worker = crew(app)["worker"]
    turns = app.store.agent_row(worker)["turns"]
    with pytest.raises(RuntimeError):
        with app.db.tx():
            app.db.update("agents", worker, turns=turns + 5)
            app.db.set_setting("half", 1)
            assert (app.store.agent_row(worker)["turns"], app.db.get_setting("half")) == (turns + 5, 1)
            raise RuntimeError
    assert (app.store.agent_row(worker)["turns"], app.db.get_setting("half")) == (turns, None)


def test_what_was_read_before_a_change_is_not_remembered_after_it(tmp_path):
    """In another thread the change can come between reading and remembering."""
    app = make_app(tmp_path)
    worker = crew(app)["worker"]
    app.db.forget()

    def read():
        row = app.db.one("SELECT * FROM agents WHERE id=?", worker)
        app.db.update("agents", worker, turns=41)
        return row
    KEEP(app.db, "agents", worker, read)
    assert app.store.agent_row(worker)["turns"] == 41


def test_it_does_not_grow_without_end(tmp_path, monkeypatch):
    monkeypatch.setattr(dbmod, "KEPT_ROWS", 10)
    app = make_app(tmp_path)
    for i in range(50):
        app.db.get_setting(f"s{i}")
    assert len(app.db._kept["settings"]) <= 10


def test_on_an_encrypted_install_nothing_readable_is_remembered(tmp_path):
    app = dbmod_app(tmp_path)
    worker = crew(app)["worker"]
    app.db.set_user_setting("local", "profile", {"instructions": "zebrafinch"})
    assert app.store.agent_row(worker) and app.store.profile("local")["instructions"] == "zebrafinch"
    assert app.db._kept["agents"] == {} and app.db._kept["user_settings"] == {}
    close(app)


def dbmod_app(tmp_path):
    from wardroom.app import App
    return App(cfg_at(tmp_path, FILE))


def test_only_what_an_agent_is_doing_is_not_kept_as_an_event(tmp_path):
    app = make_app(tmp_path)
    worker = crew(app)["worker"]
    sub = app.events.subscribe()

    def kept() -> int:
        return app.db.val("SELECT COUNT(*) FROM events WHERE type='agent.updated' AND agent_id=?", worker)
    before = kept()
    app.store.set_agent(worker, activity="thinking")
    assert kept() == before and sub.queue.get_nowait()["data"]["agent"]["activity"] == "thinking"
    app.store.set_agent(worker, status="running", activity="reading its queue")
    assert kept() == before + 1 and sub.queue.get_nowait()["id"]
