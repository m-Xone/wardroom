"""The feed, part 2: how what happened reads as posts, and which post each one answers."""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402
from wardroom.db import NotFound, dumps  # noqa: E402
from wardroom.feed import TYPES, Feed  # noqa: E402

from helpers_lineage import crew, settled  # noqa: E402
from test_feed import reviewed_task  # noqa: E402
from test_pipeline import make_app, run, until  # noqa: E402

OPTIONS = [{"label": "SQLite", "description": "One file."}, {"label": "Postgres"}]
PUBLIC = {"id", "type", "ts", "thread_id", "thread_title", "mission_id", "author", "to", "lead_in", "body", "truncated",
          "reply_to", "root", "reply_count", "meta"}


def everything(app: App, **scope) -> list[dict]:
    """Every post in scope, oldest first, with nothing left for a second page."""
    page = Feed(app).page(limit=200, **scope)
    assert not page["has_more"] and not page["context"]
    return page["posts"][::-1]


def deliver(app: App, c: dict, report: str, verdict: str = "approve", findings: str = "Checked against the brief.") -> str:
    """The director hands the mission's report in and the inspector gives its verdict (what the two of them do,
    without a runtime). Returns the id of the acceptance task, which is also the id of the verdict's post."""
    time.sleep(0.03)
    app.orch.complete_mission(app.store.agent_row(c["director"]), report, abandon_open_tasks=True)
    check = app.db.one("SELECT * FROM tasks WHERE mission_id=? AND kind='acceptance' AND status='running'", c["mid"])
    time.sleep(0.03)
    app.orch.submit_review(app.store.agent_row(check["assignee_agent_id"]), verdict, findings)
    time.sleep(0.03)
    return check["id"]


def consistent(posts: list[dict]) -> None:
    """`reply_to`, `root` and `reply_count` of a complete set of posts agree with one another."""
    by_id = {p["id"]: p for p in posts}
    assert len(by_id) == len(posts)
    below = {p["id"]: 0 for p in posts}
    for p in posts:
        assert set(p) == PUBLIC
        top, hops = p, 0
        while top["reply_to"]:
            top = by_id[top["reply_to"]]          # a KeyError here is a reply to a post that is not in the feed
            below[top["id"]] += 1
            hops += 1
            assert hops < 50
        assert p["root"] == top["id"], p["id"]
    assert {i: p["reply_count"] for i, p in by_id.items()} == below


def test_a_reviewed_task_reads_as_one_thread(tmp_path):
    app = make_app(tmp_path)
    c = reviewed_task(app)
    first, second = c["reviews"]
    out = Feed(app).thread(first)
    root, replies = out["root"], out["replies"]
    assert out["focus"] == first and root["id"] == f"{c['task']}#1"
    assert [p["id"] for p in replies] == [first, f"{c['task']}#2", second]
    assert [p["reply_to"] for p in replies] == [root["id"], first, f"{c['task']}#2"]
    assert [p["type"] for p in [root, *replies]] == ["handoff", "review", "handoff", "review"]
    assert [p["lead_in"] for p in [root, *replies]] == ["Finished Work 0", "Asked for changes to Work 0",
                                                         "Revised Work 0", "Approved Work 0"]
    assert [p["body"] for p in [root, *replies]] == ["First draft.", "Cite the output.",
                                                      "Second draft, with the output cited.", "Good."]
    assert [p["reply_count"] for p in [root, *replies]] == [3, 2, 1, 0] and {p["root"] for p in replies} == {root["id"]}
    assert root["author"] == {"kind": "agent", "agent_id": c["worker"], "name": "Engineer 1", "role": "engineer",
                              "generation": 1, "status": app.store.agent_row(c["worker"])["status"]}
    assert root["to"] == [] and replies[0]["to"] == [{"agent_id": c["worker"], "name": "Engineer 1", "role": "engineer"}]
    assert root["meta"]["task"] == {"id": c["task"], "key": "w0", "title": "Work 0", "kind": "work", "status": "done", "attempt": 1}
    assert replies[1]["meta"]["task"]["attempt"] == 2 and replies[0]["meta"]["review"] == {"verdict": "revise"}
    assert replies[2]["meta"]["review"] == {"verdict": "approve"} and replies[2]["meta"]["task"]["id"] == c["task"]
    assert root["mission_id"] == c["mid"] and root["thread_title"] == "Crew" and root["truncated"] is False
    with pytest.raises(NotFound):
        Feed(app).thread(f"{c['task']}#7")
    # Two reviewers object to the same attempt: the next hand-in answers the later of the two.
    app.db.update("tasks", first, updated_at="2031-01-01T00:00:00.000Z", data=dumps({"attempt": 1, "verdict": "revise"}))
    app.db.update("tasks", second, data=dumps({"attempt": 1, "verdict": "reject"}), updated_at="2030-01-01T00:00:00.000Z")
    again = {p["id"]: p for p in everything(app, thread_id=c["tid"], types=["handoff", "review"])}
    assert again[f"{c['task']}#2"]["reply_to"] == first and again[second]["reply_to"] == f"{c['task']}#1"
    assert again[second]["lead_in"] == "Rejected Work 0"


