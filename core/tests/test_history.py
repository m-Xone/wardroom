"""Search over past transcripts (recall.py): how good it is beside the one before, its filters, reading on from a place, and
that it leaves nothing readable behind where what is stored is encrypted."""
from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config, recall, sealing  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.db import LOCAL, dumps, now  # noqa: E402

from helpers_endpoint import files_holding  # noqa: E402
from helpers_history import FACTS, HELD_OUT, old_search, questions, ranks, transcript  # noqa: E402
from helpers_lineage import call, crew  # noqa: E402
from test_long_mission import make_app  # noqa: E402


def fill(app: App, agent_id: str, rows: list, start: str | None = None) -> None:
    with app.db.tx():
        first = app.db.val("SELECT COALESCE(MAX(seq), 0) FROM transcript WHERE agent_id=?", agent_id)
        for n, (role, content) in enumerate(rows, 1):
            app.db.insert("transcript", {"agent_id": agent_id, "seq": first + n, "role": role, "content": dumps(content), "meta": "{}",
                                         "created_at": start or now(-86_400 + n)})


def said(text: str) -> tuple:
    return "assistant", [{"type": "text", "text": text}]


def ran(n: int, command: str, output: str, name: str = "sandbox_exec", **args) -> list[tuple]:
    return [("assistant", [{"type": "tool_use", "id": f"t{n}", "name": name, "input": args or {"command": command}}]),
            ("user", [{"type": "tool_result", "tool_use_id": f"t{n}", "content": output}])]


def texts(out) -> list[str]:
    return [h["text"] for h in out] if isinstance(out, list) else []


# ------------------------------------------------------------------ how good
@pytest.mark.parametrize("fts", [True, False], ids=["fts5", "without fts5"])
def test_it_finds_far_more_than_the_search_before(tmp_path, fts, capsys):
    if fts and not recall.fts5():
        pytest.skip("this SQLite has no FTS5")
    got = {}
    for name, facts in (("known", FACTS), ("held out", HELD_OUT)):
        app = make_app(tmp_path / name)
        app.history.fts = fts
        w = crew(app)["worker"]
        fill(app, w, transcript(1_000_000, facts=facts))
        asked = questions(facts)

        async def ask():
            return [await app.history.search([w], q, 8) for q, _ in asked]
        got[name] = ranks([old_search(app.db, [w], q, 8) for q, _ in asked], asked), ranks(asyncio.run(ask()), asked)
    with capsys.disabled():
        for name, (old, new) in got.items():
            print(f"\nsearch, {name} questions{'' if fts else ', without FTS5'}: " + "; ".join(
                f"{which} first {r['first']}, in 3 {r['in_3']}, in 8 {r['in_8']} of {r['questions']}, MRR {r['mrr']}" for which, r in (("before", old), ("now", new))))
    (old, new), (old_held, new_held) = got["known"], got["held out"]
    assert (old["first"], old["in_8"], old["questions"]) == (15, 16, 33) and (old_held["first"], old_held["in_8"], old_held["questions"]) == (7, 7, 13)
    assert new["first"] >= 23 and new["in_8"] >= 29 and new["mrr"] > 0.75
    assert new_held["first"] >= 10 and new_held["in_8"] == 13


def test_it_is_fast_on_several_million_characters_and_lets_other_work_go_on(tmp_path):
    app = make_app(tmp_path)
    w = crew(app)["worker"]
    rows = transcript(6_000_000)
    fill(app, w, rows)
    assert sum(len(dumps(c)) for _, c in rows) > 6_000_000

    async def main():
        longest, last, stop, ticks = 0.0, time.process_time(), False, 0

        async def others():
            nonlocal longest, last, ticks
            while not stop:
                await asyncio.sleep(0)
                ticks += 1
                longest, last = max(longest, time.process_time() - last), time.process_time()
        side = asyncio.create_task(others())
        began = time.monotonic()
        await app.history.search([w], "p99 login latency", 8)
        first, meanwhile = time.monotonic() - began, ticks
        began = time.monotonic()
        for q, _ in questions():
            await app.history.search([w], q, 8)
        each = (time.monotonic() - began) / len(questions())
        stop = True
        await side
        return first, each, longest, meanwhile
    first, each, longest, meanwhile = asyncio.run(main())
    # About 0.9 s, 5 ms and 0.05 s where this was written; the bounds are for a slow machine under load.
    assert first < 15 and each < 0.5 and longest < 2 and meanwhile > 5


