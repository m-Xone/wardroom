"""A Wardroom full of people at work, to look around in: three invented projects, played by a scripted model.

    ./wardroom demo               # or: python ops/demo.py, at http://127.0.0.1:7712

No API key, no cost, no sandbox and nothing of yours: the data folder is a new temporary one, which goes when it ends.
Everything but the words is real. The queue, the director's plan, the crew, their messages, the reviews that send work back, the files
and the memory are the engine's own, and what you write to an agent reaches it. The pictures in the README were made here.
"""
from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import signal
import sys
import tempfile
import threading
import webbrowser
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "core"))

from wardroom.llm import MockProvider  # noqa: E402

# What a crew does with a task: steps of (what the agent says, [(tool, arguments)]), then its result.
SAY, WRITE = "send_message", "fs_write"


def to(whom: str, body: str) -> tuple:
    return SAY, {"to": whom, "body": body}


def note(path: str, content: str) -> tuple:
    return WRITE, {"path": path, "content": content}


RIVER = {
    "ask": "Build a flood-warning map for the Alder valley. People there get a county-wide text today, usually too late. I want them to see what the river will do at "
           "their own street, a few hours ahead, on a phone.",
    "title": "Flood-warning map for the Alder valley",
    "ack": "This one is worth a full crew. I've filed it as a mission: gauge data and the forecast first, then the map and the alerts, with someone whose only job is to "
           "attack the forecast. I'll come back with something you can open.",
    "hello": "Two things decide whether this works: how early we can be right, and whether anybody understands the map in ten seconds. Start with the gauges.",
    "tasks": [
        ("gauges", "Survey the river gauges", "researcher", "Which gauges exist, how often they report, how far back the records go, and where the gaps are.", [], ["fact_checker"]),
        ("streets", "Turn water levels into streets", "architect", "Decide how a level at a gauge becomes a depth at a street, and what that costs to compute on a phone.", [], []),
        ("forecast", "Forecast the next six hours", "analyst", "Predict each gauge six hours ahead from rain and the gauges upstream. Say how wrong it is.", ["gauges"], ["reviewer"]),
        ("attack", "Try to break the forecast", "challenger", "Find the storms this forecast would have missed.", ["forecast"], []),
        ("map", "Build the map", "engineer", "A page that loads fast on a bad connection and shows one street, one colour, one time.", ["streets"], ["reviewer"]),
        ("alerts", "Decide who is told, and when", "engineer", "Alert rules that wake people for real floods and let them sleep through the rest.", ["forecast", "attack"], []),
        ("guide", "Write the one-page guide", "writer", "What the colours mean and what to do, for somebody reading it at 3 a.m.", ["map", "alerts"], ["reviewer"])],
    "work": {
        "gauges": ([
            ("Eleven gauges are listed for the valley. Checking which of them still report.", [note("river/gauges.md", "# Gauges in the Alder valley\n\n| Gauge | Reports every | Record since |\n|---|---|---|\n| Upper Alder | 15 min | 1987 |\n| Mill Bridge | 15 min | 1994 |\n| Fern Beck | 60 min | 2009 |\n")]),
            ("Fern Beck is the odd one out: hourly, and it stopped twice during storms.", [to("role:analyst", "Fern Beck went silent in both the 2015 and 2020 floods, just when it mattered. Treat it as missing during storms, or the forecast will look better than it is.")]),
        ], "**Nine of eleven gauges are usable.** Seven report every 15 minutes. Upper Alder leads Mill Bridge by 2 h 40 min on average, which is where our warning time comes from. Fern Beck fails in storms and should not be relied on. Table in `river/gauges.md`."),
        "streets": ([
            ("Comparing a full flood simulation with a lookup table per street.", [note("river/streets.md", "# From gauge to street\n\nA table per street: gauge level in, depth out. Made once from the terrain, 40 KB for the whole valley.\n")]),
            ("", [to("role:engineer", "You won't need a server for the map. Street depths fit in a 40 KB table, so the phone can work them out itself, even offline.")]),
        ], "**A lookup table per street, made in advance.** A live simulation takes 9 minutes per run; the table answers at once and is within 12 cm of it on the 2020 flood. 1,840 streets, 40 KB."),
        "forecast": ([
            ("Fitting on 2009-2019, holding back the 2020 flood to test on.", [to("role:researcher", "Do we have hourly rain for the hills above Upper Alder, or only for the town?")]),
            ("Six hours ahead the error is 18 cm. Three hours ahead it is 7.", [note("river/forecast.md", "# Forecast\n\n| Hours ahead | Typical error |\n|---|---|\n| 1 | 3 cm |\n| 3 | 7 cm |\n| 6 | 18 cm |\n")]),
            ("", [to("role:challenger", "Forecast is ready to be attacked. I'm least sure of it when the ground is already soaked.")]),
        ], "**Six hours of warning, typically within 18 cm; three hours, within 7 cm.** On the 2020 flood, which it had never seen, it crossed the danger level 5 h 10 min before the river did. Weakest on saturated ground."),
        "attack": ([
            ("Replaying every storm since 2009 against the forecast.", [to("role:analyst", "Found one you miss: February 2014. Snow melted under the rain and the river rose twice as fast as you said. Can you take temperature into account?")]),
            ("", [to("director", "One real hole, snowmelt. The analyst can close it with temperature data. Otherwise I could not break it: 22 of 23 storms caught, two false alarms in eleven years.")]),
        ], "**22 of 23 storms caught, 2 false alarms in 11 years.** The miss was snowmelt in February 2014. With temperature added it is caught too, 3 h 50 min ahead."),
        "map": ([
            ("Building it around one question: will my street flood, and when?", [note("river/web/index.html", "<!doctype html>\n<title>Alder valley</title>\n<main id=\"street\"></main>\n")]),
            ("First version loads in 0.9 s on a simulated 3G connection.", [to("role:writer", "The map uses three colours: clear, watch, leave. Please don't explain more than those three.")]),
        ], "**The map works, offline too.** Type a street, see one colour and one time. 61 KB in all, 0.9 s to load on slow 3G. Files under `river/web/`."),
        "alerts": ([
            ("Setting the threshold where a missed flood costs more than a false alarm.", [to("all", "Alerts go out at two levels only. 'Watch' is silent on the phone. 'Leave' rings through the night, and only at 80% certainty.")]),
        ], "**Two levels.** *Watch* arrives silently six hours ahead. *Leave* rings, at 80% certainty. Replayed over eleven years, the average street would have been woken twice, both times for a real flood."),
        "guide": ([
            ("Writing it to be read half asleep.", [note("river/guide.md", "# When your phone rings\n\n**Red: leave now.** Take your people, your pets and your medicine.\n")]),
        ], "**One page, 140 words.** Reads at a level a ten-year-old can follow. In `river/guide.md`.")},
    "reviews": {"forecast": ["The error is quoted for all days. Quote it for storm days alone: that is when people will rely on it.", "Storm days are now separate (18 cm at six hours). The numbers follow from the table."],
                "guide": ["Clear and short. It names the three colours the map uses and nothing else."], "map": ["Works with the network off, as claimed. The street search accepts misspellings."],
                "gauges": ["Checked the record lengths against the source for all nine gauges. They hold."]},
    "report": "## People in the Alder valley can get six hours' warning, for their own street\n\n- **Forecast:** 22 of 23 storms since 2009 caught, typically within 18 cm six hours ahead. The one it missed was "
              "snowmelt; temperature data fixes that.\n- **Map:** one street, one colour, one time. 61 KB, works offline.\n- **Alerts:** silent at *watch*, loud at *leave*. The average street would have been woken twice in eleven "
              "years, both for real floods.\n\n**Before launch:** the gauge at Fern Beck fails in storms. Replacing it would add about 40 minutes of warning.",
    "last": "The flood map is ready. It gives about **six hours' warning for each street**, and caught 22 of the 23 storms we replayed.\n\nTwo things for you:\n\n1. **Try the map** in `river/web/`. Type a street name.\n2. **One decision:** the gauge at "
            "Fern Beck goes silent in storms. Replacing it buys roughly 40 more minutes for the lower valley. Shall I draft the request to the county?",
    "lesson": ("Test a forecast on the days that matter", "Quote errors for storm days alone. An average over quiet days hides exactly the failures people will meet.")}

