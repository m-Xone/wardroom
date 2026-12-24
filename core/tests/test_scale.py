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
from wardroom.crypto import CryptoError  # noqa: E402
from wardroom.db import LOCAL, LOOKUPS  # noqa: E402
from wardroom.viewer import Viewer  # noqa: E402

import test_owners  # noqa: E402
from helpers_lineage import crew  # noqa: E402
from test_pipeline import run, until  # noqa: E402
from test_sealing import FILE, cfg_at, close  # noqa: E402

MARKS = {"ann": "zebrafinch", "bob": "quagmarsh", "cat": "yellowhammer", "dan": "woodcock"}
LATEST = "SELECT seq, content, meta FROM transcript WHERE agent_id=? AND role='compaction' ORDER BY seq DESC LIMIT 1"


def plan(app: App, sql: str, *params) -> str:
    return " ".join(r[3] for r in app.db.conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall())


@pytest.mark.sqlite_only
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


@pytest.mark.sqlite_only
@pytest.mark.parametrize("encryption", [None, FILE], ids=["plain", "encrypted"])
def test_what_is_asked_all_the_time_reads_no_whole_table(tmp_path, encryption):
    app = App(cfg_at(tmp_path, encryption))
    c = crew(app, workers=3)
    for sql, index in (("SELECT status, COUNT(*) AS n FROM tasks WHERE mission_id=? GROUP BY status", "tasks_mission"), ("SELECT * FROM tasks WHERE mission_id=? AND kind='acceptance'", "tasks_mission"),
                       ("SELECT * FROM tasks WHERE assignee_agent_id=? AND status IN ('running','review')", "tasks_assignee"),
                       ("SELECT id FROM requests WHERE from_mission_id=? AND status='open'", "requests_mission")):
        found = plan(app, sql, c["mid"])
        assert index in found and "SCAN" not in found, (sql, found)
    assert "missions_status" in plan(app, "SELECT * FROM missions WHERE status=?", "running")
    assert app.store.mission_obj(c["mid"])["counts"]["running"] == 3
    for name in LOOKUPS:                                              # and a database from before them gets them when it is opened
        app.db.conn.execute(f"DROP INDEX main.{name}")
    close(app)
    again = App(cfg_at(tmp_path, encryption))
    assert set(LOOKUPS) <= {r["name"] for r in again.db.all("SELECT name FROM main.sqlite_master WHERE type='index'")}
    close(again)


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


@pytest.mark.parametrize("encryption", [None, FILE], ids=["plain", "encrypted"])
def test_the_list_of_threads_is_for_everybody_what_each_thread_says_for_itself(tmp_path, monkeypatch, encryption):
    """Asked for at once (`store.THREAD_LINES`), it says what `thread_line` says of each, and nobody is shown a thread of others."""
    app = App(cfg_at(tmp_path, encryption))
    store, db, mine = app.store, app.db, {}
    monkeypatch.setattr(test_owners, "MARK", MARKS)
    for user in ("ann", "bob", "cat", "dan"):
        test_owners.records(app, user)
        mine[user] = [r["id"] for r in db.all("SELECT id FROM threads WHERE namespace_id=?", user)]
    team = app.namespaces.create("ann", "Team")["id"]
    for user in ("bob", "cat"):
        app.namespaces.set_member(team, user)
    shared = [store.create_thread(f"{MARKS[o]} for all {n}", o, team) for n, o in enumerate(["ann", "bob", "cat"] * 3)]
    for n, t in enumerate(shared):
        for i in range(n):
            store.add_message(t["id"], ("user", "agent", "notice")[(n + i) % 3], f"line  {i}\n of {n}")
    store.add_message(shared[4]["id"], "agent", "Which one?", shared[4]["lead_agent_id"], meta={"kind": "question", "status": "open", "options": [], "mission_ids": []})
    store.mark_read(shared[5]["id"], "bob")
    db.run("UPDATE agents SET status='running' WHERE id=?", shared[6]["lead_agent_id"])
    db.run("UPDATE threads SET archived=1 WHERE id IN (?,?)", shared[7]["id"], mine["bob"][0])
    app.namespaces.remove_member(team, "cat")                 # whose threads there have no owner now
    try:
        for user in ("ann", "bob", "cat", "dan"):
            v = Viewer(app, {"id": user, "role": "member"})
            seen = []
            for archived in (False, True):
                ids = [r["id"] for r in v.db.all("SELECT id FROM threads WHERE archived=? ORDER BY updated_at DESC", int(archived))]
                lines = v.store.thread_lines(archived)
                assert lines == [v.store.thread_line(i) for i in ids]
                seen += lines
            assert {t["id"] for t in seen} == {*mine[user], *([t["id"] for t in shared] if user in ("ann", "bob") else [])}
            if user == "bob":
                by = {t["id"]: t for t in seen}
                assert by[shared[4]["id"]]["open_questions"] == 1 and by[shared[5]["id"]]["unread"] == 0 and by[shared[8]["id"]]["unread"] > 0
                assert by[shared[6]["id"]]["state"] == "working" and by[shared[2]["id"]]["owner"]["left"] and not by[shared[3]["id"]]["owner"]["left"]
            assert not any(word in str(seen) for other, word in MARKS.items() if other != user and not (user in ("ann", "bob") and other != "dan"))
    finally:
        close(app)