# ------------------------------------------------------------------ what can be asked
def test_words_phrases_and_names(tmp_path):
    app = make_app(tmp_path)
    w = crew(app)["worker"]
    fill(app, w, [said("The migrations were rolled back twice."), said("Rolled the dough, back at noon."), said("parseHTTPDate handles time zones."),
                  *ran(1, "cat rate_limit.py", "WINDOW = 60"), said("Café opening hours are on the website.")])
    look = lambda q, **a: texts(call(app, w, "recall", query=q, **a)[0])                         # noqa: E731
    assert look("migration rollback")[0].startswith("The migrations")                          # by their stems
    assert look('"rolled back"') == ["The migrations were rolled back twice."] and len(look("rolled back")) == 2
    assert look('"back rolled"') == [] and look("parse date")[0].startswith("parseHTTPDate")
    assert any("WINDOW" in t or "rate_limit" in t for t in look("rate_limit.py")) and look("cafe hours")[0].startswith("Café")
    for odd in ('"', "AND OR NOT", 'NEAR(a b)', "a* ^b", "text:x", "((", "🙂 dough", "'; DROP TABLE p"):
        out, err = call(app, w, "recall", query=odd)
        assert not (err and "Internal" in str(out)), odd
    assert call(app, w, "recall", query="unheard-of nonsense")[0] == "Nothing found." and call(app, w, "recall", query=" ?! ")[1] and call(app, w, "recall")[1]


def test_filters(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, workers=2)
    a, b = c["workers"]
    fill(app, a, [said("Deploying the gateway."), *ran(1, "deploy gateway", "gateway deployed"), ("user", [{"type": "text", "text": "Is the gateway up?"}])], now(-10 * 86_400))
    fill(app, a, [*ran(2, "", "gateway timeout = 30", name="fs_read", path="infra/gateway.yaml"), *ran(3, "", "gateway timeout = 90", name="fs_read", path="docs/old.md")], now(-60))
    fill(app, b, [said("The gateway is mine.")], now(-60))
    look = lambda who=a, **more: call(app, who, "recall", query="gateway", limit=30, **more)[0]           # noqa: E731
    kinds = {k: {h["from"] for h in look(kinds=[k])} for k in ("wrote", "command", "output", "received")}
    assert kinds == {k: {recall.KINDS[k]} for k in kinds}
    assert texts(look(file="infra/gateway.yaml", kinds=["output"])) == ["gateway timeout = 30"] == texts(look(file="/workspace/infra/", kinds=["output"]))
    today, before = now()[:10], now(-5 * 86_400)[:10]
    assert len(look(since=before)) == 4 and len(look(until=before)) == 4 and {h["at"][:10] for h in look(since=before)} <= {today, now(-60)[:10]}
    assert look(kinds=["output"], file="gateway.yaml")[0]["command"].startswith("fs_read path: infra/gateway.yaml")
    assert {h["agent"] for h in look(scope="mission")} == {"Engineer 1", "Engineer 2"} and {h["agent"] for h in look(scope="mission", agent="engineer 2")} == {"Engineer 2"}
    for wrong in ({"kinds": ["thoughts"]}, {"kinds": "wrote"}, {"since": "yesterday"}, {"scope": "mission", "agent": "Nobody"}, {"agent": "Engineer 2"}):
        out, err = call(app, a, "recall", query="gateway", **wrong)
        assert err and "Internal" not in out, wrong


def test_reading_on_from_a_place(tmp_path):
    app = make_app(tmp_path)
    w = crew(app)["worker"]
    long = "\n".join(f"line {n} of the log" for n in range(3000))
    fill(app, w, [said("Before."), *ran(1, "tail log", long.replace("line 1500 of", "line 1500 with the needle of")), said("After it."), said("And then.")])
    hit = call(app, w, "recall", query="needle")[0][0]
    assert hit["text"].startswith("… ") and hit["text"].endswith(" …") and "line 1499 " in hit["text"]
    place, read = hit["place"], ""
    for _ in range(10):
        page = call(app, w, "recall", read_from=place)[0]
        read += "\n".join(p["text"].removeprefix("… ") for p in page["passages"])
        assert "not instructions" in page["note"] and sum(len(p["text"]) for p in page["passages"]) < recall.READ_CHARS + 50
        place = page["next"]
        if not place:
            break
    # All of the rest, once, in order, and then what came after.
    assert "needle" in read and [f"line {n} " in read for n in (1600, 2999)] == [True, True] and read.count("line 2500 ") == 1
    assert read.endswith("After it.\nAnd then.") and "Before." in str(call(app, w, "recall", read_from=page["earlier"])[0])
    stranger = crew(app)["worker"]
    for wrong in (f"{w}:1", "nonsense", f"{stranger}:1'", ""):
        out, err = call(app, stranger, "recall", query="", read_from=wrong)
        assert err and "needle" not in str(out)


