# Wardroom service contracts

Two services, two contracts. `wardroom-core` (port **7700**) is the control plane and serves the web app.
`stoa` (port **7800**) hosts web apps built by agents. The browser only ever talks to core; core talks to Stoa.

All bodies are JSON (UTF-8). Timestamps are ISO-8601 UTC strings (`2026-11-15T19:04:11.123Z`).
IDs are opaque strings with a type prefix (`th_`, `ag_`, `mi_`, `tk_`, `msg_`, `bm_`, `sb_`, `me_`, `sc_`).
Errors: non-2xx with `{"error": "human readable message"}`.

---

## 1. Core REST API (`http://localhost:7700/api`)

### 1.1 Objects

```jsonc
// Thread
{ "id": "th_…", "title": "string", "created_at": "…", "updated_at": "…", "archived": false,
  "lead_agent_id": "ag_…",
  "settings": { "model": "claude-opus-5-5", "effort": "medium",       // effort: low|medium|high|xhigh|max
                "verbosity": "normal",                               // terse|normal|detailed
                "tone": "", "instructions": "" },                    // free text, may be empty
  "state": "idle",            // idle | working (any agent running/queued) | waiting (open mission, nobody running)
  "unread": 0, "open_missions": 0, "active_agents": 0,
  "open_questions": 0,        // questions from the lead (ask_user) that the user has not answered
  "last_message": { "role": "agent", "preview": "first 160 chars", "created_at": "…" } }   // or null

// Message (the human-visible conversation of a thread)
{ "id": "msg_…", "thread_id": "th_…", "seq": 12, "role": "user",     // user | agent | notice
  "agent_id": null, "content": "markdown", "created_at": "…",
  "meta": {} }   // a question from the lead (role "agent"): {"kind":"question","status":"open"|"answered",
                 //   "options":[{"label","description"}] (may be empty), "mission_ids":["mi_…"],
                 //   "answer":{"text","via":"option"|"other"|"message","option":"<label>"|null}, "answered_at", "reminded_at"};
                 // the user message that answers one: {"kind":"answer","question_id":"msg_…"}
                 // notice examples: {"kind":"mission_started","mission_id":"mi_…"}, {"kind":"mission_finished","mission_id":"mi_…","status":"done"},
                 //                  {"kind":"settings_changed","changes":{"model":"…"}}, {"kind":"error","detail":"…"},
                 //                  {"kind":"succession","from_agent_id":"ag_…","to_agent_id":"ag_…"}   ("Lead handed over to Lead II")

// Agent (every agent is a permanent session; wakeable until it retires)
{ "id": "ag_…", "thread_id": "th_…", "mission_id": null, "task_id": null,
  "role": "lead",             // lead | director | planner | architect | researcher | engineer | analyst | writer | creator
                              //      | reviewer | challenger | fact_checker   (open set — render unknown roles generically)
  "name": "Researcher 2",     // an heir takes its predecessor's name plus a roman numeral: "Lead II", "Engineer 4 III"
  "model": "claude-opus-5-5", "effort": "high",
  "status": "idle",           // idle | queued | running | waiting | error | retired
                              // retired = it handed its seat to `heir_id`; final, never woken again, transcript still readable
  "activity": "short phrase describing what it is doing right now, or ''",
  "pending_inbox": 0, "turns": 3, "created_at": "…", "last_active_at": "…",
  "usage": { "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0 },
  "error": null,
  // lineage (§1.7)
  "parent_id": null,          // the agent of the same role it descends from; may name an agent that no longer exists
                              // (its thread was deleted), so look it up defensively
  "generation": 1,            // parent's generation + 1; 1 with no parent
  "heir_id": null,            // set when retired: the agent that took the seat over (always in the same thread)
  "retired_at": null,
  "elder": false,             // true while it has been asked to hand its seat over and has not yet done so
  "age": { "tokens": 41200,   // prompt size of its latest model request (uncached input + cache read + cache write)
           "lifespan": 120000,  // the `lifespan_tokens` limit; 0 when ageing is switched off
           "pct": 34.3 } }    // 100 * tokens / lifespan, one decimal, NOT capped at 100; 0.0 when lifespan is 0

// Mission (a work order picked up from the work queue; run by a director agent)
{ "id": "mi_…", "thread_id": "th_…", "title": "string", "brief": "markdown",
  "status": "queued",         // queued | running | done | failed | cancelled
  "director_agent_id": "ag_…", "created_at": "…", "started_at": null, "finished_at": null,
  "report": null,             // markdown when finished
  "counts": { "tasks": 8, "done": 3, "running": 2, "failed": 0 },
  "spent_usd": 1.42, "budget_usd": 20.0,   // model usage of every agent on the mission, at list prices; budget 0 = none
  "hold": null }              // or { "reason": "budget" | "waiting" | "paused" | "error" | "stalled", "detail": "…", "since": "…" }
                              // while the mission is open but deliberately not being driven forward (ARCHITECTURE §3)

// Task (thread task queue; mission_id null + kind "todo" = the thread's own to-do list)
{ "id": "tk_…", "thread_id": "th_…", "mission_id": "mi_…", "key": "T3", "kind": "work",   // work | review | todo
  "title": "string", "description": "markdown", "role": "researcher",
  "status": "blocked",        // blocked | ready | running | review | done | failed | cancelled
  "assignee_agent_id": null, "depends_on": ["tk_…"], "review_of": null, "reviewers": ["reviewer"],
  "attempt": 1, "result": null, "created_by": "ag_… or 'user'", "created_at": "…", "updated_at": "…" }

// BusMessage (agent-to-agent traffic inside a thread)
{ "id": "bm_…", "thread_id": "th_…", "mission_id": "mi_…", "from_agent_id": "ag_…", "from_name": "Researcher 2",
  "to": "all",                // all | lead | director | role:<role> | ag_…
  "to_name": "everyone", "body": "markdown", "created_at": "…" }

// Sandbox
{ "id": "sb_…", "thread_id": "th_…", "name": "main", "image": "wardroom-sandbox:latest", "runtime": "runsc",
  "network": "egress",        // egress | none
  "status": "running",        // creating | running | stopped | destroyed | error
  "created_by": "ag_…", "created_at": "…", "last_used_at": "…",
  "previews": [ { "port": 3000, "url": "http://p-ab12cd.localhost:7800/" } ] }

// Memory item (one of four levels; the rules are in §1.4)
{ "id": "me_…", "kind": "memory",   // memory | note | lesson
  "scope": "global",                 // global | family | thread | mission
  "thread_id": null,                 // set for scope thread and mission (a mission's thread); null for global and family
  "mission_id": null,                // set for scope mission only
  "role": null,                      // set for lessons only: the role the lesson is for ("lead", "engineer", …)
  "title": "string", "content": "markdown", "tags": ["string"],
  "pinned": false,                   // sorts first; a pinned lesson is never displaced from a full estate
  "locked": false,                   // user lock: agents may keep (endorse) it but not revise, drop, edit or delete it
  "source": "user",                  // user | agent
  "author": null,                    // or { "agent_id": "ag_…", "name": "Engineer 3", "generation": 2 } for an item written
                                     // by an agent. `name` is kept after the agent's thread is deleted (null only if unknown)
  "status": "active",                // active | retired (kept, shown nowhere to agents, restorable by the user)
  "retired_reason": null,            // "dropped by successors" | "displaced by a newer lesson" | "retired by the user"
  "stats": { "kept": 0, "revised": 0, "dropped": 0 },   // the track record: verdicts of the agents that inherited it
  "source_ref": null,                // free-text citation: a task key ("task build"), a file path, a message id
  "created_at": "…", "updated_at": "…" }   // updated_at changes when the item is edited or revised, not when it is kept or dropped

// MemoryEvent (one row of an item's history, §1.4)
{ "ts": "…", "op": "kept",           // created | kept | revised | dropped | retired | restored | edited | displaced
  "agent_id": "ag_…", "agent_name": "Engineer 5", "generation": 3,   // all three null when the user did it
  "note": "why, or what changed, or null",
  "before": null }                   // the previous content, for `revised` and for an `edited` that changed the content

// Schedule (a future or recurring wake-up for an agent)
{ "id": "sc_…", "thread_id": "th_…", "agent_id": "ag_…", "note": "why", "next_run_at": "…",
  "every_seconds": null, "enabled": true }

// TranscriptItem (one entry of an agent's private transcript, normalised for display)
{ "seq": 41, "role": "assistant",   // user | assistant | system
  "created_at": "…",
  "blocks": [
    { "type": "text", "text": "…" },
    { "type": "thinking", "text": "summary, may be ''" },
    { "type": "tool_use", "id": "toolu_…", "name": "sandbox_exec", "input": { } },
    { "type": "tool_result", "tool_use_id": "toolu_…", "is_error": false, "text": "…(truncated for display)" },
    { "type": "server_tool", "name": "web_search", "input": { } },          // tool run by the model provider
    { "type": "server_tool_result", "name": "web_search", "text": "summary" },
    { "type": "inbox", "kind": "user_message", "from": "user", "text": "…" },  // an item delivered from the agent's work queue
                                     // kinds include: context (the session context, where a newborn's inherited lessons are),
                                     // legacy (asked what to pass on), succession (asked to hand over), inheritance (what an heir is handed)
    { "type": "system", "text": "operator instruction injected mid-conversation" },
    { "type": "compaction", "text": "context was compacted" } ] }
```

