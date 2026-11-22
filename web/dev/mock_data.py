"""Seed data for the throwaway Wardroom mock server (dev only; not the real backend)."""
import datetime as dt
import itertools

_ids = itertools.count(1)


def now(offset_s: float = 0.0) -> str:
    t = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=offset_s)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def nid(prefix: str) -> str:
    return f"{prefix}_{next(_ids):04d}"


MODELS = [
    {"id": "claude-opus-5-5", "label": "Claude Opus 5.5", "input_per_mtok": 4.0, "output_per_mtok": 20.0},
    {"id": "claude-sonnet-5", "label": "Claude Sonnet 5", "input_per_mtok": 2.0, "output_per_mtok": 10.0},
    {"id": "claude-haiku-5", "label": "Claude Haiku 5", "input_per_mtok": 0.8, "output_per_mtok": 4.0},
]
ROLES = [
    ("lead", "Talks with you and writes work orders"), ("director", "Plans missions and staffs the crew"),
    ("planner", "Breaks goals into task graphs"), ("architect", "Designs systems and interfaces"),
    ("researcher", "Finds and reads sources"), ("engineer", "Writes and runs code"),
    ("analyst", "Works with data"), ("writer", "Drafts prose"), ("creator", "Makes visual and media assets"),
    ("reviewer", "Checks work against the brief"), ("challenger", "Argues the other side"),
    ("fact_checker", "Verifies claims against sources"),
]

SETTINGS = {
    "llm": {"mode": "mock", "api_key": {"present": True, "source": "file"}},
    "models": MODELS,
    "efforts": ["low", "medium", "high", "xhigh", "max"],
    "roles": [{"id": r, "label": r.replace("_", " ").title(), "description": d} for r, d in ROLES],
    "profile": {"verbosity": "normal", "tone": "direct", "instructions": "Prefer metric units. Be concise."},
    "defaults": {"lead_model": "claude-opus-5-5", "lead_effort": "medium", "crew_model": "claude-sonnet-5",
                 "crew_effort": "high", "role_models": {"researcher": "claude-haiku-5"}},
    "limits": {"max_concurrent_agents": 12, "max_agents_per_mission": 24, "max_concurrent_missions": 4, "max_review_rounds": 3},
    "sandbox": {"available": True, "runtime": "runsc", "image": "wardroom-sandbox:latest", "detail": "gVisor runsc via Docker 27.3"},
    "stoa": {"available": True, "base_url": "http://localhost:7800"},
    "version": "0.1.0-mock",
}

MEMORY = [
    {"kind": "memory", "scope": "global", "title": "Prefers metric units", "content": "Always use **metric** units and 24-hour times.",
     "tags": ["preferences"], "pinned": True, "source": "user"},
    {"kind": "memory", "scope": "global", "title": "Lives in Lisbon", "content": "Home base is Lisbon, Portugal (UTC+0 / +1 in summer).",
     "tags": ["profile", "travel"], "pinned": False, "source": "agent"},
    {"kind": "note", "scope": "global", "title": "House style for reports",
     "content": "# House style\n\n- Lead with the answer\n- Tables for comparisons\n- Cite sources inline\n\n```md\n## Summary\n...\n```",
     "tags": ["writing", "preferences"], "pinned": False, "source": "user"},
    {"kind": "memory", "scope": "global", "title": "Allergic to shellfish", "content": "Never suggest shellfish restaurants.",
     "tags": ["profile", "food"], "pinned": False, "source": "agent"},
]

APPS = [
    {"name": "trip-planner", "kind": "service", "status": "running", "status_detail": "", "release": 3,
     "description": "Interactive itinerary planner with a map and day-by-day budget."},
    {"name": "reading-list", "kind": "static", "status": "stopped", "status_detail": "stopped by user", "release": 1,
     "description": "Static reading list generated from saved notes."},
    {"name": "budget-dash", "kind": "service", "status": "crashed", "status_detail": "exit code 1: Error: Cannot find module 'express'",
     "release": 2, "description": ""},
]

FILES = {
    "README.md": "# Trip planner\n\nWorkspace for the **trip planner** mission.\n\n- `src/` application code\n- `research/` notes\n\n| File | Purpose |\n|---|---|\n| server.js | HTTP server |\n",
    "src/server.js": "const http = require('http');\n\nconst port = process.env.PORT || 3000;\n\nhttp.createServer((req, res) => {\n  res.writeHead(200, {'Content-Type': 'text/html'});\n  res.end('<h1>Trip planner</h1>');\n}).listen(port, () => console.log('listening on', port));\n",
    "src/itinerary.json": '{\n  "days": [\n    {"day": 1, "city": "Kyoto", "budget_eur": 140},\n    {"day": 2, "city": "Nara", "budget_eur": 95}\n  ]\n}\n',
    "research/notes.md": "## Kyoto in November\n\nPeak foliage is usually **mid to late November**.\n\n> Book Kiyomizu-dera evening entry in advance.\n",
    "assets/logo.svg": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120"><rect width="120" height="120" rx="24" fill="#3b5bdb"/><path d="M30 86V44l30-16 30 16v42" fill="none" stroke="#fff" stroke-width="8" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    "data/export.bin": None,
}