LAMP = {
    "ask": "We have a solar picnic lamp and 90 days. Work out how to launch it: who it's for, what it should cost, and what to do each week.",
    "title": "Launch plan for a solar picnic lamp",
    "ack": "On it. I've put this on the work queue as a mission: buyers and price first, then a week-by-week plan, and a fact-checker on every number.",
    "hello": "Ninety days is short. We pick one buyer and one price, and everything else follows from that.",
    "tasks": [
        ("buyers", "Find who really wants it", "researcher", "Which people buy lamps like this, where, and what annoys them about the ones they have.", [], ["fact_checker"]),
        ("rivals", "Compare the nine closest lamps", "analyst", "Price, brightness, hours of light, and what their one-star reviews say.", [], []),
        ("price", "Set the price", "analyst", "One price, with the margin and what happens if we are wrong.", ["buyers", "rivals"], ["challenger"]),
        ("story", "Write the promise", "writer", "One sentence, one picture, three proofs.", ["buyers"], []),
        ("weeks", "Plan the thirteen weeks", "architect", "What happens each week, who does it, and what would make us stop.", ["price", "story"], ["reviewer"])],
    "work": {
        "buyers": ([("Reading 1,200 reviews of lamps people take outside.", [note("lamp/buyers.md", "# Who buys it\n\n1. Families with small children\n2. Van campers\n3. Balcony gardeners\n")]),
                    ("", [to("role:writer", "The complaint that keeps coming back isn't brightness. It's 'it was empty when we needed it.' That may be your promise.")])],
                   "**Families with small children, by a distance.** 41% of the reviews mention children, and the top complaint is an empty lamp, not a dim one. Notes in `lamp/buyers.md`."),
        "rivals": ([("Lining up nine lamps by hours of light per euro.", [note("lamp/rivals.md", "# Nine lamps\n\n| | Price | Hours |\n|---|---|---|\n| Median | 39 | 9 |\n| Ours | ? | 22 |\n")])],
                   "**Ours lasts 22 hours; the median is 9.** Prices run from 19 to 79, half of them between 35 and 45. Nobody shows how much charge is left."),
        "price": ([("Three prices, tested against the margin and the rivals.", [to("director", "49 keeps a 58% margin and sits just above the crowd. At 39 we'd need twice the volume to end up in the same place.")])],
                  "**49.** Margin 58%. Above the median on purpose: 22 hours against 9 supports it. If week 4 sells under 300, go to 44, not lower."),
        "story": ([("Forty lines written, three worth keeping.", [note("lamp/promise.md", "# The promise\n\n**Still on when the kids fall asleep.**\n")])],
                  "**\"Still on when the kids fall asleep.\"** Proofs: 22 hours, a charge you can see, an hour of sun gives an evening."),
        "weeks": ([("Working backwards from the first warm weekend.", [note("lamp/weeks.md", "# Thirteen weeks\n\n- 1-3: samples to 40 families\n- 4: open orders\n")])],
                  "**Thirteen weeks, two gates.** Week 4: 300 orders or change the price. Week 9: returns under 4% or stop the ads. Plan in `lamp/weeks.md`.")},
    "reviews": {"weeks": ["Week 6 has the video and the shop opening on the same two people. Move one.", "The clash in week 6 is gone, and both gates have an owner."],
                "price": ["I argued for 39 and lost: the volume it needs is more than the category sells in spring."], "buyers": ["Recounted a sample of 100 reviews: 43 mention children. The claim holds."]},
    "report": "## Sell it to families, at 49, with one promise\n\n- **Buyer:** families with small children.\n- **Price:** 49, a 58% margin.\n- **Promise:** *Still on when the kids fall asleep.*\n- **Plan:** thirteen weeks with two points where we would "
              "change course.",
    "last": "The launch plan is ready: **families with small children, at 49, with the promise \"Still on when the kids fall asleep.\"** The surprise was that nobody complains about brightness. They complain that the lamp is empty when they need it.",
    "lesson": ("Read the one-star reviews first", "What people complain about in rival products says more about a promise than what they praise.")}