def test_results_that_were_never_recorded_still_get_their_post(tmp_path):
    """A database written before hand-ins were recorded, and task kinds this code has never heard of."""
    app = make_app(tmp_path)
    c = crew(app, workers=3)
    plain, sent_back, odd = c["tasks"]
    app.db.update("tasks", plain, status="done", result="All done.", updated_at="2026-03-01T10:00:00.000Z")
    app.db.update("tasks", sent_back, status="running", attempt=2, result="Draft one.", updated_at="2026-03-01T12:00:00.000Z")
    review = app.store.create_task(c["tid"], "Review", mission_id=c["mid"], kind="review", role="reviewer", status="done",
                                   review_of=sent_back, data={"attempt": 1})
    app.db.update("tasks", review["id"], created_at="2026-03-01T11:00:00.000Z", updated_at="2026-03-01T11:30:00.000Z",
                  result="**Verdict: revise**\n\nNot yet.")
    app.db.update("tasks", odd, kind="survey", status="failed", result="Could not verify.", key="T9",
                  updated_at="2026-03-01T13:00:00.000Z")
    posts = everything(app, thread_id=c["tid"], types=["handoff", "review"])
    consistent(posts)
    assert [(p["id"], p["ts"][11:16], p["lead_in"]) for p in posts] == [
        (f"{plain}#1", "10:00", "Finished Work 0"),
        (f"{sent_back}#1", "11:00", "Finished Work 1"),              # dated when its review was filed
        (review["id"], "11:30", "Asked for changes to Work 1"),
        (f"{odd}#1", "13:00", "Could not finish T9 Work 2")]         # an unknown kind reads as work
    assert posts[2]["reply_to"] == f"{sent_back}#1" and posts[2]["body"] == "Not yet."
    assert posts[3]["meta"]["task"]["kind"] == "survey"


def test_the_conversation_threads_by_exchange(tmp_path):
    app = make_app(tmp_path)
    thread = app.store.create_thread("Talk")
    tid, lead = thread["id"], thread["lead_agent_id"]

    def say(text: str) -> str:
        """The lead reads its queue, then says something (what a turn does, without a runtime)."""
        app.store.claim_inbox(app.store.thread_row(tid)["lead_agent_id"])
        time.sleep(0.03)
        return app.store.add_message(tid, "agent", text, lead)["id"]
    hello = app.post_user_message(tid, "Hello")["id"]
    hi, more = say("Hi."), say("One more thing.")
    question = app.ask_user(app.store.agent_row(lead), "Which database?", OPTIONS)["id"]
    answer = app.answer_question(question, option="SQLite")["message"]["id"]
    thanks = say("Thanks, SQLite it is.")
    second = app.ask_user(app.store.agent_row(lead), "And the port?")["id"]
    typed = app.post_user_message(tid, "8443 please")["id"]
    fresh = app.post_user_message(tid, "8443 please")["id"]           # the same words again, with nothing open
    c = crew(app, tid=tid, title="Port")
    check = deliver(app, c, "## Report\nAll good.")
    relay = say("The mission finished.")
    app.store.add_message(tid, "notice", "Settings changed", meta={"kind": "settings_changed"})
    posts = {p["id"]: p for p in everything(app, thread_id=tid)}
    consistent(list(posts.values()))
    start, end = f"{c['mid']}#start", f"{c['mid']}#end"
    assert set(posts) == {hello, hi, more, question, answer, thanks, second, typed, fresh, relay, start, end, check}
    parents = {i: p["reply_to"] for i, p in posts.items()}
    assert parents == {hello: None, hi: hello, more: hello,           # both of the lead's replies answer your message
                       question: None, answer: question, thanks: answer,
                       second: None, typed: second, fresh: None,
                       start: None, check: start, end: check, relay: end}
    assert posts[question]["type"] == "question" and posts[question]["meta"]["question"]["meta"]["status"] == "answered"
    assert posts[question]["lead_in"] == "Asked you a question" and posts[question]["to"] == [{"name": "you"}]
    assert posts[hello]["author"]["kind"] == "user" and posts[hello]["to"] == [{"agent_id": lead, "name": "Lead", "role": "lead"}]
    assert posts[hi]["author"]["agent_id"] == lead and posts[hi]["to"] == [{"name": "you"}] and posts[hi]["type"] == "conversation"
    assert (posts[hello]["reply_count"], posts[question]["reply_count"], posts[start]["reply_count"]) == (2, 2, 3)
    assert posts[relay]["mission_id"] == c["mid"] and posts[end]["lead_in"] == "Delivered: Port mission"
    assert posts[end]["author"]["name"] == "Director" and posts[start]["author"]["name"] == "Lead"
    assert posts[start]["lead_in"] == "Commissioned a crew: Port mission" and posts[start]["meta"]["mission"]["status"] == "done"
    replies = [p["id"] for p in Feed(app).thread(thanks)["replies"]]
    assert replies == [answer, thanks] and Feed(app).thread(thanks)["root"]["id"] == question
    # A reply from the feed is filed under the post it names, and the lead's answer under the reply.
    reply = app.post_user_message(tid, "Looks good")["id"]
    app.db.update("messages", reply, reply_to=end)
    noted = say("Noted.")
    posts = {p["id"]: p for p in everything(app, thread_id=tid)}
    consistent(list(posts.values()))
    assert posts[reply]["reply_to"] == end and posts[noted]["reply_to"] == reply and posts[noted]["root"] == start
    assert posts[start]["reply_count"] == 5 and posts[fresh]["reply_to"] is None