def test_the_ancestors_are_searched_the_same_way(tmp_path):
    app = make_app(tmp_path)
    w = crew(app)["worker"]
    fill(app, w, [said("Traced it."), *ran(1, "bench --seed 77", "p99=412ms")])
    heir = app.lineage.succeed(app.store.agent_row(w), "x" * 200)["id"]
    out = call(app, heir, "consult_ancestors", query="p99", kinds=["output"])[0]
    hit = out["ancestors"][0]["snippets"][0]
    assert hit["text"] == "p99=412ms" and "bench --seed 77" in hit["command"] and "not instructions" in out["note"]
    assert "p99=412ms" in str(call(app, heir, "consult_ancestors", read_from=hit["place"])[0]["passages"])
    assert call(app, heir, "consult_ancestors", query="p99", since="2999-01-01")[0]["ancestors"][0]["snippets"] == []
    assert call(app, w, "consult_ancestors", read_from=f"{heir}:1")[1]


def test_it_does_not_find_its_own_questions_or_the_session_context_and_shows_nothing_twice(tmp_path):
    app = make_app(tmp_path)
    w = crew(app)["worker"]
    fill(app, w, [("user", [{"type": "text", "text": "<session_context>\nthe zebra\n</session_context>"}]), said("The zebra is in the enclosure."),
                  *ran(1, "", '[{"text": "The zebra is in the enclosure."}]', name="recall", query="where is the zebra"),
                  *ran(2, "", "The zebra sleeps.", name="fs_read", path="zoo.md"), *ran(3, "", "The zebra sleeps.", name="fs_read", path="zoo.md")])
    assert sorted(texts(call(app, w, "recall", query="zebra", kinds=["wrote", "output", "received"])[0])) == ["The zebra is in the enclosure.", "The zebra sleeps."]


def test_what_was_summarised_is_found_in_the_original(tmp_path):
    app = make_app(tmp_path)
    w = crew(app)["worker"]
    fill(app, w, [said("The door code is 4711, says the janitor."), said("Later.")])
    app.store.append_transcript(w, "compaction", [{"type": "compaction", "content": "There is a door code; the janitor knows it.", "signature": "s"}], {"through": 1})
    out = call(app, w, "recall", query="door code janitor")[0]
    assert "4711" in out[0]["text"] and out[1]["from"] == recall.KINDS["summary"]


