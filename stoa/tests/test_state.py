from __future__ import annotations

import asyncio
import io
import json
import logging
from pathlib import Path

import pytest

from stoa.logs import JsonFormatter
from stoa.state import Store, utcnow


async def test_store_round_trips_and_writes_atomically(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    store = Store.load(path)
    assert store.apps == {} and store.previews == {}
    store.previews["abc12345"] = {"id": "abc12345", "container": "wardroom-sbx-a", "port": 1, "label": "", "created_at": utcnow(), "guarded": False}
    await asyncio.gather(*(store.save() for _ in range(20)))  # concurrent saves must not trip over each other
    assert json.loads(path.read_text())["version"] == 2
    assert Store.load(path).previews == store.previews
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]  # no temp file left behind


def test_corrupt_state_is_refused_not_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    for content in ("{truncated", "[]", '{"version": 99, "apps": {}, "previews": {}}'):
        path.write_text(content)
        with pytest.raises(RuntimeError, match="not a valid Stoa state file"):
            Store.load(path)
        assert path.read_text() == content


def test_timestamps_follow_the_contract() -> None:
    stamp = utcnow()
    assert len(stamp) == 24 and stamp[10] == "T" and stamp.endswith("Z") and stamp[19] == "."


def test_log_lines_are_single_json_objects() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("stoa.test-logging")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        logger.warning("deploy failed", extra={"app": "demo", "release": 3})
    finally:
        logger.removeHandler(handler)
    entry = json.loads(stream.getvalue())
    assert stream.getvalue().count("\n") == 1
    assert (entry["level"], entry["logger"], entry["msg"], entry["app"], entry["release"]) == (
        "warning", "stoa.test-logging", "deploy failed", "demo", 3)  # fmt: skip