def test_the_lead_answers_what_it_had_read_not_what_arrived_meanwhile(tmp_path):
    """You send a second message while the lead is still writing its answer to the first; a mission finishes while
    it is answering you. Each reply is filed under what the lead had actually been handed when it spoke."""
    app = make_app(tmp_path)
    thread = app.store.create_thread("Overlap")
    tid, lead = thread["id"], thread["lead_agent_id"]
    read = lambda: (app.store.claim_inbox(lead), time.sleep(0.03))                     # noqa: E731

    def say(text: str) -> str:
        time.sleep(0.03)                                     # each message at its own moment, as real turns are
        return app.store.add_message(tid, "agent", text, lead)["id"]
    first = app.post_user_message(tid, "First question")["id"]
    read()                                                   # the lead starts its turn on the first message
    second = app.post_user_message(tid, "Second question")["id"]      # arrives while it is writing
    third = app.post_user_message(tid, "Third question")["id"]
    to_first = say("Answer to the first")                    # written after both, about the first
    unread = say("Still on the first")
    read()                                                   # now it is handed the other two, together
    to_third = say("Answer to the second and third")
    c = crew(app, tid=tid, title="Side")
    check = deliver(app, c, "Report.")                       # accepted and delivered: the report waits in the lead's queue
    before_report = say("One more word on your questions")
    read()
    relay = say("The mission finished.")
    never = app.post_user_message(tid, "Never read")["id"]
    late = say("Unprompted")                                 # nothing new had reached it: still about the mission
    posts = {p["id"]: p for p in everything(app, thread_id=tid)}
    consistent(list(posts.values()))
    end = f"{c['mid']}#end"
    assert {i: posts[i]["reply_to"] for i in (to_first, unread, to_third, before_report, relay, late)} == {
        to_first: first, unread: first, to_third: third, before_report: third, relay: end, late: end}
    assert [posts[i]["reply_to"] for i in (first, second, third, never)] == [None] * 4
    assert (posts[first]["reply_count"], posts[second]["reply_count"], posts[third]["reply_count"], posts[never]["reply_count"]) == (2, 0, 2, 0)
    assert [p["id"] for p in Feed(app).thread(first)["replies"]] == [to_first, unread]          # found from above, too
    assert [p["id"] for p in Feed(app).thread(third)["replies"]] == [to_third, before_report]
    assert [p["id"] for p in Feed(app).thread(relay)["replies"]] == [check, end, relay, late]
    # A message the lead was never handed (no queue item at all) is answered by nothing.
    app.db.run("DELETE FROM inbox WHERE thread_id=? AND kind='user_message'", tid)
    again = {p["id"]: p for p in everything(app, thread_id=tid)}
    assert [again[i]["reply_to"] for i in (to_first, unread, to_third, before_report)] == [None] * 4 and again[relay]["reply_to"] == end