# (key, title, role, depends_on keys, reviewers)
PLAN = [
    ("T1", "Research Kyoto and Nara highlights for November", "researcher", [], ["fact_checker"]),
    ("T2", "Design the itinerary data model and API", "architect", [], []),
    ("T3", "Build the planner server and UI", "engineer", ["T1", "T2"], ["reviewer"]),
    ("T4", "Write the day-by-day guide copy", "writer", ["T1"], ["reviewer"]),
    ("T5", "Stress-test the budget assumptions", "challenger", ["T1"], []),
    ("T6", "Deploy to Stoa and smoke-test", "engineer", ["T3", "T4"], []),
]

CREW = [("planner", "Planner"), ("researcher", "Researcher 1"), ("architect", "Architect"), ("engineer", "Engineer 1"),
        ("writer", "Writer"), ("challenger", "Challenger"), ("reviewer", "Reviewer"), ("fact_checker", "Fact checker")]

BUS_LINES = [
    ("director", "all", "everyone", "Plan is up: **6 tasks**. Researcher and Architect start now; the rest unblock as results land."),
    ("researcher", "role:engineer", "Engineers", "Foliage peaks ~Nov 20-28. Tofuku-ji and Eikando are must-sees; both need timed entry."),
    ("architect", "role:engineer", "Engineers", "Data model is in `src/itinerary.json`. Each day has `city`, `stops[]`, `budget_eur`."),
    ("engineer", "director", "Director", "Server boots in the sandbox on port 3000. Preview is up."),
    ("challenger", "role:writer", "Writers", "The 140 EUR/day Kyoto budget ignores the *accommodation tax*. Flag it in the copy."),
    ("fact_checker", "role:researcher", "Researchers", "Checked 9 claims, 8 hold. Eikando evening hours end **Dec 3**, not Dec 10."),
    ("reviewer", "role:engineer", "Engineers", "Review of T3: map pins overlap below 480px. Otherwise good. Sending back once."),
    ("writer", "all", "everyone", "Guide copy draft is in `research/guide.md`. 1,200 words."),
]

SCRIPTS = {
    "researcher": [("think", "Need current foliage forecasts and opening hours. Start broad, then verify dates."),
                   ("server_tool", "web_search", {"query": "Kyoto autumn foliage forecast November peak dates"}, "12 results. Peak expected Nov 20-28 in central Kyoto."),
                   ("text", "Foliage peaks in **late November**. Top stops: Tofuku-ji, Eikando, Kiyomizu-dera. Nara is a half-day trip.")],
    "architect": [("think", "Keep the model flat: days, stops, costs. The UI only needs one fetch."),
                  ("tool", "write_file", {"path": "src/itinerary.json", "content": "{ \"days\": [...] }"}, "wrote 412 bytes", False),
                  ("text", "Data model written. One `GET /api/itinerary` endpoint serves everything the UI needs.")],
    "engineer": [("think", "Scaffold the server first, then the page. Run it in the sandbox to check it boots."),
                 ("tool", "write_file", {"path": "src/server.js", "content": "const http = require('http'); ..."}, "wrote 310 bytes", False),
                 ("exec", "npm install && node src/server.js & sleep 1 && curl -s localhost:3000 | head -3",
                  "added 57 packages in 2.1s\nlistening on 3000\n<h1>Trip planner</h1>\n", 0),
                 ("tool", "sandbox_exec", {"command": "npm test"}, "Error: no test specified", True),
                 ("text", "Server is up on port 3000 and the preview responds. No tests are defined yet.")],
    "writer": [("think", "Lead with the answer, short paragraphs, one table per day."),
               ("text", "## Day 1: Kyoto east side\n\nStart at **Kiyomizu-dera** at opening, walk Sannenzaka, lunch near Gion.")],
    "challenger": [("think", "What breaks this plan? Crowds, weather, budget."),
                   ("text", "Three risks: peak-week crowds at Tofuku-ji, rain (30% of late-November days), and an understated budget.")],
    "reviewer": [("text", "Checked the build against the brief. One layout issue under 480px; everything else meets the bar.")],
    "fact_checker": [("server_tool", "web_search", {"query": "Eikando evening illumination dates"}, "Official site: Nov 15 to Dec 3."),
                     ("text", "8 of 9 claims verified. Corrected the Eikando end date.")],
    "planner": [("text", "Proposed graph: research and design in parallel, then build and copy, then challenge, then deploy.")],
}

LEAD_REPLY = ("Got it. Here is what I can do right away:\n\n1. Check what we already know from memory\n2. Sketch an approach\n"
              "3. Hand real work to the director as a **mission**\n\n```bash\n# example\ncurl http://trip-planner.localhost:7800/\n```\n\n"
              "Say *build it* and I will open a mission.")