BACKLOG = {
    "ask": "Our support backlog has doubled since autumn. Find out why, and design a way to halve it by spring without hiring.",
    "title": "Halve the support backlog by spring",
    "ack": "I've put a crew on it. They'll start with the tickets themselves, before anybody proposes a fix.",
    "hello": "No solutions until we know what the tickets are. Then the smallest change that removes the most of them.",
    "tasks": [
        ("tickets", "Sort six months of tickets", "analyst", "What are people asking, and which questions grew since autumn?", [], ["fact_checker"]),
        ("floor", "Follow a ticket from start to end", "researcher", "Where does a ticket wait, and for whom?", [], []),
        ("fixes", "Design the three best fixes", "architect", "Ranked by tickets removed per week of work.", ["tickets", "floor"], ["challenger"]),
        ("plan", "Write the plan for spring", "architect", "Who does what by when, and how we will know.", ["fixes"], ["reviewer"])],
    "work": {
        "tickets": ([("4,812 tickets. Grouping them by what people wanted, not by the label they got.", [note("support/tickets.md", "# What people ask\n\n| | Autumn | Now |\n|---|---|---|\n| Where is my refund? | 6% | 31% |\n| Reset my password | 11% | 12% |\n")]),
                     ("", [to("role:researcher", "Refund questions went from 6% to 31% in the week of the new checkout. Can you see where those tickets wait?")])],
                    "**One question explains most of it: \"Where is my refund?\"** From 6% of tickets to 31%, starting the week the new checkout went live."),
        "floor": ([("Timing 60 tickets from arrival to answer.", [to("role:architect", "A refund ticket is answered in 4 minutes and waits 3 days. It waits for one person in finance.")])],
                  "**Tickets wait; they are not slow to answer.** Median 4 minutes of work, 3 days in a queue, nearly always for the same approval."),
        "fixes": ([("Ranking by tickets removed for each week of work.", [note("support/fixes.md", "# Fixes\n\n1. Show the refund's status in the receipt\n2. Approve small refunds automatically\n3. Password link on the sign-in page\n")])],
                  "**Show the refund's status in the receipt.** It removes about 900 tickets a month for one week of work. Second: approve refunds under 50 automatically."),
        "plan": ([("Two fixes, five weeks, one number to watch.", [note("support/plan.md", "# Plan\n\nWeek 1: status in receipts. Week 3: small refunds approve themselves.\n")])],
                 "**Two fixes in five weeks.** We watch one number, tickets older than two days. Plan in `support/plan.md`.")},
    "reviews": {"plan": ["It says what we will do and not what would tell us it failed. Add that.", "The stop condition is there now, and it is measurable."], "tickets": ["Re-sorted 200 tickets blind. 94% agreement."],
                "fixes": ["I looked for abuse of automatic refunds under 50. The exposure is about 300 a month. Worth it."]},
    "report": "## Show people where their refund is\n\nRefund questions grew from 6% to 31% of all tickets. Two changes take five weeks and should remove about 1,100 tickets a month, a little more than half the backlog's growth.",
    "last": "Found it. **Nearly a third of your tickets are now one question: \"Where is my refund?\"** It started the week the new checkout went live. Showing the refund's status in the receipt takes a week and should remove about 900 tickets a month.",
    "lesson": ("Sort tickets by what people wanted", "Labels are chosen in a hurry. Reading a sample and grouping by intent showed in an hour what the labels had hidden for months.")}

