"""The feed, part 4: the HTTP contract (docs/API.md §1.9), through the real ASGI app."""
from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config  # noqa: E402
from wardroom.api import create_app  # noqa: E402

from helpers_lineage import crew, http  # noqa: E402
from test_feed import reviewed_task  # noqa: E402
from test_feed_posts import PUBLIC  # noqa: E402


def make_api(tmp_path):
    cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="docker-not-installed-for-tests",
                  stoa_url="http://127.0.0.1:1")
    api = create_app(cfg)                     # the runtime is not started: these tests drive the API alone
    return api, api.state.core


def req(api, method: str, path: str, body: dict | None = None, query: str = ""):
    return asyncio.run(http(api, method, path, body, query))


def test_reading_the_feed(tmp_path):
    api, app = make_api(tmp_path)
    c = reviewed_task(app)
    tid, task = c["tid"], c["task"]
    status, page = req(api, "GET", "/api/feed", query=f"thread_id={tid}&limit=2")
    assert status == 200 and set(page) == {"posts", "context", "has_more", "newest", "oldest"}
    assert len(page["posts"]) == 2 and page["has_more"] and all(set(p) == PUBLIC for p in page["posts"] + page["context"])
    status, rest = req(api, "GET", "/api/feed", query=f"thread_id={tid}&before={page['oldest']}")
    assert status == 200 and not rest["has_more"]
    ids = [p["id"] for p in page["posts"] + rest["posts"]]
    assert len(set(ids)) == len(ids) == 5 and ids[-1] == f"{c['mid']}#start"       # four posts of the task, and the mission
    assert req(api, "GET", "/api/feed")[1]["posts"][0]["id"] == ids[0]              # no thread: every thread
    status, work = req(api, "GET", "/api/feed", query=f"thread_id={tid}&types=handoff,review&q=draft")
    assert status == 200 and [p["id"] for p in work["posts"]] == [f"{task}#2", f"{task}#1"]
    status, live = req(api, "GET", "/api/feed", query=f"thread_id={tid}&after={rest['oldest']}")
    assert status == 200 and {p["id"] for p in live["posts"]} >= set(ids[:4]) and live["newest"] == page["newest"]
    status, some = req(api, "GET", "/api/feed", query="ids=" + quote(f"{task}#1,{c['reviews'][0]},nope"))
    assert status == 200 and {p["id"]: p["reply_count"] for p in some["posts"]} == {f"{task}#1": 3, c["reviews"][0]: 2}
    assert req(api, "GET", "/api/feed", query=f"agent_id={c['worker']}&mission_id={c['mid']}")[0] == 200

    status, thread = req(api, "GET", f"/api/feed/{c['reviews'][1]}/thread")
    assert status == 200 and set(thread) == {"root", "replies", "focus"} and thread["focus"] == c["reviews"][1]
    assert thread["root"]["id"] == f"{task}#1" and [p["id"] for p in thread["replies"]] == [c["reviews"][0], f"{task}#2", c["reviews"][1]]
    assert req(api, "GET", f"/api/feed/{task}#2/thread")[1]["root"]["id"] == f"{task}#1"      # ids with a # in the path
    for path in (f"/api/feed/{task}#9/thread", "/api/feed/nonsense/thread", "/api/feed/bm_000000000000/thread"):
        status, error = req(api, "GET", path)
        assert status == 404 and "not found" in error["error"]
    for query, code in (("before=nonsense!", 400), ("types=handoff,gossip", 400), ("before=YQ&after=YQ", 400),
                        ("thread_id=th_gone", 404), ("agent_id=ag_gone", 404), ("mission_id=mi_gone", 404)):
        status, error = req(api, "GET", "/api/feed", query=query)
        assert status == code and error["error"], query

    status, activity = req(api, "GET", f"/api/threads/{tid}/activity")
    assert status == 200 and activity["bus"] == []
    app.orch.send(app.store.agent_row(c["director"]), "lead", "Done here.")
    assert req(api, "GET", f"/api/threads/{tid}/activity")[1]["bus"][0]["reply_to"] is None    # BusMessage carries reply_to


def test_replying_from_the_feed(tmp_path):
    api, app = make_api(tmp_path)
    c = reviewed_task(app)
    other = crew(app, title="Elsewhere")
    tid, task, lead = c["tid"], c["task"], c["lead"]
    posts = lambda: {p["id"]: p for p in req(api, "GET", "/api/feed", query=f"thread_id={tid}&limit=200")[1]["posts"]}   # noqa: E731
    count = lambda: app.db.val("SELECT COUNT(*) FROM messages") + app.db.val("SELECT COUNT(*) FROM bus")              # noqa: E731

    # To the lead: an ordinary thread message, filed under the post it answers.
    status, message = req(api, "POST", f"/api/threads/{tid}/messages", {"content": "Nice work", "reply_to": f"{task}#2"})
    assert status == 200 and message["role"] == "user" and message["content"] == "Nice work" and message["meta"] == {}
    queued = app.db.one("SELECT kind, body FROM inbox WHERE agent_id=? ORDER BY id DESC LIMIT 1", lead)
    assert queued == {"kind": "user_message", "body": "Nice work"}              # the lead is told nothing different
    assert posts()[message["id"]]["reply_to"] == f"{task}#2" and posts()[message["id"]]["root"] == f"{task}#1"
    status, plain = req(api, "POST", f"/api/threads/{tid}/messages", {"content": "And a new topic"})
    assert status == 200 and posts()[plain["id"]]["reply_to"] is None
    status, _ = req(api, "POST", f"/api/agents/{lead}/message", {"content": "Via the agent", "reply_to": c["reviews"][0]})
    said = app.db.one("SELECT id, reply_to FROM messages WHERE content='Via the agent'")
    assert status == 200 and said["reply_to"] == c["reviews"][0] and posts()[said["id"]]["type"] == "conversation"

    # To a specialist: a direct message on the bus, under the post it answers.
    status, out = req(api, "POST", f"/api/agents/{c['worker']}/message", {"content": "Which output?", "reply_to": c["reviews"][1]})
    row = app.db.one("SELECT * FROM bus WHERE body='Which output?'")
    assert status == 200 and out == {"ok": True} and (row["from_agent_id"], row["to_addr"], row["reply_to"]) == (None, c["worker"], c["reviews"][1])
    post = posts()[row["id"]]
    assert post["author"]["kind"] == "user" and post["to"][0]["agent_id"] == c["worker"] and post["root"] == f"{task}#1"
    assert posts()[f"{task}#1"]["reply_count"] == 6                              # three of its own, and your three
    status, out = req(api, "POST", f"/api/agents/{c['worker']}/message", {"content": "No post named"})
    assert status == 200 and app.db.one("SELECT reply_to FROM bus WHERE body='No post named'") == {"reply_to": None}

    # A post that does not exist, or belongs to another thread, is refused and nothing is sent.
    before = count()
    for path, target in ((f"/api/threads/{tid}/messages", "bm_000000000000"), (f"/api/threads/{tid}/messages", f"{other['mid']}#start"),
                         (f"/api/agents/{c['worker']}/message", f"{task}#5"), (f"/api/agents/{lead}/message", "nonsense"),
                         (f"/api/agents/{c['worker']}/message", 17)):
        status, error = req(api, "POST", path, {"content": "Lost", "reply_to": target})
        assert status == 400 and "reply_to" in error["error"], target
    assert count() == before
    assert req(api, "POST", f"/api/threads/{tid}/messages", {"reply_to": f"{task}#1"})[0] == 400       # content is still required
