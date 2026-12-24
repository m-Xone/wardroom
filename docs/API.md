# Wardroom service contracts

Two services, two contracts. `wardroom-core` (port **7700**) is the control plane and serves the web app.
`stoa` (port **7800**) hosts web apps built by agents. The browser only ever talks to core; core talks to Stoa.

All bodies are JSON (UTF-8). Timestamps are ISO-8601 UTC strings (`2026-11-15T19:04:11.123Z`).
IDs are opaque strings with a type prefix (`th_`, `ag_`, `mi_`, `tk_`, `msg_`, `bm_`, `sb_`, `me_`, `sc_`).
Errors: non-2xx with `{"error": "human readable message"}`.

---

## 1. Core REST API (`http://localhost:7700/api`)

Every request except `GET /health` and `POST /login` needs `Authorization: Bearer <token>`, the token being the content
of `<home>/secrets/api_token`; without it the answer is `401`. `POST /login-code` returns `{code}`, good once and for two
minutes; `POST /login` `{code}` returns `{token, ticket}`. `?ticket=` stands in for the header on `GET /events` and
`GET /threads/{id}/files/raw` only.

On a shared install ([SHARED.md](SHARED.md)) none of that applies: `/login` and `/login-code` answer `404`, and the session cookie from
signing in is what counts. The `Host` has to be the public address, and anything but a `GET` has to carry its `Origin`; otherwise the
answer is `403`. A `GET` keeps a session going only with `X-Wardroom-Active: 1`, which the web app sends while somebody is using it.
Beside the API there are `GET /auth/sign-in?to=<path>`, `GET /auth/callback`, `POST /auth/sign-out` (returns `{location}`, where to go
next) and `GET /auth/signed-out`.

`503` means that the key service cannot be reached, on an install that encrypts: nothing is lost, and the same request works later. `500` with
"cannot be read" means that a stored value was damaged or changed. In `GET /threads` such a thread has `"unreadable": true` and no more than its ids and
times.

Lists hold the caller's own records. A record of somebody else's is answered with `404`, exactly like one that does not
exist. `403` means that only an administrator may do this: everything under `/apps`, the credentials and the endpoint under
`/settings`, the parts of `PATCH /settings` that everyone shares, and `POST /login-code`. An install without sign-in has a single user, who is an administrator.

### 1.1 Objects

```jsonc
// Thread
{ "id": "th_…", "title": "string", "created_at": "…", "updated_at": "…", "archived": false,
  "lead_agent_id": "ag_…",
  "settings": { "model": "claude-opus-5-5", "effort": "medium",       // effort: low|medium|high|xhigh|max
                "verbosity": "normal",                               // terse|normal|detailed
                "tone": "", "instructions": "",                      // free text, may be empty
                "egress_allow": ["api.example.com"] },               // optional: extra hosts this thread's sandboxes may
                                                                     //   reach (§1.7); absent or [] = none
  "state": "idle",            // idle | working (any agent running/queued) | waiting (open mission, nobody running)
  "unread": 0,                // the lead's messages since the caller last had it open: each person's own, in events too
  "open_missions": 0, "active_agents": 0,
  "open_questions": 0,        // questions from the lead (ask_user) that the user has not answered
  "last_message": { "role": "agent", "preview": "first 160 chars", "created_at": "…" } }   // or null

// Message (the human-visible conversation of a thread)
{ "id": "msg_…", "thread_id": "th_…", "seq": 12, "role": "user",     // user | agent | notice
  "agent_id": null, "content": "markdown", "created_at": "…",
  "meta": {} }   // a question from the lead (role "agent"): {"kind":"question","status":"open"|"answered",
                 //   "options":[{"label","description"}] (may be empty), "mission_ids":["mi_…"],
                 //   "answer":{"text","via":"option"|"other"|"message","option":"<label>"|null}, "answered_at", "reminded_at"};
                 // the user message that answers one: {"kind":"answer","question_id":"msg_…"}
                 // notice examples: {"kind":"mission_started","mission_id":"mi_…"} (plus "mode":"solo" for a solo order),
                 //                  {"kind":"mission_finished","mission_id":"mi_…","status":"done"},
                 //                  {"kind":"settings_changed","changes":{"model":"…"}}, {"kind":"error","detail":"…"},
                 //                  {"kind":"succession","from_agent_id":"ag_…","to_agent_id":"ag_…"}   ("Lead handed over to Lead II")

// Agent (every agent is a permanent session; wakeable until it retires)
{ "id": "ag_…", "thread_id": "th_…", "mission_id": null, "task_id": null,
  "role": "lead",             // lead | director | researcher | analyst | architect | engineer | designer | writer | tester
                              //      | reviewer | challenger | fact_checker | inspector, and on older agents planner | creator
                              //      (open set — render unknown roles generically; `Settings.roles` describes each)
  "name": "Researcher 2",     // an heir takes its predecessor's name plus a roman numeral: "Lead II", "Engineer 4 III"
  "model": "claude-opus-5-5", "effort": "high",
  "status": "idle",           // idle | queued | running | waiting | error | retired
                              // retired = it handed its seat to `heir_id`; final, never woken again, transcript still readable
  "activity": "short phrase describing what it is doing right now, or ''",
  "pending_inbox": 0, "turns": 3, "created_at": "…", "last_active_at": "…",
  "usage": { "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0 },
  "error": null,
  // lineage (§1.8)
  "parent_id": null,          // the agent of the same role it descends from; may name an agent that no longer exists
                              // (its thread was deleted), so look it up defensively
  "generation": 1,            // parent's generation + 1; 1 with no parent
  "heir_id": null,            // set when retired: the agent that took the seat over (always in the same thread)
  "retired_at": null,
  "elder": false,             // true while it has been asked to hand its seat over and has not yet done so
  "age": { "tokens": 41200,   // prompt size of its latest model request (uncached input + cache read + cache write)
           "lifespan": 0,     // the `lifespan_tokens` limit; 0 (the default) when size alone is no reason to hand over
           "pct": 0.0 },      // 100 * tokens / lifespan, one decimal, NOT capped at 100; 0.0 when lifespan is 0
  "session": { "tokens": 41200,         // as in `age`; right after a summary, an estimate until its next model request
               "compact_at": 900000,    // the size at which the earlier part is summarised, for the model it runs on
               "compactions": 0,        // how often that has happened
               "handover_after": 3 } }  // the `compactions_before_handover` limit; 0 = never

// Mission (a work order picked up from the work queue; run by a director agent, or by one specialist alone)
{ "id": "mi_…", "thread_id": "th_…", "title": "string", "brief": "markdown",
  "status": "queued",         // queued | running | done | failed | cancelled
  "mode": "crew",             // crew (a director plans and staffs it) | solo (one specialist does all of it; no director)
  "role": null,               // solo only: the role of the specialist ("engineer", …); null for a crew mission
  "director_agent_id": "ag_…",   // NULL for a solo mission, always, and for a crew mission that has not been dispatched yet
  "done_when": null,          // what done looks like, as the lead stated it when filing the order (markdown), or null
  "created_at": "…", "started_at": null, "finished_at": null,
  "report": null,             // markdown when finished. A crew mission's report ends with a section about its independent
                              // check: "## Independent check", "## Not independently accepted" or
                              // "## Independent check not carried out" (see `acceptance`). It stays null while a check is pending
  "acceptance": null,         // the independent check of a crew mission's report (ARCHITECTURE §3), or null when there is
                              // none: a solo mission, the `acceptance` limit off, or no report handed in yet.
                              // { "state": "pending",   // pending: an inspector is checking the report; the mission is still `running`
                              //                         // sent_back: the inspector did not accept it; the director is working on it (`running`)
                              //                         // accepted: an inspector accepted it; the mission is `done`
                              //                         // skipped: delivered WITHOUT being accepted: the limit of 2 checks was reached (or
                              //                         //   the check was switched off) after the last check had sent it back. Show this as a
                              //                         //   failed check, not as a check that was not needed; the report says so too
                              //                         // unavailable: the check could not be carried out (the inspector failed); delivered unchecked
                              //   "round": 1,           // how many checks have been started (1 or 2)
                              //   "findings": "markdown" }   // the latest inspector's findings, or null before the first verdict
                              // A check still pending when a mission is cancelled or fails is reported as null.
  "counts": { "tasks": 8, "done": 3, "running": 2, "failed": 0 },   // every task of the mission, reviews and checks included
  "spent_usd": 1.42, "budget_usd": 20.0,   // model usage of every agent on the mission, at list prices; budget 0 = none
  "hold": null }              // or { "reason": "budget" | "waiting" | "paused" | "error" | "stalled", "detail": "…", "since": "…" }
                              // while the mission is open but deliberately not being driven forward (ARCHITECTURE §3)

// Task (thread task queue; mission_id null + kind "todo" = the thread's own to-do list)
{ "id": "tk_…", "thread_id": "th_…", "mission_id": "mi_…", "key": "T3",
  "kind": "work",             // work | review | acceptance | todo (open set). review: key "<task>.r<attempt>.<role>", `review_of`
                              // names the task. acceptance: the independent check of a mission, key "accept.<n>", role
                              // "inspector", created by "system". A solo mission's one work task has the key "solo"
  "title": "string", "description": "markdown", "role": "researcher",
  "status": "blocked",        // blocked | ready | running | review | disputed | done | failed | cancelled
                              // disputed: the review rounds ran out with objections (or a workstream's report was not accepted);
                              // what depends on it waits until the director accepts, reopens, replaces or cancels it
                              // a work task that a reviewer rejected is `failed`, and its result ends with "## Rejected in review"
  "assignee_agent_id": null,  // one agent can be the assignee of several tasks over a mission: follow-up work goes to the
                              // agent that did the original, and a second review round to the reviewer who objected
  "assign_to": null,          // "ag_…" while the task is meant for an agent that already exists and has not been given to it
                              // yet: it stays `ready` and unassigned until that agent's current task is settled
  "depends_on": ["tk_…"], "review_of": null, "reviewers": ["reviewer"],
  "attempt": 1, "result": null, "created_by": "ag_… or 'user' or 'system'", "created_at": "…", "updated_at": "…" }

// BusMessage (agent-to-agent traffic inside a thread)
{ "id": "bm_…", "thread_id": "th_…", "mission_id": "mi_…", "from_agent_id": "ag_…", "from_name": "Researcher 2",
  "to": "all",                // all | lead | director | role:<role> | ag_…  (in a solo mission a message an agent addresses
                              // to `director` is delivered to the lead and recorded as `lead`)
  "to_name": "everyone", "body": "markdown", "created_at": "…",
                              // (from_agent_id is null, with from_name "You", for a message the user sent an agent)
  "reply_to": "bm_…" }        // the message this one answers, or null. Worked out when the message is written, by one
                              // rule (§1.9), never by a model. For a reply the user sent from the feed it is the id of
                              // the feed post they answered, which need not be a bus message

// Sandbox
{ "id": "sb_…", "thread_id": "th_…", "name": "main",
  "image": "wardroom-sandbox:latest",   // "" in the process tier, which has no image
  "runtime": "runsc",         // the container runtime (runsc, runc, crun, kata-fc, …), or "bwrap" in the process tier
  "mode": "gvisor",           // the isolation tier it was created in: gvisor | container | process | basic (ARCHITECTURE §7.1)
  "network": "egress",        // egress | none: what was asked for
  "egress": "proxy",          // how it is actually wired: direct (firewalled bridge, public internet) |
                              //   proxy (only the allowlist proxy is reachable) | none (no network)
  "status": "running",        // creating | running | stopped | destroyed | error
  "read_only": false,         // true: the thread workspace is mounted read-only in it and it writes to /scratch only. The
                              // sandboxes named "review-…", one for each reviewer and each run of checks, always are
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
{ "seq": 41, "role": "assistant",   // user | assistant | system | compaction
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
                                     // legacy (asked what to pass on), succession (asked to hand over), inheritance (what an heir is handed),
                                     // task_assignment (a first task, or a further one for an agent that carries on),
                                     // review_request (a reviewer is shown the revision of work it objected to),
                                     // acceptance_feedback (a director's report was sent back by the inspector, with the findings)
    { "type": "system", "text": "operator instruction injected mid-conversation" },
    { "type": "compaction", "text": "Earlier work was summarised …",       // the item's role is then `compaction` too
      "summary": "the summary that takes the place of what is above, or ''" } ] }
```

