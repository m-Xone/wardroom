"""The feed, part 5: how the division of work reads. The independent check of a mission's report, solo orders,
one specialist carrying on through several tasks, a reviewer looking again, and work rejected in review."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.app import App  # noqa: E402
from wardroom.feed import TYPES, Feed  # noqa: E402

from helpers_lineage import call, crew, settled  # noqa: E402
from test_feed import send  # noqa: E402
from test_feed_posts import consistent, deliver, everything  # noqa: E402
from test_pipeline import make_app, run, until  # noqa: E402


def lesson(title: str) -> dict:
    return {"action": "add", "scope": "family", "title": title, "content": "Something a successor would get wrong."}


def by_id(app: App, **scope) -> dict[str, dict]:
    posts = everything(app, **scope)
    consistent(posts)
    return {p["id"]: p for p in posts}


def finish_work(app: App, c: dict, result: str = "Built it.") -> None:
    app.orch.complete_task(app.store.agent_row(c["worker"]), result)
    time.sleep(0.03)


# ---------------------------------------------------------------------- the independent check
def test_an_accepted_mission(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    finish_work(app, c)
    check = deliver(app, c, "## Report\nDone.", findings="Opened the artifacts; it does what was asked.")
    posts = by_id(app, thread_id=c["tid"])
    start, end = f"{c['mid']}#start", f"{c['mid']}#end"
    verdict = posts[check]
    assert (verdict["type"], verdict["lead_in"], verdict["reply_to"]) == ("review", "Checked the mission independently: accepted", start)
    assert verdict["body"] == "Opened the artifacts; it does what was asked." and verdict["author"]["role"] == "inspector"
    assert verdict["to"] == [{"agent_id": c["director"], "name": "Director", "role": "director"}]
    assert verdict["meta"]["review"] == {"verdict": "approve"} and verdict["meta"]["acceptance"] == {"round": 1}
    assert verdict["meta"]["task"]["kind"] == "acceptance" and verdict["mission_id"] == c["mid"]
    # The delivery follows the check that let it through, and says nothing alarming.
    assert (posts[end]["reply_to"], posts[end]["lead_in"], posts[end]["author"]["name"]) == (check, "Delivered: Crew mission", "Director")
    assert "## Independent check" in posts[end]["body"] and posts[end]["meta"]["mission"]["acceptance"]["state"] == "accepted"
    assert posts[start]["reply_count"] == 2 and posts[f"{c['task']}#1"]["reply_to"] is None       # a crew's hand-ins open their own threads
    # The Work filter is where the checks are; the inspector's own legacy sits under its verdict.
    assert check in {p["id"] for p in Feed(app).page(thread_id=c["tid"], types=["handoff", "review", "mission"])["posts"]}
    inspector = verdict["author"]["agent_id"]
    assert call(app, inspector, "bequeath", lessons=[lesson("Open every artifact")])[0]["recorded"]
    posts = by_id(app, thread_id=c["tid"])
    legacy = next(p for p in posts.values() if p["type"] == "legacy")
    assert (legacy["reply_to"], legacy["root"], legacy["lead_in"]) == (check, start, "Left 1 lesson for future inspectors")
    assert [p["id"] for p in Feed(app).thread(check)["replies"]] == [check, legacy["id"], end] or \
        [p["id"] for p in Feed(app).thread(check)["replies"]] == [check, end, legacy["id"]]


def test_a_mission_sent_back_and_then_accepted(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    finish_work(app, c)
    first = deliver(app, c, "Report, first try.", verdict="revise", findings="The report cites no run.")
    mid = by_id(app, thread_id=c["tid"])
    start, end = f"{c['mid']}#start", f"{c['mid']}#end"
    assert end not in mid and mid[first]["lead_in"] == "Checked the mission independently: sent it back"
    assert mid[start]["meta"]["mission"]["acceptance"] == {"state": "sent_back", "round": 1, "findings": "The report cites no run."}
    second = deliver(app, c, "Report, with the run cited.")
    posts = by_id(app, thread_id=c["tid"])
    assert [posts[i]["reply_to"] for i in (first, second, end)] == [start, start, second]
    assert posts[first]["author"]["agent_id"] != posts[second]["author"]["agent_id"]             # a fresh inspector each time
    assert (posts[second]["lead_in"], posts[second]["meta"]["acceptance"]) == ("Checked the mission independently: accepted", {"round": 2})
    assert posts[end]["lead_in"] == "Delivered: Crew mission" and posts[end]["body"].startswith("Report, with the run cited.")
    assert [p["id"] for p in Feed(app).thread(end)["replies"]][-3:] == [first, second, end]
    assert posts[start]["reply_count"] == 3


def test_a_report_delivered_without_being_accepted_says_so(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    finish_work(app, c)
    first = deliver(app, c, "Report one.", verdict="revise", findings="No evidence.")
    second = deliver(app, c, "Report two.", verdict="reject", findings="Still no evidence.")         # an inspector can only send back
    time.sleep(0.03)
    app.orch.complete_mission(app.store.agent_row(c["director"]), "Report three.")                # no third inspection
    posts = by_id(app, thread_id=c["tid"])
    start, end = f"{c['mid']}#start", f"{c['mid']}#end"
    assert [posts[i]["lead_in"] for i in (first, second)] == ["Checked the mission independently: sent it back"] * 2
    assert posts[second]["meta"]["review"] == {"verdict": "revise"}
    assert posts[end]["lead_in"] == "Delivered without passing its independent check: Crew mission"
    assert posts[end]["reply_to"] == second and "## Not independently accepted" in posts[end]["body"]
    assert posts[end]["meta"]["mission"]["acceptance"]["state"] == "skipped" and posts[start]["reply_count"] == 3
    assert not any(p["type"] == "handoff" and "acceptance" in p["meta"]["task"]["kind"] for p in posts.values())


def test_a_check_that_could_not_be_carried_out(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    finish_work(app, c)
    app.orch.complete_mission(app.store.agent_row(c["director"]), "The report.")
    check = app.db.one("SELECT * FROM tasks WHERE mission_id=? AND kind='acceptance'", c["mid"])
    time.sleep(0.03)
    app.orch.abandon_task(app.store.agent_row(check["assignee_agent_id"]), "the model refused the request")
    posts = by_id(app, thread_id=c["tid"])
    end = posts[f"{c['mid']}#end"]
    failed = posts[check["id"]]
    assert (failed["lead_in"], failed["body"], failed["meta"]["review"]) == \
        ("Could not check the mission independently", "the model refused the request", {"verdict": None})
    assert failed["author"]["agent_id"] == check["assignee_agent_id"] and failed["reply_to"] == f"{c['mid']}#start"
    assert end["lead_in"] == "Delivered unchecked, because its independent check could not be carried out: Crew mission"
    assert end["reply_to"] == check["id"] and "## Independent check not carried out" in end["body"]
    assert end["meta"]["mission"]["acceptance"]["state"] == "unavailable"


# ---------------------------------------------------------------------- solo orders
def test_a_solo_order(tmp_path):
    app = make_app(tmp_path)
    thread = app.store.create_thread("Readme")
    tid, lead = thread["id"], thread["lead_agent_id"]
    order = app.orch.submit(tid, "Tidy the README", "Tidy the README and fix the typos in it", lead, mode="solo", role="engineer")
    app.orch.tick()
    task = app.db.one("SELECT * FROM tasks WHERE mission_id=?", order["id"])
    engineer = app.store.agent_row(task["assignee_agent_id"])
    start, end = f"{order['id']}#start", f"{order['id']}#end"
    posts = by_id(app, thread_id=tid)
    assert set(posts) == {start}
    assert (posts[start]["lead_in"], posts[start]["author"]["name"], posts[start]["body"]) == \
        ("Sent an engineer to do this alone", "Lead", "Tidy the README and fix the typos in it")
    assert posts[start]["meta"]["mission"]["mode"] == "solo" and posts[start]["meta"]["mission"]["role"] == "engineer"
    # A question "to the director" of an order that has none reaches the lead, and reads that way.
    send(app, engineer, "director", "Which README, the top-level one?")
    send(app, app.store.agent_row(lead), engineer["name"], "Yes, the top-level one.")
    time.sleep(0.03)
    app.orch.complete_task(app.store.agent_row(engineer["id"]), "Tidied it: 14 typos fixed.")
    time.sleep(0.03)
    app.store.claim_inbox(lead)
    time.sleep(0.03)
    relay = app.store.add_message(tid, "agent", "The README is tidy.", lead)["id"]
    posts = by_id(app, thread_id=tid)
    asked = next(p for p in posts.values() if p["body"].startswith("Which README"))
    told = next(p for p in posts.values() if p["body"].startswith("Yes, the top-level"))
    assert asked["to"] == [{"agent_id": lead, "name": "Lead", "role": "lead"}] and told["reply_to"] == asked["id"]
    handoff = posts[f"{task['id']}#1"]
    assert (handoff["lead_in"], handoff["reply_to"], handoff["body"]) == ("Finished Tidy the README", start, "Tidied it: 14 typos fixed.")
    # The mission ends with its one task: the specialist's hand-in carries the report, said once.
    assert (posts[end]["lead_in"], posts[end]["body"], posts[end]["reply_to"]) == ("Reported back to the lead", "", handoff["id"])
    assert posts[end]["author"]["agent_id"] == engineer["id"] and posts[relay]["reply_to"] == end
    assert posts[start]["reply_count"] == 3 and {p["root"] for p in (handoff, posts[end], posts[relay])} == {start}
    assert [p["id"] for p in Feed(app).thread(handoff["id"])["replies"]] == [handoff["id"], end, relay]
    assert call(app, engineer["id"], "bequeath", lessons=[lesson("Read the file first")])[0]["recorded"]
    legacy = next(p for p in by_id(app, thread_id=tid).values() if p["type"] == "legacy")
    assert legacy["reply_to"] == handoff["id"] and legacy["root"] == start

    # A solo order that fails: the specialist says why, and the mission's end does not repeat it.
    again = app.orch.submit(tid, "Rename the package", "Use the new name in every module and in the docs", lead, mode="solo", role="designer")
    app.orch.tick()
    task = app.db.one("SELECT * FROM tasks WHERE mission_id=?", again["id"])
    app.orch.complete_task(app.store.agent_row(task["assignee_agent_id"]), "The name is taken.", "failed")
    posts = by_id(app, thread_id=tid)
    assert posts[f"{again['id']}#start"]["lead_in"] == "Sent a designer to do this alone: Rename the package"
    assert posts[f"{task['id']}#1"]["lead_in"] == "Could not finish Rename the package"
    closing = posts[f"{again['id']}#end"]
    assert (closing["lead_in"], closing["body"], closing["author"]["kind"]) == ("Could not complete: Rename the package", "", "system")


# ---------------------------------------------------------------------- one agent, several pieces of work
def test_one_specialist_two_tasks_two_legacies(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    worker = app.store.agent_row(c["worker"])
    finish_work(app, c, "Built the prototype.")
    assert call(app, c["worker"], "bequeath", lessons=[lesson("Build the smallest thing first")])[0]["recorded"]
    time.sleep(2.2)                                      # lessons left more than a moment apart are separate posts
    app.orch.plan_tasks(app.store.agent_row(c["director"]), [
        {"key": "polish", "title": "Polish the prototype", "role": "engineer", "assign_to": worker["name"]}])
    polish = app.db.one("SELECT * FROM tasks WHERE mission_id=? AND key='polish'", c["mid"])
    assert polish["assignee_agent_id"] == c["worker"] and app.store.agent_row(c["worker"])["task_id"] == polish["id"]
    time.sleep(0.03)
    app.orch.complete_task(app.store.agent_row(c["worker"]), "Polished it.")
    time.sleep(0.03)
    assert call(app, c["worker"], "bequeath", lessons=[lesson("Polish after it works"), lesson("Run it once more")])[0]["recorded"]
    posts = by_id(app, thread_id=c["tid"])
    built, polished = posts[f"{c['task']}#1"], posts[f"{polish['id']}#1"]
    assert built["author"]["agent_id"] == polished["author"]["agent_id"] == c["worker"]
    assert (built["lead_in"], polished["lead_in"], built["reply_to"], polished["reply_to"]) == \
        ("Finished Work 0", "Finished Polish the prototype", None, None)
    first, second = sorted((p for p in posts.values() if p["type"] == "legacy"), key=lambda p: p["ts"])
    assert first["id"].startswith(f"{c['worker']}#legacy.") and second["id"].startswith(f"{c['worker']}#legacy.") and first["id"] != second["id"]
    assert (first["reply_to"], first["lead_in"], first["body"]) == (built["id"], "Left 1 lesson for future engineers", "- Build the smallest thing first")
    assert (second["reply_to"], second["lead_in"]) == (polished["id"], "Left 2 lessons for future engineers")
    assert [x["title"] for x in second["meta"]["lessons"]] == ["Polish after it works", "Run it once more"]
    assert (built["reply_count"], polished["reply_count"]) == (1, 1)
    assert [p["id"] for p in Feed(app).thread(second["id"])["replies"]] == [second["id"]]
    # Asked for by id, as a live reader does, and found by the agent's own view.
    again = {p["id"] for p in Feed(app).page(ids=[first["id"], second["id"], f"{c['worker']}#legacy.0"])["posts"]}
    assert again == {first["id"], second["id"]}
    assert {p["id"] for p in everything(app, agent_id=c["worker"])} == {built["id"], polished["id"], first["id"], second["id"]}
    only = Feed(app).page(thread_id=c["tid"], types=["legacy"])
    assert [p["id"] for p in only["posts"]] == [second["id"], first["id"]]
    assert {p["id"] for p in only["context"]} == {built["id"], polished["id"]}


def test_a_reviewer_who_looks_twice(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    app.db.update("tasks", c["task"], reviewers='["reviewer"]')
    app.orch.complete_task(app.store.agent_row(c["worker"]), "First draft.")
    one = app.db.one("SELECT * FROM tasks WHERE review_of=?", c["task"])
    reviewer = one["assignee_agent_id"]
    time.sleep(0.03)
    app.orch.submit_review(app.store.agent_row(reviewer), "revise", "Cite the output.")
    assert call(app, reviewer, "bequeath", lessons=[lesson("Ask for the evidence")])[0]["recorded"]
    time.sleep(2.2)
    app.orch.complete_task(app.store.agent_row(c["worker"]), "Second draft, output cited.")
    two = app.db.one("SELECT * FROM tasks WHERE review_of=? AND id != ?", c["task"], one["id"])
    assert two["assignee_agent_id"] == reviewer                       # the same agent looks again
    time.sleep(0.03)
    app.orch.submit_review(app.store.agent_row(reviewer), "approve", "Addressed.")
    time.sleep(0.03)
    assert call(app, reviewer, "bequeath", lessons=[lesson("Check only what you raised")])[0]["recorded"]
    posts = by_id(app, thread_id=c["tid"])
    root = f"{c['task']}#1"
    assert posts[one["id"]]["author"]["agent_id"] == posts[two["id"]]["author"]["agent_id"] == reviewer
    assert [posts[i]["lead_in"] for i in (one["id"], two["id"])] == ["Asked for changes to Work 0", "Approved Work 0"]
    assert [posts[i]["reply_to"] for i in (one["id"], f"{c['task']}#2", two["id"])] == [root, one["id"], f"{c['task']}#2"]
    first, second = sorted((p for p in posts.values() if p["type"] == "legacy"), key=lambda p: p["ts"])
    assert (first["reply_to"], second["reply_to"]) == (one["id"], two["id"])     # each under the verdict it followed
    assert {p["root"] for p in posts.values() if p["type"] in ("handoff", "review", "legacy")} == {root}
    assert posts[root]["reply_count"] == 5


def test_work_rejected_in_review(tmp_path):
    app = make_app(tmp_path)
    c = crew(app)
    app.db.update("tasks", c["task"], reviewers='["reviewer", "challenger"]')
    app.orch.complete_task(app.store.agent_row(c["worker"]), "Rewrote it all in one function.")
    reviews = app.db.all("SELECT * FROM tasks WHERE review_of=? ORDER BY rowid", c["task"])
    time.sleep(0.03)
    app.orch.submit_review(app.store.agent_row(reviews[0]["assignee_agent_id"]), "reject", "The approach cannot work.")
    task = app.store.task_row(c["task"])
    assert task["status"] == "failed" and "## Rejected in review" in task["result"]
    log = json.loads(task["data"])["handoffs"]
    assert len(log) == 1 and (log[0]["attempt"], log[0]["status"], log[0]["body"]) == (1, "review", "Rewrote it all in one function.")
    posts = by_id(app, thread_id=c["tid"], types=["handoff", "review"])
    handoff, rejection = posts[f"{c['task']}#1"], posts[reviews[0]["id"]]
    assert set(posts) == {handoff["id"], rejection["id"]}                 # the other review was cancelled: it said nothing
    # The hand-in stays what its author wrote, when they wrote it; the rejection is the reviewer's post under it.
    assert (handoff["lead_in"], handoff["body"], handoff["meta"]["task"]["status"]) == \
        ("Finished Work 0", "Rewrote it all in one function.", "failed")
    assert (rejection["lead_in"], rejection["body"], rejection["reply_to"]) == ("Rejected Work 0", "The approach cannot work.", handoff["id"])
    assert handoff["ts"] <= rejection["ts"] and rejection["meta"]["review"] == {"verdict": "reject"}


# ---------------------------------------------------------------------- the scripted crew, end to end
def test_a_strict_iterating_mission_and_a_quick_order_read_as_a_feed(tmp_path):
    async def scenario(app: App):
        thread = app.store.create_thread("Roles")
        tid = thread["id"]
        app.post_user_message(tid, "Research, build a prototype and iterate on it; the check is strict")
        await until(lambda: app.db.one("SELECT 1 FROM missions WHERE thread_id=? AND status='done'", tid), timeout=90, what="the mission")
        await settled(app)
        app.post_user_message(tid, "quick: fix the typo in the README")
        await until(lambda: app.db.val("SELECT COUNT(*) FROM missions WHERE thread_id=? AND status='done'", tid) == 2, timeout=60, what="the solo order")
        await settled(app)
        posts = everything(app, thread_id=tid)
        consistent(posts)
        assert {p["type"] for p in posts} <= set(TYPES)
        crew_mission, solo = app.db.all("SELECT * FROM missions WHERE thread_id=? ORDER BY created_at, rowid", tid)
        one = {p["id"]: p for p in posts}
        start, end = f"{crew_mission['id']}#start", f"{crew_mission['id']}#end"
        checks = [p for p in posts if "acceptance" in p["meta"]]
        assert [p["lead_in"].split(": ")[1] for p in checks] == ["sent it back", "accepted"]
        assert [p["reply_to"] for p in checks] == [start, start] and one[end]["reply_to"] == checks[1]["id"]
        assert one[end]["lead_in"].startswith("Delivered: ") and one[start]["lead_in"] == "Commissioned a crew"
        # The engineer built, then polished: two hand-ins by one agent, each with the legacy that followed it.
        built = next(p for p in posts if p["lead_in"] == "Finished Build and run a prototype")
        polished = next(p for p in posts if p["lead_in"] == "Finished Polish the prototype")
        assert built["author"]["agent_id"] == polished["author"]["agent_id"]
        for legacy in (p for p in posts if p["type"] == "legacy"):
            parent = one.get(legacy["reply_to"])
            assert parent and parent["author"]["agent_id"] == legacy["author"]["agent_id"] and parent["ts"] <= legacy["ts"], legacy["lead_in"]
        assert {one[p["reply_to"]]["id"] for p in posts if p["type"] == "legacy" and p["author"]["agent_id"] == built["author"]["agent_id"]} \
            <= {built["id"], polished["id"]}
        # The reviewer who sent the report back is the one who approves the revision.
        verdicts = [p for p in posts if p["type"] == "review" and p["lead_in"].endswith("Write the final report")]
        assert [p["lead_in"].split(" Write")[0] for p in verdicts] == ["Asked for changes to", "Approved"]
        assert verdicts[0]["author"]["agent_id"] == verdicts[1]["author"]["agent_id"]
        # The solo order: the lead sent one engineer, whose hand-in is the report.
        s0, s1 = f"{solo['id']}#start", f"{solo['id']}#end"
        assert one[s0]["lead_in"].startswith("Sent an engineer to do this alone") and one[s0]["meta"]["mission"]["mode"] == "solo"
        hand_in = next(p for p in posts if p["type"] == "handoff" and p["mission_id"] == solo["id"])
        assert hand_in["reply_to"] == s0 and (one[s1]["lead_in"], one[s1]["body"]) == ("Reported back to the lead", "")
        relays = [p for p in posts if p["type"] == "conversation" and p["reply_to"] in (end, s1)]
        assert {p["reply_to"] for p in relays} == {end, s1}
    run(tmp_path, scenario)