def test_a_history_is_decrypted_once_in_a_turn_and_always_the_same(tmp_path):
    app = App(cfg_at(tmp_path, FILE))
    lead, kept, read = app.store.create_thread("Long")["lead_agent_id"], [], []
    seal, store = app.db.seal, app.store

    def say(n):
        store.append_transcript(lead, "user" if n % 2 == 0 else "assistant", [{"type": "text", "text": f"turn {n}"}])
    opened = seal.read

    def counted(table, column, *rest):
        read.append((table, column))
        return opened(table, column, *rest)
    app.db.conn.create_function("wr_open", -1, counted)

    def same() -> int:
        """What is kept says what the database says; how many rows were decrypted for it."""
        read.clear()
        got = store.transcript_messages(lead, kept=kept)
        n = read.count(("transcript", "content"))
        assert got == store.transcript_messages(lead)
        got[-1]["content"][0]["text"] = "changed by whoever sends it"          # which must not come back with the next call
        return n
    for n in range(40):
        say(n)
    assert same() == 40
    say(40)
    say(41)
    assert same() == 2
    assert same() == 42                                                        # nothing new, which proves nothing: read again
    store.append_transcript(lead, "compaction", [{"type": "compaction", "content": "until 30"}], {"through": 30, "kept": 12})
    say(43)
    assert same() == 2 and len(kept) == 13                                     # the summary, and the new row
    app.db.run("DELETE FROM transcript WHERE agent_id=? AND seq=35", lead)
    say(44)
    assert same() > 10 and 35 not in [r[0] for r in kept]                      # what was deleted is not sent any more
    say(45)
    app.db.seal.ring.destroy_thread(LOCAL, app.db.val("SELECT thread_id FROM agents WHERE id=?", lead))
    with pytest.raises(CryptoError):
        store.transcript_messages(lead, kept=kept)
    assert kept == []                                                          # its key is destroyed: nothing is given out, or kept
    close(app)


@pytest.mark.parametrize("encryption", [None, FILE], ids=["plain", "encrypted"])
def test_nothing_of_a_turn_is_kept_after_it(tmp_path, encryption):
    async def scenario(app: App):
        thread = app.store.create_thread("Chat")
        lead, sizes = thread["lead_agent_id"], []
        ask = app.runtime.ask

        async def watched(agent, req, turn):
            sizes.append(len(app.runtime._kept.get(lead, [])))
            return await ask(agent, req, turn)
        app.runtime.ask = watched
        app.post_user_message(thread["id"], "hello there")
        await until(lambda: app.db.val("SELECT COUNT(*) FROM messages WHERE thread_id=? AND role='agent'", thread["id"]) and lead not in app.runtime.turns, what="an answer")
        assert sizes and sizes[0] == (1 if app.db.seal else 0) and not app.runtime._kept

    async def main():
        app = App(cfg_at(tmp_path, encryption))
        await app.start()
        try:
            await scenario(app)
        finally:
            await app.stop()
    asyncio.run(main())


@pytest.mark.parametrize("encryption", [None, FILE], ids=["plain", "encrypted"])
def test_agents_asked_for_at_once_are_what_each_is_alone(tmp_path, monkeypatch, encryption):
    app = App(cfg_at(tmp_path, encryption))
    store, db = app.store, app.db
    monkeypatch.setattr(test_owners, "MARK", MARKS)
    for user in ("ann", "bob", "dan"):
        test_owners.records(app, user)
    team = app.namespaces.create("ann", "Team")["id"]
    app.namespaces.set_member(team, "bob")
    db.set_user_setting("bob", "limits", {"compact_at_tokens": 120_000, "lifespan_tokens": 500_000})      # each owner's own count for theirs
    for n, owner in enumerate(["ann", "bob"] * 3):
        lead = store.create_thread(f"{MARKS[owner]} for all {n}", owner, team)["lead_agent_id"]
        for _ in range(n):
            store.push(lead, "notice", "Look at this")
        if n % 2:
            store.claim_inbox(lead)
            store.push(lead, "notice", "And at this")
        store.patch_agent_state(lead, **({"prompt": 1000 * n} if n > 2 else {}), compactions=n, elder=n == 4)
        db.run("UPDATE agents SET status=? WHERE id=?", ("running", "queued", "waiting")[n % 3], lead)
    db.insert("usage_log", {"ts": "2026-12-23T10:00:00.000Z", "thread_id": db.val("SELECT thread_id FROM agents WHERE id=?", lead), "agent_id": lead, "model": "m",
                            "input_tokens": 70, "output_tokens": 5, "cache_read_tokens": 600, "cache_write_tokens": 7, "cost_usd": 0.1})
    try:
        for user in ("ann", "bob", "dan"):
            v = Viewer(app, {"id": user, "role": "member"})
            rows = v.db.all("SELECT * FROM agents ORDER BY created_at, rowid")
            got = v.store.agent_objs(rows)
            assert got == [v.store.agent_obj(r["id"]) for r in rows] and v.store.agent_objs([]) == []
            theirs = [a for a in got if a["thread_id"] in {t["id"] for t in v.store.thread_lines()}]
            assert len(theirs) == len(got) and not any(MARKS["dan"] in str(a) for a in got if user != "dan")
            if user == "bob":                                        # who sees his own limits; ann's are the usual ones to him
                assert {a["session"]["compact_at"] for a in got} == {120_000, 900_000}
            if user == "ann":
                assert {a["pending_inbox"] for a in got} >= {1, 2, 4} and any(a["elder"] for a in got)
    finally:
        close(app)