### 1.2 Threads & conversation (Interface 1)

| Method & path | Body | Returns |
|---|---|---|
| `GET /threads?archived=0` | | `Thread[]`, most recently updated first |
| `POST /threads` | `{title?, message?}` | `Thread` (creates its lead agent; if `message` is given it is posted as the first user message) |
| `GET /threads/{id}` | | `Thread` |
| `PATCH /threads/{id}` | `{title?, archived?, settings?}` (settings is a partial merge) | `Thread` |
| `DELETE /threads/{id}` | | `{ok:true}` — irreversibly deletes the thread, its agents, sandboxes and workspace, and its thread- and mission-scope memory with their history. Family lessons and global memory stay (their `author` keeps its name) |
| `GET /threads/{id}/messages?after_seq=0&limit=500` | | `Message[]` ascending |
| `POST /threads/{id}/messages` | `{content}` | `Message` (also enqueues it for the lead agent) |
| `POST /messages/{id}/answer` | `{option: "<label>"}` or `{text}` | `{question: Message, message: Message}` — answers an open question: closes it, posts the answer as a user message and wakes the lead with it. A message typed with `POST /threads/{id}/messages` also closes the thread's open questions |
| `POST /threads/{id}/read` | | `{ok:true}` — zeroes `unread` |
| `POST /threads/{id}/interrupt` | | `{ok:true}` — asks every running agent in the thread to stop at the next step |
| `GET /threads/{id}/todos` | | `Task[]` with `kind:"todo"` |
| `POST /threads/{id}/todos` | `{title, description?}` | `Task` |
| `PATCH /tasks/{id}` | `{title?, description?, status?}` | `Task` |
| `DELETE /tasks/{id}` | | `{ok:true}` (todos only) |
| `GET /threads/{id}/schedules` | | `Schedule[]` |
| `DELETE /schedules/{id}` | | `{ok:true}` |