STORIES = {s["title"]: s for s in (RIVER, LAMP, BACKLOG)}


class Players(MockProvider):
    """The scripted model with these stories for a script. What is not in them is played as in `start --mock`."""

    def __init__(self, delay: float):
        super().__init__(delay)
        self.at: dict[tuple, int] = {}             # how far each agent is with its task
        self.asked: dict[str, dict] = {}           # lead -> the story it was asked for
        self.store = None

    @staticmethod
    def _story(h: dict) -> dict | None:
        return STORIES.get((h.get("mission") or {}).get("title"))

    def _lineage(self, h: dict):
        known = super()._lineage(h)
        story = self._story(h)
        if known and story and known[1][0][1].get("lessons"):
            title, content = story["lesson"]
            return "", [("bequeath", {"lessons": [{"action": "add", "scope": "family", "title": title, "content": content, "why": "It changed the result of this mission."}] if h.get("role") == "director" else []})]
        return known

    def _lead_item(self, item: dict, h: dict):
        body = item.get("body", "")
        if item["kind"] == "user_message":
            story = next((s for s in STORIES.values() if s["ask"] == body), None)
            if story:
                self.asked[h["agent"]["id"]] = story
                return "", [("submit_work_order", {"title": story["title"], "brief": story["ask"]})]
        if item["kind"] == "mission_report":
            story = next((s for t, s in STORIES.items() if t in body or s["report"][:60] in body), None)
            if story:
                return story["last"], []
        return super()._lead_item(item, h)

    def _order_filed(self, h: dict) -> str:                                             # type: ignore[override]
        return (self.asked.get((h.get("agent") or {}).get("id")) or {}).get("ack") or MockProvider._order_filed(h)

    def _worker(self, h: dict):
        said, calls = super()._worker(h)
        return {"Legacy recorded.": "Passed on what I learned.", "Handed off.": "That's mine done."}.get(said, said), calls

    def _director(self, h: dict):
        story = self._story(h)
        if story:
            kinds, done = {i["kind"] for i in h.get("inbox", [])}, self._done(h)
            if "mission_kickoff" in kinds and not done:
                return story["hello"], [("plan_tasks", {"tasks": [
                    {"key": key, "title": title, "role": role, "description": text, "depends_on": after, "reviewers": reviewers}
                    for key, title, role, text, after, reviewers in story["tasks"]]})]
            if "plan_tasks" in done:
                return f"The plan is on the board: {len(story['tasks'])} tasks, and whatever can run side by side does.", []
            if h.get("open_tasks", 1) == 0 and not done and h["mission"].get("status") == "running":
                return "Everything is in and reviewed. Pulling it together.", [("complete_mission", {"report": story["report"]})]
        return super()._director(h)

    def _work(self, h: dict, done: set, task: dict, kinds: set):
        story = self._story(h)
        if not story or "complete_task" in done or "submit_review" in done or task.get("status") != "running":
            return super()._work(h, done, task, kinds)
        who = (h["agent"]["id"], task.get("id"))
        if task.get("kind") == "acceptance":
            return "Opening what the report names, and checking it against what was asked.", [("submit_review", {"verdict": "approve", "findings": "Opened every file the report names. The claims match them, and it answers what was asked."})]
        if task.get("kind") == "review":
            key = next((k for k in story["reviews"] if k in str(task.get("key"))), "")
            said = story["reviews"].get(key) or ["Checked against the brief. Nothing stands in the way."]
            attempt = int(h.get("reviewed_attempt") or 1)
            again = attempt == 1 and len(said) > 1
            return "", [("submit_review", {"verdict": "revise" if again else "approve", "findings": said[min(attempt, len(said)) - 1]})]
        steps, result = story["work"].get(task.get("key"), ([], ""))
        if not result:
            return super()._work(h, done, task, kinds)
        if "review_feedback" in kinds and not done:
            return "Fair point. Changing it.", [("complete_task", {"result": result + "\n\n*Revised after review.*"})]
        n = self.at[who] = self.at.get(who, -1) + 1
        if n < len(steps):
            said, calls = steps[n]
            return said, [self._reaches(h, name, args) for name, args in calls]
        return "", [("complete_task", {"result": result})]

    def _reaches(self, h: dict, name: str, args: dict) -> tuple:
        """Whoever a message is for may not be on the crew yet. Then the director passes it on."""
        role = args["to"].partition("role:")[2] if name == SAY else ""
        if role and not self.store.db.val("SELECT 1 FROM agents WHERE mission_id=? AND role=? AND status != 'retired' AND id != ? AND task_id IN "
                                              "(SELECT id FROM tasks WHERE status NOT IN ('done','failed','cancelled'))", h["mission"]["id"], role, h["agent"]["id"]):
            return SAY, {"to": "director", "body": f"For the {role}, once there is one: {args['body']}"}
        return name, args


