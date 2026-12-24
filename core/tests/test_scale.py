"""What ops/loadtest.py found to cost the most with many agents at work, and was made cheaper without changing what anything
does (docs/SCALE.md): the latest summary of a transcript is found by an index, a turn does not count a transcript to see whether
it has begun, and a live stream sends what is waiting in one write."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import api as api_module  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.db import LOCAL, SUMMARIES  # noqa: E402

from test_pipeline import run, until  # noqa: E402
from test_sealing import FILE, cfg_at, close  # noqa: E402

LATEST = "SELECT seq, content, meta FROM transcript WHERE agent_id=? AND role='compaction' ORDER BY seq DESC LIMIT 1"


def plan(app: App, sql: str, *params) -> str:
    return " ".join(r[3] for r in app.db.conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall())


@pytest.mark.parametrize("encryption", [None, FILE], ids=["plain", "encrypted"])
def test_the_latest_summary_is_found_by_an_index(tmp_path, encryption):
    app = App(cfg_at(tmp_path, encryption))
    lead = app.store.create_thread("Long")["lead_agent_id"]
    for n in range(30):
        app.store.append_transcript(lead, "user" if n % 2 == 0 else "assistant", [{"type": "text", "text": f"turn {n}"}])
        if n in (10, 20):
            app.store.append_transcript(lead, "compaction", [{"type": "compaction", "content": f"summary at {n}"}], {"through": n, "kept": 2})
    # On the engine's connection, through the views of an encrypted install as well.
    assert "transcript_summaries" in plan(app, LATEST, lead)
    found = app.store.last_summary(lead)
    assert found["content"][0]["content"] == "summary at 20" and found["through"] == 20
    # A database of this version that was made before the index is given it when it is opened, and reads the same.
    app.db.conn.execute("DROP INDEX transcript_summaries")
    close(app)
    again = App(cfg_at(tmp_path, encryption))
    assert again.db.val("SELECT 1 FROM main.sqlite_master WHERE type='index' AND name='transcript_summaries'")
    assert again.store.last_summary(lead) == found
    assert again.store.transcript_messages(lead)[0] == {"role": "assistant", "content": found["content"]}
    close(again)


def test_the_index_is_only_an_index():
    """Not a change of layout: no table, column or trigger, so an older Wardroom opens and writes the file as before."""
    assert SUMMARIES.startswith("CREATE INDEX IF NOT EXISTS ") and " ON transcript " in SUMMARIES


def test_only_the_first_turn_of_an_agent_begins_with_its_context(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Chat")
        lead = thread["lead_agent_id"]
        for n, said in enumerate(("hello there", "and again")):
            app.post_user_message(thread["id"], said)
            await until(lambda: app.db.val("SELECT COUNT(*) FROM messages WHERE thread_id=? AND role='agent'", thread["id"]) > n
                        and lead not in app.runtime.turns, what=f"answer {n + 1}")
        opened = [r["content"] for r in app.db.all("SELECT content FROM transcript WHERE agent_id=? AND role='user' ORDER BY seq", lead)]
        assert len(opened) == 2
        assert "<session_context>" in opened[0] and "<session_context>" not in opened[1]
    run(tmp_path, scenario)


def test_a_live_stream_sends_what_is_waiting_in_one_write_and_in_order(tmp_path):
    """And the end of a stream, when it comes after events, comes after them."""
    api = api_module.create_app(cfg_at(tmp_path, None))
    core, sent = api.state.core, []

    async def go():
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "path": "/api/events", "raw_path": b"/api/events",
                 "query_string": b"", "root_path": "", "scheme": "http", "headers": [(b"host", b"127.0.0.1:7700")], "server": ("127.0.0.1", 7700), "client": ("127.0.0.1", 1)}

        async def receive():
            await asyncio.sleep(3600)

        async def send(m):
            sent.append(m.get("body", b"").decode())
        stream = asyncio.create_task(api(scope, receive, send))
        await until(lambda: any("connected" in s for s in sent), what="the stream to open")
        before = len(sent)
        for n in range(120):               # all at once, as many agents' events come between two turns of the stream
            core.events.emit("load.test", {"n": n}, to=LOCAL)
        core.events.cut(LOCAL)             # the end, behind them
        await asyncio.wait_for(stream, 5)
        return sent[before:]
    chunks = asyncio.run(go())
    frames = [f for f in "".join(chunks).split("\n\n") if f.startswith("id: ")]
    assert [int(f.split('"n":')[1].split("}")[0]) for f in frames] == list(range(120))
    assert len([c for c in chunks if "load.test" in c]) <= 2
    ids = [int(f.split("\n")[0][4:]) for f in frames]
    assert ids == sorted(ids) and len(set(ids)) == 120
    asyncio.run(core.stoa.close())