### 1.3 Activity (Interface 2)

| Method & path | Returns |
|---|---|
| `GET /threads/{id}/activity` | `{thread: Thread, agents: Agent[], missions: Mission[], tasks: Task[], bus: BusMessage[] (latest 300, ascending), sandboxes: Sandbox[], usage: Usage}` |
| `GET /activity` | `{agents: Agent[] (status running/queued/waiting, all threads), missions: Mission[] (queued/running), threads: {id,title}[], usage_today: Usage, queue_depth: int}` |
| `GET /threads/{id}/usage/requests?limit=500` | every model request for the thread, oldest first: `[{id, ts, agent_id, agent, role, model, input_tokens (uncached), cache_write_tokens, cache_read_tokens, prompt_tokens (the three summed), cached_pct, output_tokens, cost_usd}]` |
| `GET /agents/{id}` | `Agent` |
| `GET /agents/{id}/transcript?after_seq=0&limit=200` | `{items: TranscriptItem[], last_seq: int}` ascending; use `before_seq` instead of `after_seq` to page backwards (returns the `limit` items below it) |
| `POST /agents/{id}/message` `{content}` | `{ok:true}` — puts a message from the user straight into that agent's work queue. A message to a retired agent goes to whoever holds its seat now |
| `POST /agents/{id}/interrupt` | `{ok:true}` |
| `POST /agents/{id}/retire` | `{ok:true}` — asks the agent to hand its seat to a successor now, whatever its age (§1.7). `409` if it has already retired or has no open work to hand over; asking twice is harmless |
| `GET /agents/{id}/lineage` | the agent's place in its family (§1.7) |
| `POST /missions/{id}/cancel` | `Mission` |
| `POST /missions/{id}/budget` `{budget_usd}` or `{add_usd}` | `Mission` — sets the spending budget (0 = none), or raises it by `add_usd` above the larger of the budget and what is spent; a mission paused at its budget resumes once the budget exceeds what it has spent |
| `GET /missions/{id}` | `Mission` |
| `GET /missions/{id}/timeline` | `{mission_id, start, end (null while open), lanes: [{agent_id, name, role, status, task, spans: [{start, end (null = in progress), kind: "model"\|"tool", label}]}]}` — when each crew agent was waiting on the model or running tools, rebuilt from transcript timestamps |
| `GET /threads/{id}/files?path=` | `{path, entries: [{name, path, type:"file"|"dir", size, modified_at}]}` (the thread workspace) |
| `GET /threads/{id}/files/content?path=` | `{path, size, truncated: bool, binary: bool, text: "…"}` (max 400 KB of text) |
| `GET /threads/{id}/files/raw?path=` | the raw file bytes (download / images) |
| `POST /sandboxes/{id}/stop`, `POST /sandboxes/{id}/destroy` | `Sandbox` |