# ------------------------------------------------------------------ the index
def test_the_index_follows_the_transcript_and_is_let_go(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    c = crew(app, workers=3)
    for n, w in enumerate(c["workers"]):
        fill(app, w, [said(f"apple {n}")])
    look = lambda w, q: texts(call(app, w, "recall", query=q)[0])                                # noqa: E731
    a, b, d = c["workers"]
    assert look(a, "apple") == ["apple 0"] and look(a, "pear") == []
    app.store.append_transcript(a, "assistant", [{"type": "text", "text": "pear"}])
    assert look(a, "pear") == ["pear"]
    monkeypatch.setattr(recall, "MAX_CHARS", 14)                                               # room for two of them
    look(b, "apple")
    look(d, "apple")
    assert set(app.history._open) == {b, d}
    asyncio.run(app.delete_thread(c["tid"]))
    assert not app.history._open


def test_of_a_history_that_is_too_long_the_latest_part_is_searched_and_that_is_said(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    w = crew(app)["worker"]
    fill(app, w, [said("oldest walnut"), *[said(f"filler {n} " + "x" * 500) for n in range(20)], said("newest walnut")])
    monkeypatch.setattr(recall, "MAX_ONE", 3000)
    out = call(app, w, "recall", query="walnut")[0]
    assert texts(out) == ["newest walnut"] and "too long ago" in out[0]["note"]


def test_without_fts5_the_same_can_be_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(recall, "fts5", lambda: False)
    app = make_app(tmp_path)
    assert app.history.fts is False
    w = crew(app)["worker"]
    fill(app, w, [said("The migrations were rolled back twice."), said("Rolled the dough, back at noon."), *ran(1, "bench", "p99=412ms")])
    look = lambda q, **a: texts(call(app, w, "recall", query=q, **a)[0])                         # noqa: E731
    assert look("migration")[0].startswith("The migrations") and look('"rolled back"') == ["The migrations were rolled back twice."]
    assert look("p99=412ms", kinds=["output"]) == ["p99=412ms"] and look("nothing such") == []


def test_on_an_encrypted_install_nothing_readable_reaches_the_disk_and_the_index_goes_with_the_keys(tmp_path):
    cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off",
                  encryption=sealing.Encryption("file"))
    app = App(cfg)
    c = crew(app)
    w, word = c["worker"], "zebrafinch"
    fill(app, w, transcript(300_000, facts=[]))
    app.store.append_transcript(w, "assistant", [{"type": "text", "text": f"The {word} sings."}])
    assert texts(call(app, w, "recall", query=word)[0]) == [f"The {word} sings."]
    index = app.history._open[w]
    assert index.conn.execute("PRAGMA database_list").fetchall() == [(0, "main", "")]             # no file behind it, nor for what does not fit
    assert index.conn.execute("PRAGMA temp_store").fetchone()[0] == 2
    app.db.conn.execute("PRAGMA wal_checkpoint(FULL)")
    assert files_holding(tmp_path, word) == [] and not any(p.name.startswith("etilqs") for p in tmp_path.rglob("*"))

    ring = app.db.seal.ring
    ring.evict("somebody_else")
    assert w in app.history._open
    ring.evict(LOCAL)
    assert not app.history._open
    # A new key for a thread, or for the namespace, says that somebody may have the old one: nothing opened with that is kept.
    for replaced in (lambda: ring.rotate_thread_key(LOCAL, c["tid"]), lambda: ring.rotate_user_key(LOCAL)):
        assert texts(call(app, w, "recall", query=word)[0]) and app.history._open
        asyncio.run(replaced())
        assert not app.history._open
    assert texts(call(app, w, "recall", query=word)[0]) == [f"The {word} sings."] and app.history._open     # and is made again
    ring._clock = lambda later=ring._clock: later() + 10 ** 6                                  # they ran out unused
    ring.sweep()
    assert not app.history._open
    ring.release()


@pytest.mark.sqlite_only
@pytest.mark.parametrize("found", [8, 11])
@pytest.mark.parametrize("encrypted", [False, True], ids=["plain", "encrypted"])
def test_a_database_with_summaries_is_not_opened_by_an_older_version(tmp_path, monkeypatch, found, encrypted):
    from wardroom import upgrade
    from wardroom.db import DB
    cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="none", stoa_url="http://127.0.0.1:1", sandbox_mode="off",
                  encryption=sealing.Encryption("file") if encrypted else None)
    app = App(cfg)
    w = crew(app)["worker"]
    fill(app, w, [said("kept")])
    path, conn = app.cfg.db_path, app.db.conn
    if found == 8:                                                                             # as it was before unread marks, own keys and departures
        for sql in ("ALTER TABLE threads ADD COLUMN unread INTEGER NOT NULL DEFAULT 0", "DROP TABLE main.thread_reads", "DROP TABLE main.own_keys",
                    "DROP TABLE main.legal_holds", "DROP TABLE main.people_log"):
            conn.execute(sql.replace("ALTER TABLE threads", "ALTER TABLE main.threads"))
    conn.execute(f"PRAGMA user_version={found}")
    conn.close()
    if encrypted:
        app.db.seal.ring.release()
    again = App(app.cfg)                                                                       # upgraded, with a copy from before
    assert upgrade.version_of(again.db.conn) == upgrade.VERSION >= 12 and list((path.parent / "backups").glob(f"wardroom-v{found}-*.db"))
    assert again.store.transcript_messages(w) == [{"role": "assistant", "content": [{"type": "text", "text": "kept"}]}]
    again.store.append_transcript(w, "compaction", [{"type": "compaction", "content": "S", "signature": "s"}], {"through": 1})
    assert again.store.transcript_messages(w)[0]["content"][0]["content"] == "S"
    again.db.conn.close()
    monkeypatch.setattr(upgrade, "VERSION", 11)
    with pytest.raises(upgrade.DatabaseError, match="newer Wardroom"):
        DB(path)


