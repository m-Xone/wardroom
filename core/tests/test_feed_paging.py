"""The feed, part 3: paging (no duplicates, no gaps, one order), what a live reader asks for, and the filters."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import feed_walk  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.db import NotFound, dumps  # noqa: E402
from wardroom.feed import Feed, decode_cursor, encode_cursor  # noqa: E402

from helpers_lineage import crew  # noqa: E402
from test_feed import send  # noqa: E402
from test_pipeline import make_app  # noqa: E402


def at(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    return f"2026-05-01T{hours:02d}:{rest // 60:02d}:{rest % 60:02d}.000Z"


def history(app: App, scale: int = 1) -> tuple[dict, list[tuple[str, str]]]:
    """A thread with a long, exactly known history: (crew, every post it holds as (ts, id), newest first).

    Bus messages come three to a timestamp and share those timestamps with the conversation, so page boundaries
    fall inside ties. Tasks outnumber one chunk of the reader, were handed in once or twice, and were last
    updated long after, in an order unrelated to when they were handed in."""
    c = crew(app, workers=2)
    tid, mid, db = c["tid"], c["mid"], app.db
    db.update("missions", mid, created_at=at(0))
    expect = [(at(0), f"{mid}#start")]
    for i in range(90 * scale):
        row = {"id": f"bm_{(i * 7919) % 100000:05d}", "thread_id": tid, "mission_id": mid, "from_agent_id": c["worker"],
               "from_name": "Engineer 1", "to_addr": "director", "to_name": "Director", "body": f"note {i}",
               "created_at": at(100 + (i // 3) * 7)}
        db.insert("bus", row)
        expect.append((row["created_at"], row["id"]))
    for i in range(60 * scale):
        message = app.store.add_message(tid, "agent" if i % 2 else "user", f"said {i}", c["lead"] if i % 2 else None)
        db.update("messages", message["id"], created_at=at(100 + i * 7))
        expect.append((at(100 + i * 7), message["id"]))
    for i in range(100 * scale):
        first = 150 + i * 5
        log = [{"attempt": 1, "ts": at(first), "agent_id": c["worker"], "status": "review", "body": f"draft {i}"}]
        if i % 4 == 0:
            log.append({"attempt": 2, "ts": at(first + 900), "agent_id": c["worker"], "status": "done"})
        db.insert("tasks", {"id": f"tk_{i:05d}", "thread_id": tid, "mission_id": mid, "key": f"T{i}", "kind": "work",
                            "title": f"Task {i}", "role": "engineer", "status": "done", "assignee_agent_id": c["worker"],
                            "attempt": len(log), "result": f"final {i}", "created_by": "system", "created_at": at(first - 10),
                            "updated_at": at(first + 900 + (i * 37) % 700), "data": dumps({"handoffs": log})})
        expect += [(e["ts"], f"tk_{i:05d}#{e['attempt']}") for e in log]
    return c, sorted(expect, reverse=True)


def pages(app: App, limit: int, **scope) -> list[dict]:
    """Read to the end of the feed a page at a time."""
    out, before = [], None
    for _ in range(2000):
        page = Feed(app).page(limit=limit, before=before, **scope)
        out += page["posts"]
        shown = {p["id"] for p in page["posts"]} | {p["id"] for p in page["context"]}
        for post in page["posts"]:                 # whatever a post answers, and the top of its thread, came with it
            assert post["root"] in shown and (post["reply_to"] is None or post["reply_to"] in shown)
        if not page["has_more"]:
            return out
        assert len(page["posts"]) == limit and page["oldest"]
        before = page["oldest"]
    raise AssertionError("the feed never ended")


def key(post: dict) -> tuple[str, str]:
    return post["ts"], post["id"]


@pytest.mark.parametrize("limit", [1, 7, 60, 200])
def test_paging_returns_every_post_once_in_order(tmp_path, limit):
    app = make_app(tmp_path)
    c, expect = history(app)
    got = pages(app, limit, thread_id=c["tid"])
    assert [key(p) for p in got] == expect
    assert [key(p) for p in pages(app, limit)] == expect                    # the view of every thread reads the same
    second = [p for p in got if p["id"].endswith("#2")]
    assert len(second) == 25 and all(p["reply_to"] == p["id"][:-1] + "1" == p["root"] for p in second)
    assert all(p["body"] == f"final {int(p['id'][3:8])}" for p in second)
    assert all(p["reply_count"] == (1 if int(p["id"][3:8]) % 4 == 0 else 0) for p in got if p["id"].endswith("#1"))


def test_what_a_page_costs_does_not_grow_with_the_history(tmp_path):
    def cost(scale: int) -> tuple[list[int], int]:
        """Rows read for the first page and for one from the middle, and how many posts there are."""
        app = make_app(tmp_path / str(scale))
        c, expect = history(app, scale)
        plain, read, out = app.db.all, {"rows": 0}, []

        def counted(sql, *params):
            rows = plain(sql, *params)
            read["rows"] += len(rows)
            return rows
        app.db.all = counted
        middle = len(expect) // 2
        for before, want in ((None, expect[:20]), (encode_cursor(*expect[middle]), expect[middle + 1:middle + 21])):
            read["rows"] = 0
            assert [key(p) for p in Feed(app).page(thread_id=c["tid"], limit=20, before=before)["posts"]] == want
            out.append(read["rows"])
        return out, len(expect)
    small, few = cost(3)
    large, many = cost(12)
    assert many > 3000 and many > 3.9 * few
    assert large[0] <= small[0] + 80, (small, large)         # four times the history, the same first page
    # A page from the middle reads a few chunks, not the thread. (This history is the costly case for the
    # conversation: nothing in it was ever handed to the lead, so every message looks through all it might answer.)
    assert max(large) < 1600, large


def test_after_returns_what_is_newer_and_what_shares_the_instant(tmp_path):
    app = make_app(tmp_path)
    c, expect = history(app)
    feed = Feed(app)
    latest_note = max(e[0] for e in expect if e[1].startswith("bm_"))
    tied = [e for e in expect if e[0] == latest_note]
    mark = tied[1]                                                           # a cursor in the middle of a tie
    newer = expect[:expect.index(tied[0])]
    assert len(tied) >= 3 and tied[0] > mark > tied[-1] and 40 < len(newer) < 190
    page = feed.page(thread_id=c["tid"], after=encode_cursor(*mark), limit=200)
    assert not page["has_more"] and decode_cursor(page["newest"]) == expect[0]
    assert [key(p) for p in page["posts"]] == newer + [e for e in tied if e != mark]
    # A page at a time, oldest of the new first, until there is no more: nothing newer is ever skipped.
    seen: dict[str, tuple] = {}
    after = encode_cursor(*mark)
    for _ in range(100):
        page = feed.page(thread_id=c["tid"], after=after, limit=9)
        seen.update((p["id"], key(p)) for p in page["posts"])
        after = page["newest"]
        if not page["has_more"]:
            break
    assert set(newer) <= set(seen.values()) <= set(newer + tied) and decode_cursor(after) == expect[0]
    nothing = feed.page(thread_id=c["tid"], after=encode_cursor(at(80000), "zz"))
    assert nothing["posts"] == [] and not nothing["has_more"] and decode_cursor(nothing["newest"]) == (at(80000), "zz")


def test_a_live_reader_misses_nothing(tmp_path):
    app = make_app(tmp_path)
    c = crew(app, workers=2)
    tid, feed = c["tid"], Feed(app)
    director, worker = app.store.agent_row(c["director"]), app.store.agent_row(c["worker"])
    send(app, director, worker["name"], "Which port?")
    question = app.ask_user(app.store.agent_row(c["lead"]), "Ship on Friday?", ["Yes", "No"])
    start = feed.page(thread_id=tid)
    newest = decode_cursor(start["newest"])
    known = {p["id"]: p for p in start["posts"]}
    assert len(known) == 3 and known[question["id"]]["meta"]["question"]["meta"]["status"] == "open"

    send(app, worker, "director", "8443.")                                    # a reply to a post already on screen
    app.store.set_task(c["task"], status="done", result="Built it.")          # a hand-in
    answer = app.answer_question(question["id"], option="Yes")["message"]     # a post changes, and gains a reply
    # A post written in the very millisecond of the newest one seen, whose id happens to sort before it.
    app.db.insert("bus", {"id": "bm_000000000000", "thread_id": tid, "mission_id": c["mid"], "from_agent_id": c["director"],
                          "from_name": "Director", "to_addr": "all", "to_name": "everyone", "body": "tie", "created_at": newest[0]})
    assert ("bm_000000000000" < newest[1]) and (newest[0], "bm_000000000000") < newest
    update = feed.page(thread_id=tid, after=start["newest"])
    fresh = {p["id"]: p for p in update["posts"]}
    reply = app.db.one("SELECT id, reply_to FROM bus WHERE body='8443.'")
    assert {reply["id"], f"{c['task']}#1", answer["id"], "bm_000000000000"} <= set(fresh)
    assert fresh[reply["id"]]["reply_to"] == reply["reply_to"] and reply["reply_to"] in known
    # What changed on screen is asked for by id: the question is answered and has a reply, the first message one too.
    again = {p["id"]: p for p in feed.page(ids=[question["id"], reply["reply_to"], "bm_nothing", ""])["posts"]}
    assert set(again) == {question["id"], reply["reply_to"]}
    assert again[question["id"]]["meta"]["question"]["meta"]["status"] == "answered"
    assert again[question["id"]]["reply_count"] == 1 and again[reply["reply_to"]]["reply_count"] == 1
    quiet = feed.page(thread_id=tid, after=update["newest"])
    assert quiet["newest"] == update["newest"] and not quiet["has_more"]
    assert {p["ts"] for p in quiet["posts"]} <= {decode_cursor(update["newest"])[0]}       # at most its own instant again


def test_filters(tmp_path):
    app = make_app(tmp_path)
    one = crew(app, workers=2, title="Alpha")
    two = crew(app, workers=1, title="Beta", tid=one["tid"])
    tid, feed = one["tid"], Feed(app)
    row = app.store.agent_row
    director, first, second = row(one["director"]), row(one["workers"][0]), row(one["workers"][1])
    send(app, director, first["name"], "Which port does the prototype use?")
    send(app, first, "director", "Port 8443, the NEEDLE is here.")
    send(app, second, "director", "FYI the API is paginated.")
    send(app, director, second["name"], "Good to know.")
    send(app, director, first["name"], "Thanks.")
    send(app, row(two["director"]), "lead", "From the other mission.")
    app.store.set_task(one["tasks"][0], status="done", result="Prototype built.")
    app.post_user_message(tid, "A word from me about the needle")
    sent = {r["body"]: r["id"] for r in app.db.all("SELECT id, body FROM bus")}
    ids = lambda **scope: {p["id"] for p in feed.page(thread_id=tid, **scope)["posts"]}        # noqa: E731

    assert ids(types=["message"]) == set(sent.values())
    assert {p["type"] for p in feed.page(thread_id=tid, types=["handoff", "mission"])["posts"]} == {"handoff", "mission"}
    assert len(ids()) == len(sent) + 1 + 1 + 2                              # + the hand-in, your message, two missions
    # One agent: what it posted, and what answers it. Not what it was answering.
    mine = {sent["Port 8443, the NEEDLE is here."], f"{one['tasks'][0]}#1", sent["Thanks."]}
    assert ids(agent_id=first["id"]) == mine
    page = feed.page(agent_id=first["id"])                                  # the agent alone says which thread
    assert {p["id"] for p in page["posts"]} == mine
    assert sent["Which port does the prototype use?"] in {p["id"] for p in page["context"]}
    assert ids(agent_id=first["id"], types=["handoff"]) == {f"{one['tasks'][0]}#1"}
    # Search: text and author, whatever the case.
    assert len(ids(q="needle")) == 2 and ids(q="NEEDLE", types=["message"]) == {sent["Port 8443, the NEEDLE is here."]}
    assert ids(q="engineer 2") == {sent["FYI the API is paginated."], sent["Good to know."]}       # its posts, and one to it
    assert ids(q="  ") == ids() and ids(q="no such words anywhere") == set()
    # One mission.
    assert ids(mission_id=two["mid"]) == {sent["From the other mission."], f"{two['mid']}#start"}
    assert {p["id"] for p in feed.page(mission_id=two["mid"])["posts"]} == ids(mission_id=two["mid"])

    for bad in ({"types": ["nonsense"]}, {"before": "x", "after": "y"}, {"before": "not a cursor"}, {"after": "!!"}):
        with pytest.raises(ValueError):
            feed.page(thread_id=tid, **bad)
    for gone in ({"thread_id": "th_none"}, {"agent_id": "ag_none"}, {"mission_id": "mi_none"}):
        with pytest.raises(NotFound):
            feed.page(**gone)
    assert len(feed.page(thread_id=tid, limit=0)["posts"]) == 1 and len(feed.page(thread_id=tid, limit=10_000)["posts"]) == len(ids())


def test_a_rare_search_answers_in_steps(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    c, expect = history(app)
    monkeypatch.setattr(feed_walk, "SCAN_CAP", 50)
    feed, found, before, rounds = Feed(app), [], None, 0
    while True:
        page = feed.page(thread_id=c["tid"], q="note 7", before=before, limit=5)
        found += [p["body"] for p in page["posts"]]
        rounds += 1
        assert len(page["posts"]) <= 5 and rounds < 200
        if not page["has_more"]:
            break
        assert page["oldest"] and page["oldest"] != before                   # it always gets somewhere
        before = page["oldest"]
    assert sorted(found) == sorted(f"note {n}" for n in (7, *range(70, 80)))
    assert rounds >= len(expect) // 50                                       # no single request read the whole thread