`Usage` = `{input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, requests}`.

### 1.4 Memory & notes

| Method & path | Body | Returns |
|---|---|---|
| `GET /memory?kind=&scope=&thread_id=&role=&mission_id=&status=&q=` | all filters optional; `status` is `active` (the default), `retired` or `all` (anything else is a `400`); `q` is a case-insensitive substring over title/content/tags | `Memory[]`, pinned first, then recently updated (at most 500) |
| `POST /memory` | `{kind, scope, title, content?, thread_id?, mission_id?, role?, tags?, pinned?, locked?, source_ref?}` | `Memory` (`source:"user"`, `author:null`, `status:"active"`) |
| `PATCH /memory/{id}` | any of `{title, content, tags, pinned, locked, kind, scope, thread_id, mission_id, role, status, source_ref}` | `Memory`. `status:"active"` restores a retired item, `status:"retired"` retires one. A field left out or sent as `null` is unchanged; send `""` to clear `source_ref` |
| `DELETE /memory/{id}` | | `{ok:true}` (its history goes with it) |
| `GET /memory/{id}/history` | | `MemoryEvent[]`, oldest first |

**The four levels.** A `400` with a reason is returned for anything outside this table.

| scope | holds | kinds | required | who writes it |
|---|---|---|---|---|
| `global` | facts and preferences about the user, shared by every thread | `memory`, `note` | | the user; leads |
| `family` | craft lessons for one role, in every thread (the role's estate) | `lesson` | `role` | agents of that role (`bequeath`); the user |
| `thread` | project knowledge for one thread; a `lesson` here is for one role in this thread | `memory`, `note`, `lesson` | `thread_id`; `role` for a lesson | the user; the thread's lead; any agent for its own role's lessons (`bequeath`) |
| `mission` | working knowledge of one mission's crew | `memory`, `note` | `mission_id` (`thread_id` is filled in from the mission) | any agent on the mission; the thread's lead; the user |

* `role` must be `lead` or a role id from `Settings.roles`, and only a lesson carries one: a `role` on a `memory` or `note`
  is a `400`. Changing a lesson into another kind drops its role.
* A lesson is created only by the user (this API) or by an agent's bequest, never by an agent's `memory_save`.
* **Track record.** Agents that inherit a lesson keep, revise or drop it when they leave their own legacy. `stats` counts
  those verdicts (one per agent per lesson), and a lesson dropped more often than kept is retired
  (`retired_reason: "dropped by successors"`). `GET /memory/{id}/history` lists every verdict and edit.
* **The estate is capped.** Each bucket (`family` + role; `thread` + thread + role; `mission` + mission) holds at most
  `limits.estate_size` active items as far as agents' bequests are concerned: an agent adding to a full bucket retires its
  lowest-ranked item that is neither `locked` nor `pinned` (`retired_reason: "displaced by a newer lesson"`, history op
  `displaced`). Ranking is `kept - dropped` descending, then the latest generation to have judged it, then `updated_at`.
  Items the user creates or restores are not subject to the cap and displace nothing, so a bucket can exceed it.
* **User edits** made here write a history row: `edited` (with `note: "changed: <fields>"`, and `before` when the content
  changed), `retired` or `restored`. Restoring does not reset `stats`. A `PATCH` that changes nothing writes nothing.
* **Locked** items can still be edited and deleted by the user; agents cannot change them.
* Agents are only ever shown `active` items.

### 1.5 Apps (proxied to Stoa)

| Method & path | Returns |
|---|---|
| `GET /apps` | `{available: bool, base_url: "http://localhost:7800", apps: App[]}` — `available:false` when Stoa is down |
| `GET /apps/{name}` | `App` |
| `POST /apps/{name}/start` `…/stop` `…/restart` | `App` |
| `POST /apps/{name}/rollback` `{release?}` | `App` (defaults to the previous release) |
| `DELETE /apps/{name}` | `{ok:true}` |
| `GET /apps/{name}/logs?tail=200` | `{text}` |

`App` is defined in §3.

### 1.6 Settings & system

| Method & path | Body | Returns |
|---|---|---|
| `GET /settings` | | `Settings` |
| `PATCH /settings` | partial `Settings` (only `profile`, `defaults`, `limits` are writable) | `Settings` |
| `PUT /settings/api-key` | `{key}` | `Settings` |
| `DELETE /settings/api-key` | | `Settings` |
| `PUT /settings/auth-token` | `{token}` | `Settings` (saves an OAuth bearer token; used when no API key is saved) |
| `DELETE /settings/auth-token` | | `Settings` |
| `POST /settings/credentials/recheck` | | `Settings` (call after signing in outside Wardroom with `ant auth login`; wakes agents that stopped for lack of credentials) |
| `GET /health` | | `{ok:true, version, uptime_s}` |

```jsonc
// Settings
{ "llm": { "mode": "live",                    // live | mock (mock = scripted offline provider for testing)
           // the credential in use (named api_key for history). Resolution order: saved API key, saved OAuth
           // token, then the environment (env vars, then the `ant auth login` OAuth profile, which self-renews).
           "api_key": { "present": true, "source": "profile",    // file | token | env | profile | federation | none | mock
                        "kind": "oauth",                         // api_key | oauth | none
                        "detail": "human-readable description of the credential in use, or how to sign in" },
           "stored": { "api_key": false, "auth_token": false } },   // which secrets are saved in Wardroom itself
  "models": [ { "id": "claude-opus-5-5", "label": "Claude Opus 5.5", "input_per_mtok": 4.0, "output_per_mtok": 20.0 } ],
  "efforts": ["low","medium","high","xhigh","max"],
  "roles":   [ { "id": "researcher", "label": "Researcher", "description": "…" } ],
  "profile":  { "verbosity": "normal", "tone": "", "instructions": "" },      // global defaults for how agents talk to the user
  "defaults": { "lead_model": "claude-opus-5-5", "lead_effort": "medium",
                "crew_model": "claude-opus-5-5", "crew_effort": "high",
                "role_models": { "researcher": "claude-opus-5-5" } },         // per-role overrides, may be {}
  "limits":   { "max_concurrent_agents": 12, "max_agents_per_mission": 24, "max_concurrent_missions": 4,
                "max_review_rounds": 3,
                "mission_budget_usd": 20.0, "daily_budget_usd": 100.0,        // spending ceilings at list prices; 0 = none
                "question_reminder_minutes": 0,                               // remind the user once of an unanswered question; 0 = never
                "lifespan_tokens": 120000,     // 0..2000000; prompt size at which an agent is asked to hand over; 0 = never of old age
                "estate_size": 12,             // 3..40; active lessons per bucket of the estate, and shown to a newborn per bucket
                "legacy_reflection": 1 },      // 0 | 1; 1 = an agent whose work has settled is asked once what to pass on
  "sandbox":  { "available": true, "runtime": "runsc", "image": "wardroom-sandbox:latest", "detail": "…" },
  "stoa":     { "available": true, "base_url": "http://localhost:7800" },
  "version": "0.1.0" }
```

Numeric limits outside their range are clamped to it, not refused (`estate_size: 99` is stored as `40`).

### 1.7 Lineage

Agents of one role form a family across all threads. A newborn's parent is the most recent agent of its role that left a
bequest (same thread preferred); it is shown the role's lessons in its first message, and when its work has settled it is
asked once for its own (the `bequeath` tool). An agent past `limits.lifespan_tokens` that still has work ahead (a lead, the
director of a running mission, a specialist whose task is running or in review) becomes an **elder** and hands its seat
to an **heir** with a testament; `POST /agents/{id}/retire` asks for the same at once. See ARCHITECTURE §4.

| Method & path | Returns |
|---|---|
| `GET /lineage` | `{families: Family[]}` — one entry per role across all threads: `lead` first, then the roles in `Settings.roles` order (always present, zeros when the role has no agents yet), then any other role that has agents |
| `GET /lineage/{role}?thread_id=` | `FamilyDetail` — never a `404` for an unknown role (empty lists); `404` if `thread_id` names no thread |
| `GET /agents/{id}/lineage` | `AgentLineage` |
| `POST /agents/{id}/retire` | `{ok:true}` (§1.3) |

```jsonc
// Family
{ "role": "engineer", "label": "Engineer",
  "agents": 14,                // every agent of the role, retired ones included
  "living": 12,                // those whose status is not "retired"
  "generations": 4,            // the highest generation reached; 0 when there are no agents
  "lessons": { "family": 9, "thread": 5 },   // ACTIVE lessons for the role: everywhere, and thread-scoped ones in all threads
  "last_born_at": "…" }        // created_at of the newest agent, or null

// FamilyDetail
{ "role": "engineer", "label": "Engineer",
  "agents": [                  // the 400 most recently created agents of the role in ALL threads, oldest first.
                               // `thread_id` in the query does not narrow this list; filter on thread_id client-side
    { "id": "ag_…", "name": "Engineer 4 II", "thread_id": "th_…", "thread_title": "string",
      "parent_id": "ag_… or null",   // may not be in this list (older than the 400, or its thread was deleted)
      "heir_id": null, "generation": 3,
      "status": "idle", "created_at": "…", "retired_at": null, "turns": 7, "cost_usd": 0.42,
      "has_testament": false,        // true when it retired and left a testament (false for a forced hand-over)
      "bequest": { "added": 1, "kept": 2, "revised": 0, "dropped": 1 } } ],   // what its bequests recorded, in total
  "lessons": [ /* Memory[], status active AND retired: the role's family-scope lessons, plus the role's thread-scope
                  lessons of `thread_id` when it is given. Pinned first, then recently updated, within each group */ ] }

// AgentLineage
{ "agent": { /* Agent */ },
  "ancestors": [ /* Agent[], nearest first: parent, grandparent, …; stops where a parent no longer exists (max 50) */ ],
  "descendants": [ /* Agent[]: its direct children only, oldest first (its heir, if any, is one of them) */ ],
  "estate": [ /* Memory[]: the items it was shown at birth, in the order shown, as they are now (a retired one has
                 status "retired"); items deleted since are left out; empty until its first turn has started */ ],
  "bequest": [ /* every history row it authored, oldest first: MemoryEvent plus "memory_id" and "title" (the item's
                  current title). Includes items it saved with memory_save, not only bequests */ ],
  "testament": null }          // the handover note it left when it retired, or null
```

---

## 2. Core live stream (`GET /api/events`, Server-Sent Events)

Query: `thread_id` (optional — omit for every thread), `after` (optional last seen event id).
Each SSE message has `event: <type>` and `data: <json envelope>`:

```jsonc
{ "id": 1042,            // monotonically increasing; null for ephemeral events
  "ts": "…", "thread_id": "th_… or null", "agent_id": "ag_… or null",
  "type": "agent.updated", "data": { } }
```

Persisted events carry an SSE `id:` so `EventSource` resumes with `Last-Event-ID` (the server replays what was missed).
Ephemeral events (`*.delta`, `sandbox.output`) have no id and are never replayed. A comment line `: ping` is sent every 15 s.

| type | data | notes |
|---|---|---|
| `thread.created` / `thread.updated` | `{thread: Thread}` | |
| `thread.deleted` | `{thread_id}` | |
| `message.created` | `{message: Message}` | |
| `message.updated` | `{message: Message}` | a question was answered or reminded; replace the message by id |
| `agent.created` / `agent.updated` | `{agent: Agent}` | status, activity, usage changes |
| `agent.turn_started` | `{agent_id, turn}` | clear that agent's live buffer |
| `agent.delta` | `{agent_id, turn, index, kind: "text"\|"thinking"\|"tool_input", name?: "tool name", text}` | **ephemeral**; append `text` to the live block `index` of that agent |
| `agent.step` | `{agent_id, item: TranscriptItem}` | a transcript entry was committed; replaces the live buffer for assistant items |
| `agent.turn_finished` | `{agent_id, turn, stop: "end_turn"\|"interrupted"\|"error"\|"refusal"}` | |
| `mission.created` / `mission.updated` | `{mission: Mission}` | |
| `task.created` / `task.updated` | `{task: Task}` | |
| `task.deleted` | `{task_id}` | |
| `bus.message` | `{message: BusMessage}` | |
| `sandbox.updated` | `{sandbox: Sandbox}` | |
| `sandbox.output` | `{sandbox_id, exec_id, agent_id, command?: "…" (first chunk only), text, done?: true, exit_code?: 0}` | **ephemeral**; live command output |
| `memory.changed` | `{op: "created"\|"updated"\|"deleted", memory?: Memory, id}` | `updated` also covers a change of `stats` or `status` (kept, dropped, retired, displaced, restored). The envelope's `thread_id` is null for global and family items, so every stream receives those |
| `lineage.changed` | `{role, thread_id}` | an agent of that role left a bequest, or a seat changed hands; refetch `/lineage` and the family. A succession also sends `agent.created` (the heir), `agent.updated` (the retired agent), `thread.updated`, and `mission.updated` / `task.updated` / `schedule.changed` for what was re-pointed, plus a `message.created` notice |
| `schedule.changed` | `{thread_id}` | refetch schedules |
| `app.changed` | `{name}` | refetch apps |
| `settings.changed` | `{}` | refetch settings |

---

## 3. Stoa API (`http://localhost:7800`)

Stoa routes by `Host` header:

* `localhost`, `127.0.0.1`, `stoa.localhost` → the admin API under `/api/*` and a read-only HTML index at `/`.
* `<app>.localhost` → that app (static files, or reverse proxy to its container; HTTP and WebSocket).
* `p-<id>.localhost` → a *preview*: reverse proxy to a port inside a running agent sandbox.

Every `/api/*` call except `GET /api/health` requires `Authorization: Bearer <token>`; the token is the contents of
`$STOA_HOME/token` (default `~/.local/share/stoa/token`), shared with wardroom-core.

```jsonc
// App
{ "name": "trip-planner",          // DNS label: ^[a-z][a-z0-9-]{1,38}[a-z0-9]$
  "kind": "service",               // static | service
  "url": "http://trip-planner.localhost:7800/",
  "status": "running",             // running | starting | stopped | crashed | failed
  "status_detail": "",
  "release": 3, "releases": [ { "n": 3, "created_at": "…", "note": "" }, { "n": 2, "created_at": "…", "note": "" } ],
  "manifest": { "kind": "service", "start": "node server.js", "install": "npm ci", "port": 3000,
                "env": { "NODE_ENV": "production" }, "spa": false, "description": "", "thread_id": "th_…" },
  "created_at": "…", "updated_at": "…" }
```

| Method & path | Body | Returns |
|---|---|---|
| `GET /api/health` | | `{ok:true, docker: bool, runtime: "runsc"\|"runc"\|null}` |
| `GET /api/apps` | | `App[]` |
| `GET /api/apps/{name}` | | `App` |
| `PUT /api/apps/{name}/releases` | body = gzip tarball of the app directory; header `X-Stoa-Manifest: <base64url(JSON manifest)>` | `App` — creates the app if needed, makes this the live release, (re)starts it |
| `POST /api/apps/{name}/start` `…/stop` `…/restart` | | `App` |
| `POST /api/apps/{name}/rollback` | `{release?}` | `App` |
| `DELETE /api/apps/{name}` | | `{ok:true}` (removes container, releases, data volume) |
| `GET /api/apps/{name}/logs?tail=200` | | `{text}` |
| `POST /api/previews` | `{container: "docker container name", port: 3000, label?: "…"}` | `{id, url}` |
| `DELETE /api/previews/{id}` | | `{ok:true}` |

Manifest fields: `kind` (required); for `service`: `start` (required shell command), `install` (optional shell command run
before start on each boot), `port` (required, the port the app listens on inside the container; also exported as `$PORT`),
`env` (optional); for `static`: `spa` (optional — serve `index.html` for unknown paths); `description`, `thread_id` optional.