def make(port: str, delay: float):
    """The application over a fresh data folder, with the scripted people."""
    home = Path(tempfile.mkdtemp(prefix="wardroom-demo-"))          # a new name that nobody can foresee, for this user alone
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    os.environ.update({"WARDROOM_HOME": str(home), "WARDROOM_PORT": port, "WARDROOM_LLM": "mock", "WARDROOM_DOCKER": "docker-not-used-by-the-demo",
                       "STOA_URL": "http://127.0.0.1:1", "WARDROOM_SANDBOX_MODE": "off"})
    from wardroom import api, config
    cfg = config.load()
    app = api.create_app(cfg)
    core = app.state.core
    core.provider = Players(delay)
    core.provider.store = core.store
    core.store.memory_create(kind="memory", scope="global", title="How I like results", content="Lead with the answer. Then what you are unsure about. Then the rest.")
    core.store.memory_create(kind="lesson", scope="family", role="engineer", title="Measure on a slow connection", content="A page that is quick on this machine says nothing. Try slow 3G before calling it done.")
    return app, cfg, core


async def play(core, every: float) -> None:
    """The three requests, one after the other, as somebody would type them."""
    for story in (BACKLOG, LAMP, RIVER)[:int(os.environ.get("WARDROOM_DEMO_PROJECTS", "3"))]:
        thread = core.store.create_thread(story["title"])
        core.post_user_message(thread["id"], story["ask"])
        await asyncio.sleep(every)


def main() -> None:
    from wardroom.__main__ import serve
    port = os.environ.get("WARDROOM_DEMO_PORT", "7712")
    app, cfg, core = make(port, float(os.environ.get("WARDROOM_DEMO_DELAY", "0.09")))
    start = core.start

    async def begin() -> None:
        await start()
        core.playing = asyncio.create_task(play(core, float(os.environ.get("WARDROOM_DEMO_EVERY", "6"))))
    core.start = begin
    address = f"http://127.0.0.1:{port}/#login={app.state.access.new_code()}"
    print(f"Open within two minutes:  {address}", flush=True)
    if os.environ.get("WARDROOM_DEMO_OPEN"):
        threading.Timer(1.5, webbrowser.open, (address,)).start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))          # the server hands it on once it has stopped; leaving this way, the folder goes too
    serve(app, cfg)


if __name__ == "__main__":
    main()