def test_a_budget_pause_and_its_lifting_are_posts(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    app.orch.set_budget(c["mid"], 1.0)
    app.db.update("agents", c["worker"], usage=dumps({"cost_usd": 1.5}))
    time.sleep(0.03)              # posts are ordered by time, and the Windows clock ticks only every ~16 ms
    app.orch.account(app.store.agent_row(c["worker"]))
    time.sleep(0.03)
    app.orch.set_budget(c["mid"], 5.0)
    posts = everything(app, thread_id=c["tid"], types=["mission"])
    consistent(posts)
    assert [(p["lead_in"], p["author"]["name"], p["reply_to"]) for p in posts] == [
        ("Commissioned a crew: Crew mission", "Lead", None),
        ("Paused at its budget", "Director", f"{c['mid']}#start"),
        ("Raised the budget to $5.00", "You", f"{c['mid']}#start")]
    assert posts[1]["body"] == "$1.50 spent of a $1.00 budget. Nothing was cancelled."
    assert posts[0]["meta"]["mission"]["hold"] is None and posts[0]["meta"]["mission"]["budget_usd"] == 5.0
    assert posts[0]["body"] == "brief" and posts[0]["reply_count"] == 2


def test_a_whole_scripted_thread_reads_as_a_feed(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Tides")
        tid, lead = thread["id"], thread["lead_agent_id"]
        app.post_user_message(tid, "Research and compare the options, build a prototype and write a report")
        await until(lambda: app.db.one("SELECT 1 FROM missions WHERE thread_id=? AND status='done'", tid), timeout=60, what="the mission")
        await settled(app)
        app.post_user_message(tid, "ask me which database to use")
        asked = await until(lambda: app.store.open_questions(tid), what="the question")
        await settled(app)
        app.answer_question(asked[0]["id"], option="SQLite")
        await settled(app)
        engineer = app.db.one("SELECT * FROM agents WHERE thread_id=? AND role='engineer'", tid)
        app.orch.user_message_to_agent(engineer["id"], "Thanks for the prototype")
        app.runtime.poke()
        await settled(app)
        app.lineage.retire_by_user(lead)
        await until(lambda: app.store.agent_row(lead)["status"] == "retired", timeout=40, what="the lead to hand over")
        await settled(app)

        posts = everything(app, thread_id=tid)
        consistent(posts)
        assert {p["type"] for p in posts} == set(TYPES)
        assert [p["ts"] for p in posts] == sorted(p["ts"] for p in posts)
        by_id = {p["id"]: p for p in posts}
        one = lambda kind, **want: [p for p in posts if p["type"] == kind and all(p[k] == v for k, v in want.items())]   # noqa: E731
        # Every legacy answers its author's own hand-in, verdict or mission report.
        for legacy in one("legacy"):
            parent = by_id.get(legacy["reply_to"])
            if legacy["author"]["role"] == "lead":
                assert parent is None
            else:
                assert parent["author"]["agent_id"] == legacy["author"]["agent_id"], legacy["lead_in"]
                assert parent["type"] in ("handoff", "review", "mission") and parent["ts"] <= legacy["ts"]
            assert legacy["lead_in"].startswith("Left 2 lessons for future ") and legacy["body"].count("\n- ") == 1
        succession = one("succession")
        assert len(succession) == 1 and succession[0]["lead_in"] == "Handed over to Lead II"
        assert succession[0]["author"]["status"] == "retired" and "Handover from Lead" in succession[0]["body"]
        assert succession[0]["meta"]["heir"]["name"] == "Lead II" and succession[0]["meta"]["forced"] is False
        # The writer's report was sent back once: hand-in, review, revision, review.
        report = next(p for p in one("handoff") if p["lead_in"] == "Finished Write the final report")
        chain = [p for p in posts if p["root"] == report["id"] and p["type"] != "legacy"]
        assert [p["lead_in"].split(" Write")[0] for p in chain] == ["Finished", "Asked for changes to", "Revised", "Approved"]
        assert [p["reply_to"] for p in chain[1:]] == [chain[0]["id"], chain[1]["id"], chain[2]["id"]]
        mine = one("message", reply_to=None)
        assert any(p["author"]["kind"] == "user" and p["to"][0]["agent_id"] == engineer["id"] for p in mine)
        asked_post = one("question")[0]
        assert asked_post["reply_count"] == 2 and asked_post["meta"]["question"]["meta"]["answer"]["option"] == "SQLite"
        # The lead that retired is still the author of what it said; the new one took over the thread.
        assert {p["author"]["name"] for p in one("conversation")} == {"You", "Lead"}
        assert one("conversation")[0]["to"][0]["name"] == "Lead"                 # who held the seat when it was said
        app.post_user_message(tid, "hello again")
        await settled(app)
        last = everything(app, thread_id=tid)[-2:]
        assert [p["to"][0]["name"] for p in last] == ["Lead II", "you"] and last[1]["author"]["name"] == "Lead II"

        other = app.store.create_thread("Other")
        app.post_user_message(other["id"], "hello")
        await settled(app)
        assert {p["thread_id"] for p in everything(app)} == {tid, other["id"]}
        app.store.touch_thread(other["id"], archived=1)
        assert {p["thread_id"] for p in everything(app)} == {tid}                 # archived threads leave the view of all
        assert len(everything(app, thread_id=other["id"])) == 2                  # but can still be read on their own
        await app.delete_thread(tid)
        assert everything(app) == []
        with pytest.raises(NotFound):
            Feed(app).page(thread_id=tid)
    run(tmp_path, scenario)