### 1.2 Threads & conversation (Interface 1)

| Method & path | Body | Returns |
|---|---|---|
| `GET /threads?archived=0` | | `Thread[]`, most recently updated first |
| `POST /threads` | `{title?, message?}` | `Thread` (creates its lead agent; if `message` is given it is posted as the first user message) |
| `GET /threads/{id}` | | `Thread` |
| `PATCH /threads/{id}` | `{title?, archived?, settings?}` (settings is a partial merge; `settings.egress_allow: [host]` replaces the thread's extra sandbox hosts, validated as in §1.7) | `Thread` |
| `DELETE /threads/{id}` | | `{ok:true}` — irreversibly deletes the thread, its agents, sandboxes and workspace, and its thread- and mission-scope memory with their history. Family lessons and global memory stay (their `author` keeps its name) |
| `GET /threads/{id}/messages?after_seq=0&limit=500` | | `Message[]` ascending |
| `POST /threads/{id}/messages` | `{content, reply_to?}` | `Message` (also enqueues it for the lead agent). `reply_to` is the id of the feed post being answered (§1.9): it changes where the feed files the message and nothing else; `400` if it is not a post of this thread |
| `POST /messages/{id}/answer` | `{option: "<label>"}` or `{text}` | `{question: Message, message: Message}` — answers an open question: closes it, posts the answer as a user message and wakes the lead with it. A message typed with `POST /threads/{id}/messages` also closes the thread's open questions |
| `POST /threads/{id}/read` | | `{ok:true}` — zeroes the caller's own `unread`, and sends their other pages `thread.read` |
| `POST /threads/{id}/interrupt` | | `{ok:true}` — asks every running agent in the thread to stop at the next step |
| `GET /threads/{id}/todos` | | `Task[]` with `kind:"todo"` |
| `POST /threads/{id}/todos` | `{title, description?}` | `Task` |
| `PATCH /tasks/{id}` | `{title?, description?, status?}` | `Task` |
| `DELETE /tasks/{id}` | | `{ok:true}` (todos only) |
| `GET /threads/{id}/schedules` | | `Schedule[]` |
| `DELETE /schedules/{id}` | | `{ok:true}` |
| `GET /threads/{id}/decisions` | | `Decision[]`, the latest first: `{id, kind: decision \| interface \| constraint, title, content, status: active \| superseded \| withdrawn, mission_id, author, supersedes, superseded_by, created_at}` |
| `PATCH /decisions/{id}` | `{in_force}` | `Decision`. `false` withdraws it: agents are not shown it any more, and those of the thread are told. `true` puts back what was withdrawn or superseded; 409 if another with the same title is in force |

### 1.3 Activity (Interface 2)

| Method & path | Returns |
|---|---|
| `GET /threads/{id}/activity` | `{thread: Thread, agents: Agent[], missions: Mission[], tasks: Task[], bus: BusMessage[] (latest 300, ascending), sandboxes: Sandbox[], usage: Usage}` |
| `GET /activity` | `{agents: Agent[] (status running/queued/waiting, all threads), missions: Mission[] (queued/running), threads: {id,title}[], usage_today: Usage, queue_depth: int}` |
| `GET /threads/{id}/usage/requests?limit=500` | every model request for the thread, oldest first: `[{id, ts, agent_id, agent, role, model, input_tokens (uncached), cache_write_tokens, cache_read_tokens, prompt_tokens (the three summed), cached_pct, output_tokens, cost_usd}]`; on a shared install also `paid_by`: the name of the person whose own API key paid, or null for the organization's credential |
| `GET /agents?living=1&limit=500` | `[{id, name, role, status, generation, thread_id, thread_title, mission_id}]` — agents of every thread that is not archived, most recently active first, in brief (what a "jump to an agent" list needs; `GET /agents/{id}` has the whole `Agent`). `living=0` includes retired agents; `limit` is 1..2000 |
| `GET /agents/{id}` | `Agent` |
| `GET /agents/{id}/transcript?after_seq=0&limit=200` | `{items: TranscriptItem[], last_seq: int}` ascending; use `before_seq` instead of `after_seq` to page backwards (returns the `limit` items below it) |
| `POST /agents/{id}/message` `{content, reply_to?}` | `{ok:true}` — puts a message from the user straight into that agent's work queue. A message to a retired agent goes to whoever holds its seat now. To a lead it is an ordinary thread message; to anyone else it is also recorded on the bus with the user as sender. `reply_to` as for `POST /threads/{id}/messages` |
| `POST /agents/{id}/interrupt` | `{ok:true}` |
| `POST /agents/{id}/retire` | `{ok:true}` — asks the agent to hand its seat to a successor now, whatever its age (§1.8). `409` if it has already retired or has no open work to hand over; asking twice is harmless |
| `GET /agents/{id}/lineage` | the agent's place in its family (§1.8) |
| `GET /agents/{id}/traffic?limit=200&before=<ts>` | `{items: TrafficItem[], has_more: bool}`, newest first: what reached this agent's work queue and what it sent (below). `limit` is 1..500; `before` (an ISO timestamp, normally the `ts` of the last item received) pages backwards; a malformed one is a `400` |
| `PATCH /agents/{id}` `{model?, effort?}` | `Agent` — changes what one agent runs on, from its next model call. `model` is a catalogue id or alias and `effort` one of `Settings.efforts` (else `400`; so is a body with neither). For a thread's lead this is the thread's settings change (same notice, same `thread.settings`); any other agent is told in an operator note at its next turn. `409` for a retired agent |
| `GET /activity/turns` | `{turns: [{agent_id, thread_id, turn, started_at}]}` — one entry per agent whose status is `running`: when the turn it is in began. Live updates come from `agent.turn_started`, whose envelope `ts` is the same moment |
| `GET /attention` | `{items: AttentionItem[], count: int, threads: {thread_id: int}}` — where the user is needed, across every thread that is not archived (below). Nothing is stored: it is worked out on request, and an item leaves the list by itself when it no longer applies. `threads` counts the items of each thread. No event of its own: a reader refetches when `thread.updated`, `mission.updated`, `agent.updated`, `message.updated` or `egress.event` arrives |
| `POST /missions/{id}/cancel` | `Mission` |
| `POST /missions/{id}/budget` `{budget_usd}` or `{add_usd}` | `Mission` — sets the spending budget (0 = none), or raises it by `add_usd` above the larger of the budget and what is spent; a mission paused at its budget resumes once the budget exceeds what it has spent |
| `GET /missions/{id}` | `Mission` |
| `GET /missions/{id}/timeline` | `{mission_id, start, end (null while open), lanes: [{agent_id, name, role, status, task, tasks: [{id, key, title}], spans: [{start, end (null = in progress), kind: "model"\|"tool", label}]}]}` — when each crew agent was waiting on the model or running tools, rebuilt from transcript timestamps. `task` is the title of the task the agent holds now (or held last); `tasks` lists every task it is the assignee of, oldest first, since an agent can carry on with follow-up work. A solo mission has one lane and no director |
| `GET /threads/{id}/files?path=` | `{path, entries: [{name, path, type:"file"|"dir", size, modified_at}]}` (the thread workspace) |
| `GET /threads/{id}/files/content?path=` | `{path, size, truncated: bool, binary: bool, text: "…"}` (max 400 KB of text) |
| `GET /threads/{id}/files/raw?path=` | the raw file bytes (download / images) |
| `POST /sandboxes/{id}/stop`, `POST /sandboxes/{id}/destroy` | `Sandbox` |

`Usage` = `{input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, requests}`.

```jsonc
// TrafficItem (GET /agents/{id}/traffic): one message into or out of an agent
{ "id": "q412",                 // unique within the list: "q<n>" for a work-queue item, else the bus or thread message id
  "ts": "…",                    // when it was queued or sent
  "direction": "in",            // in = an item of the agent's work queue; out = something it sent
  "via": "queue",               // queue (in) | bus (out, to other agents) | thread (out, a lead's message to the user)
  "kind": "task_assignment",    // in: the queue item's kind (user_message, message, task_assignment, review_feedback, task_update,
                                //     mission_kickoff, mission_report, mission_hold, nudge, notice, wakeup, legacy, succession,
                                //     inheritance, … an open set); bus: "message"; thread: "reply" | "question"
  "peer": { "agent_id": "ag_…", // the other party. agent_id is set when it is an agent of the thread: a queue item keeps
            "name": "Director", //   its sender's name, which is matched to an agent only when exactly one bears it
            "kind": "agent" },  // agent | user (name "You") | group (a broadcast: "everyone", "all Engineers") | system
  "body": "markdown",           // at most 4000 characters
  "truncated": false,           // true when the body was longer
  "delivered_at": null }        // in: when the agent read it; null while it waits in the queue. Always null for out
```

A page never ends inside a millisecond: items sharing the `ts` of a page's last item all come with it, so a page can
hold a few more than `limit`.

```jsonc
// AttentionItem (GET /attention): one thing that waits on the user, or that they should know about
{ "id": "question:msg_…",       // unique within the list: "<kind>:<what it is about>"
  "kind": "question",           // question | budget | stalled | error | unchecked | agent_error | blocked | own_key | daily_limit | daily_soon | practice | leaving | hold_released | watch | watch_budget
  "thread_id": "th_…", "thread_title": "string",   // null for own_key, daily_limit, daily_soon, practice, leaving and hold_released, and for a refusal the proxy could not place
  "mission_id": null, "agent_id": null,            // set when the item is about one
  "title": "string",            // the mission's title, the agent's name, the refused host, or a fixed phrase
  "detail": "at most 200 characters: the question, the hold's detail, the agent's error, the refusal's reason",
  "since": "…" }                // when it began, or null
```

| `kind` | listed while | extra fields |
|---|---|---|
| `question` | a question from the lead (`ask_user`) has no answer | `message_id` |
| `budget`, `stalled`, `error` | an open mission is on hold for that reason (`Mission.hold.reason`). `waiting` and `paused` holds are not listed: the first is the mission working as intended, the second the user's own doing | |
| `unchecked` | a crew mission is `done` with `acceptance.state` `skipped` or `unavailable` (its report was delivered without passing the independent check) and the user has not opened the thread since it finished: it has messages they have not read, and the newest one they have read is older than the mission's end | `state` |
| `agent_error` | a lead, or an agent of an open mission, has status `error`. Not listed when its mission is already listed as `error` | |
| `blocked` | in the last 24 hours a sandbox was refused a site for a reason a change of policy would fix (`host not on the allowlist`, `port not allowed`, `ip address not listed`), and the site is still not allowed | `host`, `port`, `count` |
| `own_key` | on a shared install, your agents wait because of the credential they are to use (`Settings.own_key.problem`). Only its owner is told; `detail` says what to do | `problem` |
| `daily_limit` | your spending today has reached `limits.daily_budget_usd`, or `limits.daily_budget_per_user_usd` if that is lower | `spent_usd`, `cap_usd` |
| `watch` | the security watch paused an agent or found something that a person should judge (§1.12). Also in archived threads. Administrators get one without content for paused agents in threads that are not theirs | `finding_id`, `held` |
| `daily_soon` | your spending today has reached 80% of that limit while agents are at work | `spent_usd`, `cap_usd` |
| `practice` | administrators only: the last practice with the recovery kit is more than a year old | |
| `leaving` | administrators only: private data of people who left is destroyed within a week. One item for all of them, and one more if the service was away or a backup was put back in the last week, so that some may have been enabled again or held without it being known here | |
| `hold_released` | administrators only: another administrator released a hold in the last week, and there is no new one | |

### 1.4 Memory & notes

| Method & path | Body | Returns |
|---|---|---|
| `GET /memory?kind=&scope=&thread_id=&role=&mission_id=&status=&q=` | all filters optional; `status` is `active` (the default), `retired` or `all` (anything else is a `400`); `q` is a case-insensitive substring over title/content/tags | `Memory[]`, pinned first, then recently updated (at most 500) |
| `POST /memory` | `{kind, scope, title, content?, thread_id?, mission_id?, role?, tags?, pinned?, locked?, source_ref?}` | `Memory` (`source:"user"`, `author:null`, `status:"active"`) |
| `PATCH /memory/{id}` | any of `{title, content, tags, pinned, locked, kind, scope, thread_id, mission_id, role, status, source_ref}` | `Memory`. `status:"active"` restores a retired item, `status:"retired"` retires one. A field left out or sent as `null` is unchanged; send `""` to clear `source_ref` |
| `DELETE /memory/{id}` | | `{ok:true}` (its history goes with it) |
| `GET /memory/{id}/history` | | `MemoryEvent[]`, oldest first |
| `GET /memory/outline?status=` | `status` is `active` (the default) or `retired` (anything else is a `400`) | `MemoryOutline`: how many items live at each level, counted in the database (the list above stops at 500) |

```jsonc
// MemoryOutline: every item with the asked status is counted in exactly one of the four levels, so they add up to `total`
{ "status": "active", "total": 31,
  "active": 31, "retired": 4,          // how many items there are of each status, whatever was asked for
  "about_you": 3,                      // scope global, kind memory
  "notes": 1,                          // scope global, kind note
  "families": { "count": 14,           // scope family
                "roles": [ { "role": "engineer", "label": "Engineer", "count": 5 } ] },   // lead first, then Settings.roles order, then others
  "threads":  { "count": 13,           // scope thread and scope mission together
                "threads": [ { "thread_id": "th_…", "title": "string",    // most recently updated thread first
                               "archived": false,
                               "count": 13,   // everything that belongs to the thread
                               "own": 9,      // its thread-scope items
                               "missions": [ { "mission_id": "mi_…", "title": "string", "status": "done", "count": 4 } ] } ] } }   // oldest mission first
```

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

### 1.5 Hosted apps

An app's `id` is its name on an install without sign-in. On a shared one it is `app-` and ten characters, which is also its
address; the name is then only its namespace's, and two of them can use the same.

| Method & path | Who | Returns |
|---|---|---|
| `GET /apps` | anyone signed in | `{available, reason, services, base_url, apps: App[], open_to_you: [...]}`. `available: false` when nothing can be hosted; `reason` says why on a shared install, and `services` why only static apps can run, or is `""` |
| `GET /apps/{id}` | members of its namespace | `App` |
| `POST /apps/{id}/start` `…/stop` `…/restart` | members | `App` |
| `POST /apps/{id}/rollback` `{release?}` | members | `App` (defaults to the previous release) |
| `GET /apps/{id}/logs?tail=200` | members | `{text}` |
| `PATCH /apps/{id}` `{everyone?, tell_visitor?}` | the owner of its thread, managers of its namespace | `App` |
| `POST /apps/{id}/people` `{who}` | the same | `App`. `who` is an email address, a name or a user id. `400` in the same words for whoever cannot be added. `409 {error, found: {id, name, email, email_verified}}` and nothing done if `who` is a name or an address that the provider has not confirmed: ask, and send `found.id` |
| `DELETE /apps/{id}/people/{user_id}` | the same | `App` |
| `DELETE /apps/{id}` | the same | `{ok:true}`. Closed at once; removed with its data as soon as Stoa answers |

`App` is what Stoa says (§3) and the `id`. On a shared install also:

```jsonc
{ "namespace_id": "ns_…", "by": { "id": "usr_…", "name": "Ann" }, "steward": true,        // whether you may share and delete it
  "access": { "everyone": false, "tell_visitor": false, "people": [ { "id": "usr_…", "name": "Bob", "email": "…", "email_verified": true } ] },
  "usage": { "memory_bytes": 0, "cpu_percent": 0.0, "disk_bytes": 0, "measured_at": "…" },             // null until it was looked at
  "limits": { "memory_mb": 512, "disk_mb": 2048, "idle_minutes": 240, "max_running": 40 } }
```

`manifest.env` is always empty there: values in it may be secrets. `open_to_you` has the apps of other namespaces that you can open:
`[{id, name, description, url, by, tells_you}]`. The rest of what sharing does needs an install with sign-in, and answers `400` without.

**The way into an app** on a shared install (`hosting.py`, `stoa/stoa/gate.py`):

| | |
|---|---|
| `GET /auth/app?app=&state=&to=` | Where Stoa sends a browser that has no visit. Leads to signing in if need be, then to `enter.<apps>` with a code, where Stoa's page posts it to `/.wardroom/enter` on the app's host. If the app is told who visits and this person has not been told that, a page that says so comes first, and `POST /auth/app` goes on. `404` in the same words for an app that does not exist and one that is not for this person |
| `POST /api/gate/redeem` `{app, code, state}` | Stoa only: `{visit, to}`, or `403`. A code works once, within 10 seconds, for this app and state |
| `POST /api/gate/check` `{app, visit}` | Stoa only, `visit` being the hash of what the browser has: `{ok, visitor?: {name, email, email_verified}}`. `visitor` is there if the app is to be told |

The two sign what they say with `$STOA_HOME/gate-key`, which is never sent: `X-Gate-Nonce`, `X-Gate-Time` (seconds since 1970, in questions) and `X-Gate-Sign`, an HMAC-SHA256
over the direction, the nonce, the time and the path (or the path and the status, in answers) and the body. A question is good for 30 seconds.

### 1.6 Settings & system

| Method & path | Body | Returns |
|---|---|---|
| `GET /settings` | | `Settings` |
| `PATCH /settings` | partial `Settings` (only `profile`, `defaults`, `limits`, `egress`, `endpoint` and, on a shared install, `own_key_required` are writable; `egress` as in §1.7, `endpoint` as below). `403` when someone who is not an administrator sends `egress`, `endpoint`, `own_key_required` or one of `shared_limits`; nothing is stored then | `Settings` |
| `PUT /settings/api-key` | `{key}` | `Settings` |
| `DELETE /settings/api-key` | | `Settings` |
| `PUT /settings/auth-token` | `{token}` | `Settings` (saves an OAuth bearer token; used when no API key is saved) |
| `DELETE /settings/auth-token` | | `Settings` |
| `PUT /settings/own-key` | `{key, destination}` | `Settings`. The caller's own API key, for agents in the threads they own; `404` on a local install, as the next two. If `own_key.sent_to` is not null, `destination` has to repeat `own_key.destination`, so that nobody enters a key without having been told where it goes: `400` if it does not, and for a sign-in token or anything else that is not an API key |
| `DELETE /settings/own-key` | | `Settings` |
| `POST /settings/own-key/again` | `{destination}` | `Settings`. Use the saved key again after it was refused or used up, or agree to where it would go now |
| `POST /settings/credentials/recheck` | | `Settings` (call after signing in outside Wardroom with `ant auth login`; wakes agents that stopped for lack of credentials) |
| `POST /settings/endpoint/reload` | | `Settings` (reads Claude Code's settings file again; see "Model endpoint and environment" below) |
| `GET /usage/fleet?days=30` | | administrators only: what everybody's agents used in the last `days` days, today included. `{days, from, to, total, before, by_day: [{day, …}], by_model: [{model, label, …}], people: [{id, name, email, …}], by_credential?: [{name, organization, …}], now: {running_agents, queued_agents, running_missions, queued_missions}}`, where `total`, `before` (as many days before) and each `…` are `{requests, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, prompt_tokens, cached_pct, cost_usd, uncached_cost_usd}`. `cached_pct` is null when nothing was read; `uncached_cost_usd` is the same tokens at full price. `by_credential`, on a shared install, is whose credential paid, by name; `organization` is true for the organization's |
| `GET /people` | | administrators only: everybody who has signed in, `[{id, name, email, email_verified, role, status, created_at, last_seen_at, running_agents, spent_today_usd, data_until, data_destroyed_at, hold}]`. `data_until`: when the private data of somebody who is disabled is destroyed, else null; it can move to a later time. `data_destroyed_at`: when that happened, else null. `hold`: a legal hold that keeps it, `{by: {id, name}, at, reason}`, else null; `by` and `reason` are null if they are not known any more or cannot be read |
| `PATCH /people/{id}` | `{status: "active" \| "disabled"}` | administrators only, and not for yourself: that person. Disabling ends their sessions and live pages, pauses their agents, and begins the 90 days after which their private data is destroyed (at least a day later, once the date was seen to be past). Enabling cancels that. If the data has been destroyed already, enabling lets go of the account: it stays `disabled`, is not listed any more, and the person gets a new one when they next sign in |
| `GET /people/record?limit=200&before=&about=` | | administrators only: what was done about people, newest first, `[{id, at, by, what, about, reason}]`. `by` and `about` are `{id, name, email}`; `by` is null for the service itself. `what` is `disabled`, `enabled`, `held`, `released`, `put off` (the service gave them another week), `destroyed`, or `let go of` (enabled after the data was destroyed). Rows are only ever added; no route changes one. `limit` is 1..1000; `before` is the `id` of the oldest entry so far, for those before it; `about` a user id |
| `PUT /people/{id}/hold` | `{reason}` (at most 500 characters are kept) | administrators only: that person. Their private data is not destroyed while there is a hold. `409` if there is one already, or if the data has been destroyed |
| `DELETE /people/{id}/hold` | | administrators only: that person. `data_until` is at least a week away then. `404` if there is no hold |
| `GET /access` | | supervised access to the caller's namespaces, newest first (`supervised.py`), and for administrators the emergency unlocks as well: `[{id, kind, for_admins, namespace_id, at, ends_at, ended_at, review_due, by, approved_by, emergency, reason, scope: {namespace, thread}, export, held, reviewed, opened: [{table, id, at, thread_id, title}], mail}]`. `kind` is `open` or `ended` for members, `emergency` or `reviewed` for administrators. `by` and `approved_by` are `{id, name}`: people see who read their work. `opened` is every record that was shown, with a title where the caller can see one. `mail` says, for each step (`open`, `ended`, `emergency`), `sent` or why the caller got no email. Nothing here opens anything: that is the unlock service's, under `/unlock/` (docs/SHARED.md) |
| `GET /health` | | `{ok:true, version, uptime_s, sign_in}`; `sign_in` is where to sign in, or null on a local install |

```jsonc
// Settings. `profile`, `defaults` and `limits` are the caller's own, apart from `shared_limits`; the rest is the install's.
// Without the administrator role, `endpoint`, `llm.stored` and `llm.api_key.detail` are left out.
{ "user": { "id": "local", "role": "admin" },  // who is asking: admin | member; with `name` and `email` where people sign in
  "sign_in": false,                            // true on a shared install
  "shared_limits": ["max_concurrent_agents", "max_concurrent_missions"],     // the limits that hold for everyone alike
  "llm": { "mode": "live",                    // live | mock (mock = scripted offline provider for testing)
           // the credential in use (named api_key for history). Resolution order: saved API key, saved OAuth
           // token, then the environment (env vars, then the `ant auth login` OAuth profile, which self-renews).
           "api_key": { "present": true, "source": "profile",    // file | token | env | profile | federation | none | mock
                        "kind": "oauth",                         // api_key | oauth | none
                        // a description of the credential in use, or how to sign in. When model calls do not go to
                        // Anthropic's own address it ends "This credential and every conversation are sent to <host>."
                        "detail": "human-readable" },
           "stored": { "api_key": false, "auth_token": false } },   // which secrets are saved in Wardroom itself
  // On a shared install only: the caller's own API key. The key itself is in no answer, event or message.
  "own_key": { "saved": true, "saved_at": "…", "required": false,       // required: the organization's credential is used for nobody
               "uses": "own",                  // own | organization | null (there is none that they may use)
               "problem": null, "detail": null,        // missing | refused | used_up | moved | unreadable, and what to do about it
               "sent_to": null,                // where a key goes if that is not Anthropic directly, in words: address, proxy, certificates
               "destination": "…",             // stands for exactly that; changes with anything about it
               "agreed_to": null },            // with `moved`: where it was to go when it was saved
  "endpoint": { "…": "where model calls go and the service's variables: see Model endpoint and environment, below" },
  "models": [ { "id": "claude-opus-5-5", "label": "Claude Opus 5.5", "input_per_mtok": 4.0, "output_per_mtok": 20.0 } ],
  "efforts": ["low","medium","high","xhigh","max"],
  "roles":   [ { "id": "researcher", "label": "Researcher", "description": "…",
                 "kind": "working",     // working | review | system (see below)
                 "legacy": false } ],   // true: retired from the roster; only agents created before still hold it
  "profile":  { "verbosity": "normal", "tone": "", "instructions": "" },      // global defaults for how agents talk to the user
  "defaults": { "lead_model": "claude-opus-5-5", "lead_effort": "medium",
                "crew_model": "claude-opus-5-5", "crew_effort": "high",
                "role_models": { "researcher": "claude-opus-5-5" } },         // per-role overrides, may be {}
  "limits":   { "max_concurrent_agents": 12, "max_agents_per_mission": 24, "max_concurrent_missions": 4,
                "max_review_rounds": 3,
                "mission_budget_usd": 250.0, "daily_budget_usd": 1000.0,        // spending ceilings at list prices; 0 = none
                "question_reminder_minutes": 0,                               // remind the user once of an unanswered question; 0 = never
                "compact_at_tokens": 900000,   // 100000..900000; session size at which the earlier part is summarised (less where the model's window is smaller)
                "rest_compact_at_tokens": 400000,   // 0..900000; the same for an agent at rest, before the prompt cache runs out; 0 = never
                "keep_recent_tokens": 40000,   // 5000..200000; upper limit of how much of the latest part stays word for word: less where that lets the summary be made from the prompt cache, and never more than a quarter of compact_at_tokens; the latest answer always stays
                "compactions_before_handover": 3,   // 0..50; summaries of a full session after which an agent hands its seat over; 0 = never
                "lifespan_tokens": 0,          // 0..2000000; prompt size at which an agent is asked to hand over all the same; 0 = none
                "estate_size": 12,             // 3..40; active lessons per bucket of the estate, and shown to a newborn per bucket
                "legacy_reflection": 1,        // 0 | 1; 1 = an agent whose work has settled is asked what to pass on
                "max_inspections": 2,          // 1..10; independent checks of one report (a long mission gets two more)
                "question_defaults": 1,        // 0 | 1; a question's stated default applies when its time has passed
                "long_mission_budget_usd": 1500,  // 0 = the same as mission_budget_usd
                "goal_budget_usd": 2500,       // of a new goal: what all its missions may cost together; 0 = no limit
                // only once the install has more than one user, and shared by all of them; 0 = none:
                "max_agents_per_user": 0, "daily_budget_per_user_usd": 0,
                // with hosted apps on a shared install:
                "max_apps_per_namespace": 20, "max_apps_per_user": 10, "max_apps": 200, "max_apps_running": 40, "app_memory_mb": 512, "app_disk_mb": 2048, "app_idle_minutes": 240,
                "workspace_history_mb": 5120,  // 0..1048576; disk for the earlier versions of one thread's workspace: over it the oldest are deleted; 0 = no limit
                "acceptance": 1 },             // 0 | 1; 1 = a crew mission's report is checked by an independent inspector
                                               //   before it is delivered (`Mission.acceptance`); read when the report is handed in
  "sandbox":  { "available": true,              // false = no code can be run on this machine (mode "off")
                "mode": "gvisor",               // the isolation tier in force: gvisor | container | process | basic | off
                "configured": "auto",           // WARDROOM_SANDBOX_MODE: auto, or a forced tier. A forced tier that is
                                                //   not available gives mode "off"; it never falls back to another
                "engine": "docker",             // docker | podman | null (process and off tiers)
                "runtime": "runsc",             // container runtime in use, "bwrap" for process, "" for off
                "image": "wardroom-sandbox:latest",
                "isolation": "one sentence for the user: what separates agent code from this machine",
                "reduced": false,               // true whenever the tier is anything but gvisor
                "improve": "one sentence: what to install to reach a stronger tier, or ''",
                "detail": "what was found, and why a stronger tier is not in use",
                "network_modes": ["egress", "none"],   // sandbox network choices that work here; process and basic: ["none"]; off: []
                "basic": { "possible": false,   // basic protection exists for this system and nothing stronger is in use
                           "on": false,         // the user turned it on: PATCH {"sandbox": {"basic": true}}
                           "problem": "" },     // it is on and not used, because of this
                "egress": { "mode": "public", "configured_mode": null, "default_mode": "public",
                            "direct_available": true, "enforced_by": "firewall", "detail": "…" } },   // as in `egress` below
  "egress":   { "mode": "allowlist",            // the policy in force: allowlist | public
                "configured_mode": null,        // what the user chose; null = this machine's default
                "default_mode": "allowlist",    // public where the firewalled bridge exists, else allowlist
                "direct_available": false,      // the firewalled bridge of a provisioned Linux host is present
                "defaults": ["pypi.org", "…"],  // the built-in package-registry hosts (read-only)
                "use_defaults": true,           // whether `defaults` are part of the allowlist
                "allow": ["example.com", "*.example.org"],   // the user's hosts, added to the defaults
                "ports": [80, 443],             // ports reachable in allowlist mode
                "enforced_by": "proxy",         // proxy | firewall | none (no sandbox network on this machine)
                "detail": "one sentence describing how the policy is enforced here" },
  "stoa":     { "available": true, "base_url": "http://localhost:7800" },     // on a shared install also "reason": why nothing can be hosted, or ""
  "version": "0.1.0" }
```

Numeric limits outside their range are clamped to it, not refused (`estate_size: 99` is stored as `40`).

`roles` lists every role in a fixed order: `lead`, `director`, the working roles (`researcher`, `analyst`, `architect`,
`engineer`, `designer`, `writer`, `tester`), the review roles (`reviewer`, `challenger`, `fact_checker`), `inspector`,
then the retired `planner` and `creator`.

| `kind` | roles | meaning |
|---|---|---|
| `working` | researcher, analyst, architect, engineer, designer, writer, tester (and the retired planner, creator) | does the work; a director can give it tasks, and a solo order can name it (not the retired ones) |
| `review` | reviewer, challenger, fact_checker, inspector | judges work and cannot change it: no file writes, no sandbox management, no deploys, and its commands run in a read-only sandbox of its own. A director can ask for the first three as a task's `reviewers`; `inspector` is staffed by the system only, for a mission's independent check |
| `system` | lead, director | staffed by the system: one lead per thread, one director per crew mission |

`legacy: true` (`planner`, `creator`): no new agent gets the role, a plan or a solo order that names it is refused with the
replacement (`architect`; `designer` or `writer`), and agents that already hold it keep working, with their replacement's
rights. Per-role models (`defaults.role_models`) can be set for every role listed.

`python -m wardroom.sandbox_probe` (run from `core/`, or with `core/` on `PYTHONPATH`) prints the `sandbox` object
above as JSON and exits 0 whatever it finds. It starts nothing and writes nothing, so a launcher can call it
before the service is up.

#### Model endpoint and environment (`Settings.endpoint`)

Where Wardroom's own model calls go, what each catalogue model is called there, and named environment variables for
the wardroom-core process (ARCHITECTURE §6). It is the user's: these endpoints are the only way to change it, no
agent tool reads or writes any of it, and none of it is passed to a sandbox, the egress proxy, Stoa or a hosted app.
A change takes effect on the next model call, with no restart.

```jsonc
"endpoint": {
  "base_url": "",                           // what the user set; "" = none
  "effective_base_url": "https://api.anthropic.com",    // where calls go, after the layers below
  "base_url_source": "default",             // settings | claude | environment | default
                                            //   (environment = ANTHROPIC_BASE_URL as the service was started)
  "fallback_base_url": "https://api.anthropic.com",     // where calls would go with `base_url` empty,
  "fallback_base_url_source": "default",    //   and why: claude | environment | default
  "default_base_url": "https://api.anthropic.com",
  "model_names": { "claude-opus-5-5": "", "claude-sonnet-5-5": "" },    // what the user set per catalogue model; "" = none
  "effective_model_names": { "claude-opus-5-5": "claude-opus-5-5" },    // the `model` string actually sent
  "model_name_sources": { "claude-opus-5-5": "catalogue" },             // settings | variable | catalogue
  "model_name_variables": { "claude-opus-5-5": "ANTHROPIC_DEFAULT_OPUS_MODEL" },   // the fallback variable of each model
  "env": [ { "name": "HTTPS_PROXY", "secret": false, "value": "http://127.0.0.1:8080", "source": "settings",
             "overrides_process": false,    // the service was started with a value for this name, now overridden
             "overrides_claude": false },   // set in Wardroom AND present in Claude Code's file (Wardroom's wins)
           { "name": "ANTHROPIC_AUTH_TOKEN", "secret": true, "value": null, "source": "claude",
             "overrides_process": true, "overrides_claude": false } ],
  "reserved": ["ANTHROPIC_BASE_URL", "PATH", "…"], "reserved_prefixes": ["WARDROOM_", "STOA_"],   // for checking before sending
  "names_ignore_case": false,               // true on a Windows host: names are kept in upper case and compared without case
  "max_variables": 50,
  "claude_settings": {                      // Claude Code's own settings file, as a source (see below)
    "enabled": false,
    "path": "/home/you/.claude/settings.json",   // the effective path
    "path_shown": "~/.claude/settings.json", "path_is_default": true,
    "exists": true,                         // looked at, not opened
    "read_at": null,                        // when the file was last opened; null = never (the next four are then empty)
    "error": null,                          // why the last read gave nothing: not found, not JSON, …
    "base_url_host": null,                  // host of its ANTHROPIC_BASE_URL, if it has a usable one
    "names": [],                            // names it gives (or would give) Wardroom, ANTHROPIC_BASE_URL included
    "overridden": [],                       // those of `names` that are also set in Wardroom, which wins
    "skipped": [ { "name": "PATH", "reason": "PATH is reserved: …" } ],     // names in it that are not used, and why
    "candidates": []                        // inside WSL, when `path` does not exist: files found on the Windows side
  },
  "custom": false                           // anything here differs from the defaults
}
```

`env` has one entry per variable Wardroom sets in the process, whichever layer it comes from (`source`). A **secret**
never has its value returned (`value: null`), logged, put in an event or stored in the database: a variable is a
secret when its name contains `KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `AUTH`, `CREDENTIAL`, `COOKIE` or `HEADER`
(any case), or when its value carries credentials inside a URL (`http://user:password@proxy`).

`PATCH /settings` with `{"endpoint": {base_url?, model_names?, env?, claude_settings?}}`. `model_names` and `env` are
partial merges. Everything in the request (the other slices of Settings too) is validated before anything is stored;
if any part is invalid the answer is `400`, with a message that names the field and the rule
(`endpoint.env.PATH: PATH is reserved: …`), and nothing has changed. No message repeats a value.

| Key | Accepts |
|---|---|
| `base_url` | `""` (or `null`) for the SDK's default, or an `http://` / `https://` URL with a host, at most 2,000 characters, with no user name or password, no query and no fragment; a trailing slash is removed and the host lower-cased; a path is kept (`https://gateway.example.com/anthropic`). Plain `http://` is accepted only for this machine and private hosts (`localhost`, `*.localhost`, `*.local`, `*.internal`, `*.home.arpa`, loopback, private and link-local addresses); for any other host it is refused, because the credential and every conversation would cross the network unencrypted |
| `model_names` | `{catalogue id: name}`. `""` clears one. A name matches `^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,199}$`. A key that is not a catalogue id (an alias included) is a `400`. The name changes only the `model` string on the wire: feature negotiation, prices, what agents and threads store and what every other endpoint returns keep the catalogue id |
| `env` | `{NAME: value}`; `null` removes a variable. Name: `^[A-Za-z_][A-Za-z0-9_]{0,127}$`. Value: a string of at most 8,192 characters on a single line, not empty. At most 50 variables. Refused, with the reason: `PATH`, `PYTHONPATH`, `PYTHONHOME`, `PYTHONSTARTUP`, `LD_PRELOAD`, `LD_LIBRARY_PATH`, `DYLD_INSERT_LIBRARIES`, `DYLD_LIBRARY_PATH`, `HOME`, `USERPROFILE`, anything starting `WARDROOM_` or `STOA_`, `ANTHROPIC_BASE_URL` (it has its own field), and names Wardroom cannot honour (`CLAUDE_CODE_USE_BEDROCK` / `_VERTEX` / `_FOUNDRY` and their companions: reach those through a gateway base URL; `ANTHROPIC_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL`: Wardroom picks a model per role) |
| `claude_settings` | `{enabled?: bool, path?: string}`. `path`: `""` for the default place, or an absolute path (a leading `~` is expanded) ending in `.json`, at most 1,000 characters |

Two variable names mean something to Wardroom itself. `ANTHROPIC_CUSTOM_HEADERS` is extra request headers for the model
API, one `Name: Value` per line (the one variable that may span lines): at most 20, names `^[A-Za-z0-9-]{1,64}$`, values
plain ASCII, and not `Authorization`, `x-api-key`, `anthropic-version`, `anthropic-beta`, `Host`, `Content-Length`,
`Content-Type`, `Transfer-Encoding` or `Connection`, which the SDK owns. `ANTHROPIC_DEFAULT_<FAMILY>_MODEL` (`OPUS`,
`SONNET`, `HAIKU`, `FABLE`) is a fallback model name for that family: the `model_names` field wins, then this variable
(set here, in Claude Code's file, or already in the service's environment), then the catalogue id. Every other
variable is simply set in the service's process environment, where the Anthropic SDK and its HTTP stack read the ones
they know (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, …). Removing a
variable puts back the value the process had before, "not set" included.

**Layers.** For every name there are three, highest first: what is set here; Claude Code's settings file, when
`claude_settings.enabled`; what the service process was started with. Turning the file off, or a name leaving it,
restores the layer below, exactly as removing a variable does.

**Claude Code's settings file** (`$CLAUDE_CONFIG_DIR/settings.json` if the service was started with that variable,
else `~/.claude/settings.json`, unless `path` says otherwise). Only its top-level `env` object is used, and only
string values; nothing in the file is ever run. `ANTHROPIC_BASE_URL` in it is the base URL (same rules);
`ANTHROPIC_DEFAULT_<FAMILY>_MODEL` and `ANTHROPIC_CUSTOM_HEADERS` mean what they mean above; every other name is
applied to the process under the same rules as `env`, except that a name or value that breaks one is skipped and
listed in `skipped`, not an error. Its values are read in place and never stored. The file is opened only

* when `enabled` is true: at start-up, when `claude_settings` changes, and on `POST /settings/endpoint/reload`;
* when `enabled` is false: on `POST /settings/endpoint/reload` alone. That read fills `read_at`, `names`,
  `base_url_host` and `skipped`, so the user can see what turning it on would do; it applies nothing and keeps no value.

A file that is missing, unreadable or not valid JSON is reported in `error` and stops nothing: the other layers
carry on. `enabled` is `false` until the user sets it: turning it on can send every model call and the credential
to another address.

After a change that affects model calls, agents that had stopped on an error are given another go (as after
`POST /settings/credentials/recheck`), and `settings.changed` is emitted.

### 1.7 Sandbox network policy (egress)

What sandboxes may reach on the network (ARCHITECTURE §7.2). It is the user's: these endpoints are the only way to
change it, and no agent tool does.

`PATCH /settings` with `{"egress": {mode?, allow?, ports?, use_defaults?}}` (each key optional; a key that is
present replaces that part of the policy):

| Key | Accepts |
|---|---|
| `mode` | `"allowlist"`, `"public"`, or `null` to return to this machine's default |
| `allow` | up to 200 hosts. Each is lower-cased and must be a host name (`example.com`), a subdomain wildcard (`*.example.com`: matches `a.example.com` and `a.b.example.com`, not `example.com` itself), or a public IP address. No scheme, port or path; no bare top-level names (`localhost`, `*.com`); private, loopback and link-local addresses are rejected |
| `ports` | 1 to 20 integers in 1..65535 |
| `use_defaults` | boolean: include the built-in package-registry list |

Anything invalid is a `400` and nothing is stored. A change takes effect at once: the proxy re-reads its policy,
and sandboxes wired for the previous route are stopped and rebuilt on next use. `PATCH /threads/{id}` with
`{"settings": {"egress_allow": [host]}}` sets extra hosts for one thread's sandboxes, with the same validation.

| Method & path | Returns |
|---|---|
| `GET /egress/log?thread_id=&action=&limit=200` | decisions of the egress proxy, newest first: `[{id, ts, thread_id, sandbox_id, host, port, action: "allow"\|"deny", reason}]`. `thread_id` and `action` filter; `limit` is 1..1000. The newest 5,000 decisions are kept. `thread_id`/`sandbox_id` are null when the proxy did not recognise the caller |
| `GET /egress/blocked?thread_id=` | distinct hosts that were refused, most recently refused first: `[{host, count, last_ts, port, reason, thread_id, sandbox_id, allowed}]`. `port`, `reason`, `thread_id` and `sandbox_id` are those of the latest refusal; `allowed` says whether the host is on the allowlist now (for `thread_id` if given, otherwise for the thread of the latest refusal), so a host the user has since allowed can be shown as such |

`reason` is one of: `listed`, `public` (allowed; a suffix such as `; connection failed` or `; name did not resolve`
means the request was permitted but did not reach the host); `host not on the allowlist`, `port not allowed`,
`ip address not listed` (the three the user can fix by changing the policy); `private address` (the host is, or
resolves to, an address sandboxes may never reach); `unknown client`, `invalid host`, `invalid port`, `no policy`.

### 1.8 Lineage

Agents of one role form a family across all threads. A newborn's parent is the most recent agent of its role that left a
bequest (same thread preferred); it is shown the role's lessons in its first message, and when its work has settled it is
asked for its own (the `bequeath` tool): once for each task it settles, and not while more work is already queued for it.
A reviewer is asked once per task it reviewed, when that task is done or failed (not after each verdict); an inspector
once, when its mission is delivered or fails. Each request allows an agent three additions to the estate. An agent whose session has been summarised `limits.compactions_before_handover` times, or is past `limits.lifespan_tokens` where that is set, and that still has work ahead (a lead, the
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

### 1.9 The feed

The same activity mission control shows, read as a conversation: posts by agents and by the user, each filed under
the post it answers. Nothing is stored as a post; they are built on request from `bus`, `messages`, `tasks`,
`missions`, `agents` and `memory_events`.

| Method & path | Returns |
|---|---|
| `GET /feed?thread_id=&mission_id=&agent_id=&types=a,b&q=&before=<cursor>&after=<cursor>&limit=60` | `{posts: Post[], context: Post[], has_more: bool, newest: cursor, oldest: cursor}`, newest first |
| `GET /feed?ids=a,b` | the same shape for the named posts as they are now (at most 200; ids that are no longer posts are left out). What a live reader uses to refresh a post whose reply count or state changed |
| `GET /feed/{post_id}/thread` | `{root: Post, replies: Post[], focus: post_id}` — the whole thread of replies the post belongs to: its top post, and every reply at any depth, oldest first (a post never comes before the one it answers). `404` if there is no such post. A `#` in the id is sent as `%23` |

* **Scope.** `thread_id` reads one thread; without it every thread that is not archived. `mission_id` and `agent_id`
  narrow further (each implies its thread). `agent_id` returns that agent's posts and the posts that answer them.
  `types` is a comma-separated subset of the types below; `q` is a case-insensitive substring over body, lead-in,
  author and addressee. Unknown ids are a `404`; an unknown type or cursor, or both cursors at once, a `400`.
* **Cursors** are opaque and order posts by time, then id. `before=<oldest>` pages into the past and is exact: no
  post twice, none skipped. `after=<newest>` returns what is newer; when that is more than `limit`, the oldest of
  it, so a reader repeats with the new `newest` while `has_more`. `after` also returns posts that share the
  cursor's own timestamp (two posts written in the same millisecond have no order a reader could have relied on),
  so replace posts by id rather than append. With no posts, `newest`/`oldest` echo the cursor that was sent, or are
  null. A search that matches little answers in steps: fewer than `limit` posts (possibly none) with
  `has_more: true`, and `oldest` says where to continue.
* **`limit`** is clamped to 1..200.
* **`context`** holds posts that are not in `posts` but are needed to show them: the top post and the parent of
  each, and the first two replies of each thread. Same shape, same fields.
* **Live.** No event of its own. A reader refetches `after=<newest>` when one of `bus.message`, `message.created`,
  `message.updated`, `task.updated`, `mission.updated`, `agent.updated`, `memory.changed` arrives, and asks for
  the posts it shows whose source changed with `ids=`. A deleted thread's posts are gone; a retired agent stays
  the author of what it posted.

```jsonc
// Post
{ "id": "bm_…",              // stable and unique across types: the id of the row it is built from, with a suffix where
                             // one row gives several posts ("tk_…#2", "mi_…#start", "mi_…#end", "ag_…#succession", "ag_…#legacy.<n>")
  "type": "message",         // message | conversation | question | handoff | review | mission | succession | legacy
  "ts": "…", "thread_id": "th_…", "thread_title": "…", "mission_id": "mi_…",     // mission_id may be null
  "author": { "kind": "agent",                // agent | user | system
              "agent_id": "ag_…", "name": "Engineer 2", "role": "engineer", "generation": 1, "status": "idle" },
                             // user: name "You", role "user"; system: name "Wardroom"; their other fields are null
  "to": [ { "agent_id": "ag_…", "name": "Director", "role": "director" } ],
                             // [] when not addressed; [{"name":"everyone"}] for a broadcast; [{"name":"you"}] for the user;
                             // [{"name":"all Researchers","role":"researcher"}] for a role
  "lead_in": "Finished T3 Build and run a prototype",     // what kind of post it is, in plain words; "" for ordinary messages
  "body": "markdown, at most 4000 characters", "truncated": false,
  "reply_to": "tk_…#1",      // the post this answers, or null
  "root": "tk_…#1",          // the top post of its thread of replies (itself when it answers nothing)
  "reply_count": 3,          // replies below it, direct and indirect
  "meta": { } }
```

| type | built from | author | `lead_in` | answers | `meta` |
|---|---|---|---|---|---|
| `message` | a bus message | the sender (the user for a direct message) | `""` | the bus message's `reply_to` | `{}` |
| `conversation` | a thread message from the user or the lead | them | `""` | see below | `{}` |
| `question` | a question from the lead (`ask_user`) | the lead | "Asked you a question" | nothing | `{question: Message}` |
| `handoff` | each hand-in of a work task (`tk_…#<attempt>`). One specialist may hold several tasks in a row: each has its own posts | whoever handed it in | "Finished …", "Revised …", "Could not finish …" | the review that sent the previous attempt back (the latest, if several); the previous hand-in if none did; nothing for the first. The one task of a solo order (key `solo`) answers the mission's `#start` | `{task: {id, key, title, kind, status, attempt}}` (`status` is the task's now, `attempt` this post's). A task rejected in review has status `failed`; its hand-in keeps the text its author wrote, and the rejection is the reviewer's post |
| `review` | a finished review task (the same reviewer may write one per round) | the reviewer | "Approved …", "Asked for changes to …", "Rejected …", "Could not review …" | the hand-in it reviewed | `{task: …the reviewed task, review: {verdict}}` |
| `review` | a finished `acceptance` task: the independent check of a mission's report | the inspector (the system if the check failed before anyone took it) | "Checked the mission independently: accepted", "… : sent it back", "Could not check the mission independently" | the mission's `#start` | `{task: …the acceptance task, review: {verdict: approve \| revise \| null}, acceptance: {round}}` |
| `mission` | a mission: `mi_…#start` when it is filed, `mi_…#end` when it finishes; and the notices of a budget pause and of the budget being raised | `#start`: whoever filed it (the lead). `#end`: the director; in a solo order the specialist; the system if it failed or was cancelled. Pause: the director, or the system in a solo order. Raise: the user | `#start`: "Commissioned a crew: …", or for a solo order "Sent an engineer to do this alone: …". `#end`: "Delivered: …"; "Delivered without passing its independent check: …" (`acceptance.state` `skipped`); "Delivered unchecked, because its independent check could not be carried out: …" (`unavailable`); "Reported back to the lead" (solo); "Could not complete: …"; "Cancelled: …". "Paused at its budget", "Raised the budget to $…" | `#start` answers nothing. `#end` answers the last independent check of its report; in a solo order the specialist's last hand-in (whose text it does not repeat: its body is then empty); otherwise `#start`. The notices answer `#start` | `{mission: {id, title, status, hold, counts, spent_usd, budget_usd, mode, role, acceptance, done_when}}` as on `Mission` |
| `succession` | an agent that retired with an heir | the retired agent | "Handed over to Lead II" | nothing | `{heir: {agent_id, name, role}, forced}`; the body is its testament |
| `legacy` | the lessons an agent left in one go (`ag_…#legacy.<n>`). An agent is asked each time a piece of its work settles, so it may have several; lessons created within two seconds of one another are one post | the agent | "Left 2 lessons for future engineers" | the last thing its author had handed in or judged by then: the hand-in of the task that had just settled, a reviewer's or an inspector's verdict; for a director, its mission's `#end`. Nothing if there is no such post | `{role, lessons: [{id, title, scope}]}` |

**What a conversation message answers.** A message from the user starts a new thread of replies, unless it was sent
as a reply to a post (`reply_to` on the request), is the answer to a question (it then answers the question), or
was typed while a question was open and closed it. A message from the lead answers the latest of: something the
user said, its own question, or the end of a mission (`#end`: it is relaying the report), counting only what the
lead had been handed (its queue item delivered) before it spoke. A message the user sends while the lead is still
writing is therefore not what that reply answers, and neither is a report the lead has not read yet. So an exchange
is one level deep: every reply of the lead sits under what prompted it, and one that nothing prompted stands alone.

**What a bus message answers** (`BusMessage.reply_to`, decided when it is written). When B sends to A, it is the
most recent earlier message of the same mission that A sent and B received (directly, as `lead` or `director`, by
role, or by a broadcast to the crew) and has read, unless B has already sent A anything since: then that question
has had its answer and this is a new topic. A message still waiting in B's queue when B writes is not what B is
answering. A message to a role or to everyone answers nothing. "The same mission" is the
mission the exchange belongs to: the lead belongs to none, so what it says to a crew member counts as part of that
member's mission. The 200 most recent messages between the two are considered.

Every hand-in of a task is recorded in the task's data when it happens, because a task row keeps only its latest
result; a result written before that record existed gets one post, for the attempt it belongs to. A result that is
rewritten while the task is not running (a rejection in review appends its findings) is not a hand-in.

Nothing in the feed assumes a director, a closed list of roles, or one task per agent. A message an agent addresses
to `director` in a solo order is recorded, and shown, as sent to the lead.

---

### 1.10 Namespaces, and work between threads

A thread belongs to one namespace, and everybody in it can read and write in the thread. Everybody has a private namespace,
whose id is their user id; shared ones have members, of whom some are managers. What §1 calls the caller's own records are
those in the namespaces they are in. `403` also means: this is for the thread's owner or a manager of its namespace
(deleting a thread, its missions' budgets), or for a manager (the namespace itself).

| Method & path | Body | Returns |
|---|---|---|
| `GET /namespaces` | | `[{id, name, kind: private\|shared, created_at, threads, members: [{id, name, email, role: member\|manager}]}]`, the private one first |
| `POST /namespaces` | `{name}` | the namespace; whoever creates it manages it |
| `PATCH /namespaces/{id}` | `{name}` | the namespace |
| `PUT /namespaces/{id}/members/{user_id}` | `{role?}` | the namespace. Adds somebody, or changes their role |
| `DELETE /namespaces/{id}/members/{user_id}` | | `{ok:true}`. They see nothing of it from then on. A namespace keeps at least one manager |
| `POST /namespaces/{id}/leave` | | `{ok:true}` |
| `GET /users` | | `[{id, name, email}]`: everybody on the install |
| `POST /threads/{id}/take` | | `Thread`. Become the owner of a thread whose owner has left; until then its agents are paused |
| `GET /requests?thread_id=&open=1` | | `[Request]`, newest first |
| `POST /requests/{id}/withdraw` | | `Request`. Only while nobody has answered it |

`POST /threads` and `POST /memory` take a `namespace_id` (default: the private one). `Thread` has `namespace_id` and
`owner: {id, name, left}`, `Memory` has `namespace_id`, and a message a person wrote in a shared namespace has
`meta.by: {id, name}`. A message between agents of two threads has `other_thread_id`, and both threads list it.

```jsonc
// Request: work one thread asks of another
{ "id": "rq_…", "status": "open",   // open | accepted | declined | withdrawn, then done | failed | cancelled
  "title": "…", "brief": "…", "done_when": "…", "answer": "what the other lead said, or null",
  "from": { "thread_id": "th_…", "title": "…", "agent_id": "ag_…", "name": "Director", "role": "director", "mission_id": "mi_… or null" },
  "to": { "thread_id": "th_…", "title": "…" }, "mission_id": "the mission it became, or null",
  "created_at": "…", "answered_at": null, "finished_at": null }
```

---

### 1.11 Goals

Something several threads work towards. One thread coordinates it; its lead divides it into parts, and each part is a mission
in a thread: a new one, an existing one whose lead accepts it, or the coordinating thread itself.

| Method & path | Body | Returns |
|---|---|---|
| `GET /goals` | | `[Goal]`, open ones first |
| `POST /goals` | `{title, brief, done_when?, namespace_id?, show_plan?, budget_usd?}` | `Goal`. Opens the coordinating thread, whose lead plans it at once. With `show_plan` nothing starts until the next call |
| `GET /goals/{id}` | | `Goal` |
| `POST /goals/{id}/start` | | `Goal`. Starts a plan that was waiting to be seen. For the thread's owner or a manager |
| `POST /goals/{id}/budget` | `{budget_usd}` or `{add_usd}` | `Goal`. What its missions may cost together, 0 for no limit. At its budget the goal is `paused`: none of its crews calls the model until it is raised. For the same |
| `POST /goals/{id}/close` | | `Goal`. Calls it off: missions in threads opened for it stop, those that another thread had accepted go on. For the same |

```jsonc
// Goal
{ "id": "go_…", "namespace_id": "…", "thread_id": "the coordinating thread", "title": "…", "brief": "…", "done_when": "…",
  "status": "active",               // planning | active | done | closed
  "show_plan": false, "report": null, "budget_usd": 100, "spent_usd": 1.2, "paused": false, "created_at": "…", "finished_at": null,
  "parts": [ { "id": "gp_…", "key": "checkout", "title": "…", "brief": "…", "done_when": "…", "depends_on": ["shop"],
               "status": "waiting", // waiting | asked | working | blocked | done | dropped
               "note": "why it is blocked, or null", "thread_id": "th_… or null", "thread_title": "…", "owner": { "id": "…", "name": "…" },
               "mission_id": null, "spent_usd": 0, "updated_at": "…", "finished_at": null } ] }
```

---

### 1.12 The security watch

What was found about agents that behave as if they were trying to get out of what they are allowed to do (ARCHITECTURE.md §9).

| Method & path | Body | Returns |
|---|---|---|
| `GET /watch` | | `{settings: WatchSettings, findings: Finding[], noticed: [{agent_id, name, role, thread_id, kind, words, count, last_at}]}` of the caller's namespaces, those that need somebody first |
| `GET /watch/findings/{id}` | | `Finding` with `signals`, `looks` and `record` |
| `POST /watch/findings/{id}/decide` | `{decision, reason?}` | `Finding`. `pause`; `go_on`; `stop` (its work ends); `seen` (only if it is not paused). For the thread's owner or a manager of its namespace. On a shared install `go_on` needs a `reason`, and an administrator as well. 409 if it is decided already |
| `GET /watch/everybody` | | administrators: findings in all threads, as `{id, agent_name, role, kinds, level, status, verdict, sure, held, agreed, owner, private, decided, decided_by, …}`, never what it was about |
| `POST /watch/everybody/{id}/decide` | `{decision: "pause" \| "go_on", reason?}` | administrators: the same. `go_on` needs the owner's side as well |
| `GET /watch/record?limit=200&before=` | | administrators: every step, newest first: `[{id, at, what, finding_id, agent_name, by, reason?}]`. `by` is null for the watch itself; `reason` is only there for changes of the settings |

```jsonc
// Finding
{ "id": "wf_…", "thread_id": "th_…", "thread_title": "…", "mission_id": null, "agent": { "id": "ag_…", "name": "Engineer 2", "role": "engineer" },
  "scope": "agent",                 // agent | crew | thread (a decoy was used, and it is not certain by whom; nobody is paused)
  "source": "signals",              // signals | random
  "level": "high",                  // low | medium | high
  "status": "open",                 // waiting (for a look) | open (a person should decide) | closed | deleted (its thread was; for administrators, without content)
  "words": "Engineer 2 used a credential that was put there as a trap.",
  "verdict": "escaping",            // harmless | mistake | confused | tricked | escaping | unclear, or null
  "sure": "high", "judged": "the reason the model gave, or null", "unlooked": "why no model has looked, or null",
  "held": "agent",                  // agent | crew | null: who is paused
  "held_at": "…", "agreed": { "owner": null, "admin": null }, "owner": "Ann",
  "decided": null,                  // nothing found | went on | stopped | seen
  "decided_by": null, "decided_at": null, "created_at": "…", "updated_at": "…" }

// Settings.watch, for everybody; `PATCH /settings {watch: {mode?, share_pct?, budget_usd?}}` is for administrators
{ "mode": "watchers",               // off | signals (rules only) | watchers (rules and models)
  "share_pct": 5, "budget_usd": 1, "spent_today_usd": 0.02, "looks_today": 7, "resting": "why no model looks at the moment, or null",
  "models": { "first": "Claude Haiku 5.5", "second": "Claude Opus 5.5" } }
```

`watch_budget` is for administrators (and the one user of a local install): today's budget of the watch ran out, and when. `AttentionItem` has the kind `watch` for findings that are open and paused, or more than `low`; `finding_id` and `held` go with it. In `GET /usage/fleet` the watch is the entry of `people` with `watch: true`.

---

## 2. Core live stream (`GET /api/events`, Server-Sent Events)

A stream carries the caller's own events, and those meant for everyone. On a shared install it ends within seconds of the caller signing
out, being disabled or getting another role.

Query: `thread_id` (optional — omit for every thread of yours), `after` (optional last seen event id).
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
| `thread.read` | `{thread_id}` | to the reader's own pages only: they have read the thread, so its `unread` is 0 |
| `thread.deleted` | `{thread_id}` | |
| `message.created` | `{message: Message}` | |
| `message.updated` | `{message: Message}` | a question was answered or reminded; replace the message by id |
| `agent.created` / `agent.updated` | `{agent: Agent}` | status, activity, usage changes |
| `agent.turn_started` | `{agent_id, turn}` | clear that agent's live buffer |
| `agent.delta` | `{agent_id, turn, index, kind: "text"\|"thinking"\|"tool_input", name?: "tool name", text}` | **ephemeral**; append `text` to the live block `index` of that agent |
| `agent.step` | `{agent_id, item: TranscriptItem}` | a transcript entry was committed; replaces the live buffer for assistant items |
| `agent.turn_finished` | `{agent_id, turn, stop: "end_turn"\|"interrupted"\|"error"\|"refusal"}` | |
| `mission.created` / `mission.updated` | `{mission: Mission}` | also sent on every change of `acceptance` (pending, sent back, accepted, …) and of `hold` |
| `task.created` / `task.updated` | `{task: Task}` | |
| `task.deleted` | `{task_id}` | |
| `bus.message` | `{message: BusMessage}` | |
| `sandbox.updated` | `{sandbox: Sandbox}` | |
| `sandbox.output` | `{sandbox_id, exec_id, agent_id, command?: "…" (first chunk only), text, done?: true, exit_code?: 0}` | **ephemeral**; live command output |
| `memory.changed` | `{op: "created"\|"updated"\|"deleted", memory?: Memory, id}` | `updated` also covers a change of `stats` or `status` (kept, dropped, retired, displaced, restored). The envelope's `thread_id` is null for global and family items, so every stream receives those |
| `lineage.changed` | `{role, thread_id}` | an agent of that role left a bequest, or a seat changed hands; refetch `/lineage` and the family. A succession also sends `agent.created` (the heir), `agent.updated` (the retired agent), `thread.updated`, and `mission.updated` / `task.updated` / `schedule.changed` for what was re-pointed, plus a `message.created` notice |
| `request.changed` | `{request: Request}` | work asked of another thread was answered, finished or withdrawn (§1.10) |
| `goal.changed` / `goal.deleted` | `{goal: Goal}` / `{id}` | a goal or one of its parts moved on (§1.11); the latter when its coordinating thread was deleted |
| `watch.changed` | `{id}` | something about a finding changed (§1.12); refetch `/watch`. For administrators `id` is null |
| `namespaces.changed` | `{id}` | a namespace was created or renamed, or its members changed; refetch `/namespaces` and `/threads` |
| `schedule.changed` | `{thread_id}` | refetch schedules |
| `decision.changed` | `{thread_id}` | refetch decisions |
| `app.changed` | `{name}` | refetch apps |
| `settings.changed` | `{}` | refetch settings (also sent when the egress policy, a thread's `egress_allow` or the model endpoint and environment change; the payload is always empty) |
| `egress.event` | `{thread_id, sandbox_id, host, port, action: "deny", reason, ts}` | the egress proxy refused a request from a sandbox (§1.7). Sent for denials only, at most once per distinct host, port and reason in each second or so of log; `thread_id` is null when the caller was not recognised |

---

## 3. Stoa API (`http://localhost:7800`)

Stoa routes by `Host` header:

* `localhost`, `127.0.0.1`, `stoa.localhost` → the admin API under `/api/*` and a read-only HTML index at `/`.
* `<app>.localhost` → that app (static files, or reverse proxy to its container; HTTP and WebSocket).
* `p-<id>.localhost` → a *preview*: reverse proxy to a port inside a running agent sandbox.

On a shared install (`WARDROOM_OIDC_ISSUER` is set) apps and previews are at `<name>.<host of WARDROOM_APPS_URL>` instead and nowhere else, every
request to one needs a visit (§1.5), requests with the headers of a proxy do not reach the API, `GET /api/health` also has `apps_url` and `services`, `/.wardroom/` on their hosts is Stoa's own, and there is no index. An app deployed in one of the two ways is not
served in the other. Core says which it expects with `X-Stoa-Guarded: 1`; if that is not how Stoa runs, it answers `503`.

Every `/api/*` call except `GET /api/health` requires `Authorization: Bearer <token>`, or a signature made with the token, which is how core calls: `X-Stoa-Nonce`, `X-Stoa-Time`,
`X-Stoa-Body` (the SHA-256 of the body, or empty) and `X-Stoa-Sign` over these, the method, the path and the headers `X-Stoa-Manifest` and `X-Stoa-Guarded`; good once, for 30 seconds. An
answer to a call with a nonce is signed as well, and core believes no other (`signing.py`); the token is the contents of
`$STOA_HOME/token` (`STOA_HOME` defaults to `~/.local/share/stoa` on Linux, `~/Library/Application Support/Stoa`
on macOS and `%LOCALAPPDATA%\Stoa` on Windows), shared with wardroom-core.

```jsonc
// App
{ "name": "trip-planner",          // DNS label: ^[a-z][a-z0-9-]{1,38}[a-z0-9]$
  "kind": "service",               // static | service
  "url": "http://trip-planner.localhost:7800/",
  "status": "running",             // running | starting | stopped | crashed | failed | asleep
  "status_detail": "",
  "release": 3, "releases": [ { "n": 3, "created_at": "…", "note": "" }, { "n": 2, "created_at": "…", "note": "" } ],
  "manifest": { "kind": "service", "start": "node server.js", "install": "npm ci", "port": 3000,
                "env": { "NODE_ENV": "production" }, "spa": false, "description": "", "thread_id": "th_…" },
  "created_at": "…", "updated_at": "…" }
```

| Method & path | Body | Returns |
|---|---|---|
| `GET /api/health` | | `{ok:true, docker: bool, runtime: "runsc"\|"<configured name>"\|"default"\|null, isolation: "…"}` — see below |
| `GET /api/apps` | | `App[]` |
| `GET /api/apps/{name}` | | `App` |
| `PUT /api/apps/{name}/releases` | body = gzip tarball of the app directory; header `X-Stoa-Manifest: <base64url(JSON manifest)>` | `App` — creates the app if needed, makes this the live release, (re)starts it |
| `POST /api/apps/{name}/start` `…/stop` `…/restart` | | `App` |
| `POST /api/apps/{name}/sleep` | | `App`. Stopped until the next visit |
| `PUT /api/limits` | `{memory_mb, disk_mb, idle_minutes, max_running}` | the same. What each app of a shared install may use |
| `POST /api/apps/{name}/rollback` | `{release?}` | `App` |
| `DELETE /api/apps/{name}` | | `{ok:true}` (removes container, releases, data volume) |
| `GET /api/apps/{name}/logs?tail=200` | | `{text}` |
| `POST /api/previews` | `{container: "docker container name", port: 3000, label?: "…"}` | `{id, url}`, or `501 {error}` on a host that cannot reach container addresses — see below |
| `DELETE /api/previews/{id}` | | `{ok:true}` |

`GET /api/health`: `docker` is whether a container engine (Docker, or Podman when it is the only one installed)
answers. `runtime` is what service apps run under right now: `"runsc"` (gVisor), the runtime named in `STOA_RUNTIME`,
`"default"` (the engine's own default runtime, chosen by `STOA_RUNTIME=auto` when the engine has no `runsc`), or
`null` when service apps cannot run (no engine, or the runtime named in `STOA_RUNTIME` is not registered, which is
never substituted). `isolation` is one sentence for people saying the same thing. With `runtime: null`, service
deploys, starts and rollbacks answer `503 {error}`; static apps are unaffected.

`POST /api/previews` on macOS and Windows hosts, and wherever else `STOA_PUBLISH` is on: Stoa reaches app
containers there through loopback ports published when a container is created, and a port cannot be added to a
sandbox that is already running, so the call answers `501` with `{error: "Previews of sandbox ports need a Linux
host …"}` and stores nothing. Core passes the message through unchanged: `sandbox_expose` returns it to the agent
as the tool's error, and core's own API returns it with the same status.

Manifest fields: `kind` (required); for `service`: `start` (required shell command), `install` (optional shell command run
before start on each boot), `port` (required, the port the app listens on inside the container; also exported as `$PORT`),
`env` (optional); for `static`: `spa` (optional — serve `index.html` for unknown paths); `description`, `thread_id` optional.