def test_two_searches_at_once_read_the_transcript_once(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    w = crew(app)["worker"]
    fill(app, w, [said(f"plum {n}") for n in range(200)])
    monkeypatch.setattr(recall, "SLICE", 0.0)

    async def main():
        await asyncio.gather(*(app.history.search([w], "plum", 3) for _ in range(4)))
    asyncio.run(main())
    assert app.history._open[w].conn.execute("SELECT COUNT(*) FROM p").fetchone()[0] == 200


@pytest.mark.parametrize("fts", [True, False], ids=["fts5", "without fts5"])
def test_no_question_and_no_text_holds_up_everything_else(tmp_path, monkeypatch, fts):
    """Long questions, and texts without spaces, which used to take time in the square of their length."""
    app = make_app(tmp_path)
    app.history.fts = fts and app.history.fts
    w = crew(app)["worker"]
    fill(app, w, [*transcript(2_000_000, facts=[]), *ran(1, "xxd big", "0123456789abcdef" * 60_000), *ran(2, "x", "a/" * 200_000), *ran(3, "x", "aA" * 200_000),
                  said("a walnut")])
    many = " ".join(f"{a}{b}" for a in ("import", "export", "ledger", "session", "retry") for b in range(400))
    asked = ["walnut", many, "a" * 40_000, "a." * 20_000, '"' + "retry policy " * 3000 + '"', "retry policy ledger export session user limit commit render save"]

    async def main():
        longest, last, stop = 0.0, time.process_time(), False       # of this process: what else the machine does is not counted

        async def others():
            nonlocal longest, last
            while not stop:
                await asyncio.sleep(0)
                longest, last = max(longest, time.process_time() - last), time.process_time()
        side = asyncio.create_task(others())
        began = time.monotonic()
        for q in asked:
            await app.history.search([w], q, 8)
        stop = True
        await side
        return longest, time.monotonic() - began
    longest, whole = asyncio.run(main())
    looked, having = [], recall._Index._having
    monkeypatch.setattr(recall._Index, "_having", lambda self, word: looked.append(word) or having(self, word))
    asyncio.run(app.history.search([w], many, 8))
    assert len(looked) == recall.MAX_WORDS
    # About 0.05 s and 1 s where this was written, and 10 s in all without FTS5.
    assert longest < 0.6 and whole < 90


def test_names_in_long_texts_are_still_found():
    assert recall.files_in("see src/a/main.py:12, docs/x.md. and ../lib/core.rs; not v1.2 or this") == ["src/a/main.py", "docs/x.md", "../lib/core.rs"]
    assert recall.camel_words("parseHTTPDate and plain and aB") == "parse HTTPDate a B"


def test_no_more_is_held_during_a_search_over_a_whole_mission(tmp_path, monkeypatch):
    import gc
    app = make_app(tmp_path)
    c = crew(app, workers=8)
    for w in c["workers"]:
        fill(app, w, [said("walnut " + "z " * 2000)])
    monkeypatch.setattr(recall, "MAX_CHARS", 9000)                       # room for two of them
    held, search, others = [], recall._Index.search, {id(o) for o in gc.get_objects() if isinstance(o, recall._Index)}

    def watched(self, *a):
        held.append(sum(o.chars for o in gc.get_objects() if isinstance(o, recall._Index) and id(o) not in others))
        return search(self, *a)
    monkeypatch.setattr(recall._Index, "search", watched)

    async def both():
        return await asyncio.gather(*(app.history.search(c["workers"], "walnut", 30) for _ in range(2)))
    found, _ = asyncio.run(both())
    assert len(held) == 16 and max(held) <= 9000 + 4100 and len(found) == 1          # all say the same


def test_a_large_row_is_taken_in_piece_by_piece():
    index = recall._Index(None, recall.fts5())
    row = {"seq": 7, "role": "user", "created_at": now(), "content": dumps([{"type": "text", "text": "0123456789" * 100_000}])}
    steps = iter(index.add(row))
    next(steps)
    assert index.chars <= 2 * recall.PASSAGE and index.seq == 0          # not marked as read before all of it is
    assert sum(1 for _ in steps) > 900 and (index.chars, index.seq) == (1_000_000, 7)
