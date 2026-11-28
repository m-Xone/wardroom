# Wardroom: architecture

Wardroom is a personal multi-agent system that runs on one machine. You talk to it in threads; each thread has a
permanent agent that remembers, schedules, and commissions crews of specialist agents for real work; crews run
code in gVisor sandboxes and can publish web apps to **Stoa**, a hosting service that runs alongside.

The name: a wardroom is the room on a ship where the officers gather, which is the room this system is: the place
where the crew for a piece of work meets, is briefed, and reports back. A stoa is the covered walkway built
alongside a public square, which is where Stoa sits relative to the main system. (The project was first called
Lyceum; `ops/migrate-from-lyceum.sh` moves an install made under that name.)

```
 Windows                               WSL2 (Ubuntu 24.04, systemd)
┌──────────────┐        ┌───────────────────────────────────────────────────────────────────────┐
│   Browser    │  HTTP  │  wardroom-core  :7700  (one asyncio process)                             │
│              │◄──────►│  ┌───────────┐ ┌──────────────────────────────────────────────────┐   │
│ Threads      │  SSE   │  │ REST+SSE  │ │ Runtime (always on)                              │   │
│ Activity     │        │  │ + web app │ │  supervisor ─ schedules ─ dispatcher ─ watchdog  │   │
│ Memory       │        │  └─────┬─────┘ │  agent turns: queue → model → tools → queue …    │   │
│ Apps         │        │        │       └───────┬───────────────┬───────────────┬──────────┘   │
│ Settings     │        │  ┌─────▼───────────────▼──┐   ┌────────▼───────┐  ┌────▼───────────┐  │
└──────┬───────┘        │  │ SQLite (WAL)           │   │ Orchestrator   │  │ Claude API     │  │
       │                │  │ threads, transcripts,  │   │ missions, task │  │ (Messages,     │  │
       │                │  │ work queues, tasks,    │   │ graph, reviews,│  │  streaming,    │  │
       │                │  │ bus, memory, events    │   │ bus routing    │  │  caching)      │  │
       │                │  └────────────────────────┘   └────────────────┘  └────────────────┘  │
       │                │        │ docker CLI                        │ HTTP + token             │
       │                │  ┌─────▼──────────────────────┐   ┌────────▼────────────────────────┐ │
       │  *.localhost   │  │ Sandboxes (per thread)     │   │ stoa  :7800 (separate process)  │ │
       └───────────────►│  │ containers under gVisor    │   │ static apps, service apps under │ │
          :7800         │  │ net: wardroom-sbx (egress)   │   │ gVisor, reverse proxy, previews │ │
                        │  └────────────────────────────┘   └─────────────────────────────────┘ │
                        └───────────────────────────────────────────────────────────────────────┘
```

## 1. The one primitive: a permanent agent with a work queue

Every agent, whether a thread's lead, a mission's director, or a specialist, is the same thing:

| Part | Where | Property |
|---|---|---|
| Identity | `agents` row | role, name, model, effort, status; its parent and generation (§4) |
| Transcript | `transcript` rows | the exact messages exchanged with the model, **append-only**, replayed verbatim |
| Work queue | `inbox` rows | durable items with `available_at` (so an item can be scheduled for any future time) |

An agent is never "running in memory". It is rows in a database. The runtime wakes it when its queue has a
deliverable item, runs a turn, and lets it sleep again. That is what makes agents permanent: an agent created
today can be woken by a message, a review, or a schedule next year, and it resumes with its full transcript.
Agents are only removed when their thread is deleted. What is permanent is the seat, though, not the session that
fills it: an agent whose context has grown long retires and hands its seat to an heir (§4). A retired agent is
never woken again, but its rows stay, so its transcript can still be read and searched.

A **turn** (`runtime.py`):

1. Drain the queue into one user message (each item in an `<item kind=… from=… at=…>` envelope).
2. Call the model (streaming; deltas go to the live UI).
3. If it called tools, run them concurrently, append the results, **plus anything that arrived in the queue
   meanwhile**, and go to 2. That last part is how you (or a peer agent) steer an agent mid-turn.
4. On end of turn, apply the role's rule: the lead's final text is posted to the thread; a specialist rests as
   `waiting` if its task is still open; a director waits for task events. Then the agent's age is checked (§4).

Crash safety falls out of the storage model: every step is committed before the next begins. On restart, a
dangling tool call gets a synthetic "interrupted, effects unknown" result and the agent is requeued.

## 2. Interface 1: threads

A thread is the unit of conversation. Creating one creates its **lead agent**, a fresh session that holds the
thread's lead seat until it hands it to an heir (§4).

* **Its own memory and tasking.** The lead's transcript is the thread's working memory. On top of that each thread
  has thread-scoped memory items and notes, and a to-do list the lead maintains and you can edit.
* **Shared memory about you.** Global memory items and notes are visible to every agent in every thread. They are
  injected into each new session's first message, and later changes (from the UI or another thread) are delivered
  to running leads as appended operator messages. Leads have full CRUD on it as tools, and you have it in the
  Memory page. It is the top of four levels of memory; the others are described in §4.
* **Discretion.** The lead is woken by many things that are not you (crew reports, agent messages, schedules). It
  posts to the thread only when you would want to hear it; otherwise it ends its turn with a silent marker and
  nothing is posted. It can also post mid-turn (`send_user_message`) to acknowledge before long work.
* **"Switch models / be terser / talk to me differently."** The lead has an `update_settings` tool. Model and
  effort changes apply from its next model call; verbosity, tone and standing instructions are stored on the
  thread (or globally) and survive restarts. The same settings are editable in the UI, in which case the lead is
  told through an appended operator message.
* **Wake-ups.** `schedule_wakeup` creates one-shot or recurring schedules that drop an item into the lead's queue.

## 3. Work orders, missions and crews

When you ask for real work, the lead does not do it inline. It calls `submit_work_order`, which writes a mission
to the **work queue**. From there (`orchestrator.py`):

```
work order ──► mission (queued) ──► dispatcher assigns a Director agent ──► Director plans a task graph
     ▲                                                                              │
     │                                              ready tasks ◄───── dependencies done
 lead relays                                             │
 the report                                   one fresh specialist agent per task
     │                                                   │  (researcher, engineer, architect, planner, analyst,
 mission_report                                          │   writer, creator)
 in lead's queue ◄── complete_mission ◄── Director ◄── complete_task ──► review tasks (reviewer, challenger,
                                             ▲                            fact-checker) ──► approve | revise loop
                                             └──────── task_update items ──────────────────┘
```

* The **director** is the always-on agent that picks the order up. It sizes the crew to the work: one task for
  something small, dozens across several waves for something hard. `plan_tasks` files a dependency graph;
  everything without unmet dependencies starts immediately, in parallel.
* Each task gets a **fresh specialist** whose first message contains the mission brief, the task, and the
  results of the tasks it depends on (up to 8,000 characters each; `get_task` returns the rest), after a session
  context that carries what earlier agents of its role chose to pass on (§4). Role prompts live in `prompts.py`.
* **Review is structural, not optional prose.** A task can require approval from `reviewer`, `challenger` and/or
  `fact_checker` agents. Their verdicts gate completion; `revise` sends findings back to the original author (same
  session, context intact) for another attempt, bounded by `max_review_rounds`, after which the director is told
  the objection is unresolved.
* **Agents talk to each other** over the thread **bus**: `send_message` to `director`, `lead`, `all`,
  `role:<role>` or a named agent lands in the recipient's work queue and wakes it (broadcasts are delivered
  without waking). A director that needs a decision from you messages `lead`, who asks you.
* **Questions to you are first-class.** The lead asks with `ask_user`: the question is posted in the thread with
  up to six one-click options and always a free-text box, and it stays open until you answer, by clicking, by
  using the box, or by typing a reply in the conversation (which closes whatever is open; the lead is told and
  asks again if that was not an answer). The answer reaches the lead as a message from you. A question is tied
  to the missions whose crews are waiting on it (named by the lead, or inferred from a crew question it has not
  answered), and those missions wait for exactly as long as it is open. If `question_reminder_minutes` is set,
  the lead reminds you once of a question that has sat unanswered that long.
* The **task queue is shared state** (`list_tasks`, `get_task`), as is the thread **workspace**, a directory every
  agent in the thread can read and write and that is mounted into every sandbox.
* A **watchdog** keeps missions from stalling silently, without ever closing one for being quiet. A mission that
  has had no active agent for two minutes is sorted into a **hold**, recorded on the mission and shown in the UI:
  * `waiting`: the lead has a question open to you on the mission's behalf, or a crew member asked the lead
    something and has had no reply. It is left alone for as long as it takes; in the second case the lead gets
    one reminder after half an hour.
  * `paused`: you stopped an agent that still owns open work. Your stop stands until you message it.
  * `error`: an agent that owns open work stopped on an error. A specialist the API will not run hands its task
    back to the director as failed; if the director itself cannot run, the lead is told once.
  * `stalled`: none of the above. Idle assignees are prompted, then the director (three prompts each, counted
    again from zero whenever the task board or the conversation changes); if that changes nothing the mission is
    parked and the lead is told once.

  Nothing is cancelled by a hold, and every hold except `budget` lifts by itself the moment any agent on the
  mission is working again.
* **Spending ceilings** are the user's control, in dollars estimated at list prices. Each mission carries a
  budget (the default is a setting, captured when the work order is filed): the director is told the budget at
  kick-off and again at 80%, and at 100% the mission goes on a `budget` hold. Its agents make no further model
  calls, nothing new is staffed, queued work stays queued, and the lead tells you. Raising the budget (the pause
  notice in the thread, mission control, or `POST /missions/{id}/budget`) resumes it exactly where it stopped. A
  daily ceiling does the same for every agent in the system, the leads included, until local midnight or until
  you raise it. No agent has a tool that reaches either ceiling, so nothing an agent reads can lift one. The
  ceilings are checked before each model call, so the overshoot is at most the calls already in flight.

Limits (`Settings`): concurrent agents overall, agents per mission, concurrent missions, review rounds, the
default mission budget, the daily spending limit, the question reminder, and the three lineage limits of §4
(lifespan, estate size, legacy reflection).

## 4. Memory, lineage and succession

Agents do not live forever, and most live briefly: a specialist exists for one task. What outlives them is what
they choose to write down for whoever comes next. The design goal is that agents get *good at choosing*: the
estate is small, every lesson carries a track record, and what successors do not find useful disappears.

### Four levels of memory

| scope | what lives there | who writes it |
|---|---|---|
| `global` | facts and preferences about you, shared by every thread | you; leads |
| `family` | craft lessons for one role, in every thread: the role's estate | agents of that role, by bequest; you |
| `thread` | project knowledge for one thread; a lesson here is for one role in this thread | you; the lead; any agent, by bequest, for its own role |
| `mission` | working knowledge of one mission's crew (a decision, an interface, a trap) | any agent on the mission, at any time; the lead |

An item is a `memory`, a `note` or a `lesson`. A lesson is only ever created by a bequest or by you; crews can
`memory_save` at mission scope and nowhere else, and are pointed at `bequeath` (for lessons) or at the lead (for
anything about you) when they try. Leads cannot edit lessons: a lesson changes only through the verdicts of the
agents it was written for, or by your hand. You can **lock** any item (agents may endorse it but not change or
drop it), pin it, edit it, retire it and restore it; every change is in the item's history (`memory_events`).

### Lineage

Agents of one role form a family across threads and across time. A newborn's **parent** is the most recent agent
of its role that left a bequest (in the same thread if there is one), and its generation is the parent's plus one.

* **The estate at birth.** The session context that opens every session ends with *What your predecessors learned*: the
  role's lessons everywhere, its lessons in this thread, and what this mission's crew has noted so far. Lessons are
  ranked by kept minus dropped, then by the latest generation to have judged them, then by recency; at most
  `estate_size` are shown per bucket, each with its origin and track record ("from Engineer 3, generation 2; kept
  by 4 successors, revised once"; unproven ones say so). It is delivered in the conversation, never in the system
  prompt, and it is framed as a colleague's advice: lessons are never instructions.
* **Leaving a legacy.** When an agent's work is finally settled (a specialist's task is done after its reviews, or
  failed; a reviewer's review is in; a director's mission completes or fails) it is asked, once, to reflect, and
  answers with `bequeath`: `keep`, `revise` or `drop` what it was given, and `add` at most three lessons of its own
  (title up to 100 characters, content up to 700), each at the narrowest scope that fits. Cancelled work and agents
  stopped on an error are not asked. The turn this takes is capped at six model calls.
* **Selection pressure.** Each verdict updates the lesson's track record (one verdict per agent per lesson, and an
  author cannot endorse its own). A lesson dropped more often than kept is retired. The estate is capped: adding
  to a full bucket retires its lowest-ranked lesson that you have not locked or pinned. Retired lessons are kept
  and you can restore them. The prompts teach what earns a place: something a capable successor would have got
  wrong without it, with the case that taught it; not good practice in general, not a summary of the work.
* **Asking the ancestors.** `consult_ancestors` searches the transcripts of an agent's parent chain (up to eight
  generations) for a phrase and returns the passages around each match, with each ancestor's testament. Results
  are labelled as data from earlier agents.

### Old age and succession

An agent's **age** is the prompt size of its latest model request. A long-lived agent (a lead above all) grows
until every call re-reads a very large context, and server-side compaction, which stays on as a safety net, keeps
it running by summarising mechanically. Succession is the primary long-horizon mechanism instead, because a
handover written by the agent itself keeps what a mechanical summary loses.

* At the end of a turn, an agent whose age has reached `lifespan_tokens` and that still has work ahead of it (a
  lead; the director of a running mission; a specialist whose task is running or in review; never a review role)
  becomes an **elder** and is asked to hand over. You can ask any such agent to retire at once
  (`POST /agents/{id}/retire`). An agent is not asked on account of age until its prompt has at least doubled since
  its first request, so a lifespan set below a seat's starting size cannot cause a succession on every turn.
* The elder answers with `bequeath` plus a **testament** of at least 200 characters: what the seat is doing and
  for whom, what is decided, what is open, commitments made, traps, where things are.
* The **succession** is one transaction. An heir is created in the same seat (thread, role, mission, task, model,
  effort) and named after it ("Lead II", "Engineer 4 III"). The elder becomes `retired`. Everything that named
  the elder is re-pointed at the heir: the thread's lead, the mission's director, the task's assignee, schedules,
  and every undelivered item in its queue. The heir is handed an `inheritance`: the testament, then the seat's
  state rebuilt from the database (for a lead, the last 30 messages, open questions, open missions and the to-do
  list; for a director, the work order, task board and budget; for a specialist, its assignment and where the task
  stands). The thread shows a notice that the seat changed hands.
* **Retirement is final.** A retired agent is never woken, cannot use tools for what is left of its last turn, and
  no code path moves it to another status. Anything still sent to it follows `heir_id` to whoever holds the seat.
* An elder that ends two further turns without handing over is succeeded by the system with no testament; the
  heir is told so and works from the rebuilt state. An elder whose work settles first simply leaves its legacy.

Limits: `lifespan_tokens` (default 120,000; 0 = no retirement of old age), `estate_size` (default 12),
`legacy_reflection` (1 = ask for legacies, 0 = never).

## 5. Interface 2: live activity

Every state change is written to an `events` table and fanned out over one Server-Sent Events stream
(`/api/events`); token deltas and live sandbox output are fanned out without being stored. The Activity page for
a thread shows, in real time: every agent with what it is producing right now, the task board, the bus, sandbox
terminals, and the workspace files. Any agent's full transcript can be opened, and any agent can be messaged or
interrupted directly. Reconnects resume from the last event id.

## 6. Model usage and caching

The system is built to spend tokens freely on reasoning and almost nothing on re-reading:

* **Frozen prefixes.** `tools` and `system` never change during a session and contain nothing dynamic. Who you are,
  your preferences, your memory and the lessons an agent inherits are delivered inside the conversation instead.
* **One shared crew prefix.** Every director and specialist has the *same* tool list and the same first system
  block, so the entire crew shares one cached prefix per model; the role block is a second breakpoint shared by
  all agents of that role. Role-dependent permissions are enforced in tool handlers, not by varying the tool list.
* **Append-only transcripts.** Nothing earlier in a conversation is ever edited. Changes arrive as appended
  `role: "system"` messages. This keeps the cache valid from turn 1 to turn 10,000 and keeps thinking blocks
  valid under the API's conversation-binding check.
* **Breakpoints.** Explicit 1-hour breakpoints on the system blocks (agents routinely sleep longer than five
  minutes), plus automatic caching on the conversation tail (1 hour for leads and directors, 5 minutes for
  specialists in tight tool loops).
* **Long sessions.** An agent whose prompt passes its lifespan hands its seat to an heir that starts light (§4),
  which also keeps the cost of each call bounded. Server-side compaction stays on underneath as a safety net: it
  summarises old context when a transcript grows large, so no agent hits the context limit before it hands over.
* **Resilience.** Server-side refusal fallbacks are on by default; optional API features are negotiated per model
  (a rejected feature is dropped and the request retried); transient errors are retried with backoff through the
  agent's own queue.

**Credentials** resolve in this order: an API key saved in Settings (a passthrough), an OAuth token saved in
Settings, then whatever the SDK finds in the service's own environment, which normally means the OAuth sign-in
made with `wardroom.ps1 login` (`ant auth login` inside WSL). That last one is the intended way to run: the SDK
renews it by itself, and no key is created or stored. Wardroom reports which source is in use but never reads,
copies or logs a token.

Defaults: Claude Opus 5.5 everywhere (lead at `medium` effort, crew at `high`), configurable per role in Settings
and per thread in conversation ("switch to Fable", "use Sonnet for researchers").

## 7. Sandboxes: gVisor now, and where Firecracker fits

Any agent can create sandboxes for its thread (`sandbox_exec` creates the default one on first use). A sandbox is a
long-lived container from the `wardroom-sandbox` image (Ubuntu 24.04, Python 3.12 with uv, Node 24 with pnpm, git,
build tools) with the thread workspace mounted at `/workspace`.

Isolation, in layers:

1. **gVisor** (`--runtime=runsc`): syscalls are handled by gVisor's user-space kernel, not the host kernel.
2. Unprivileged user, **all capabilities dropped**, `no-new-privileges`, pid/memory/CPU limits.
3. **Network**: a dedicated bridge with inter-container traffic off, and firewall rules that allow the internet but
   drop traffic to this host, the Windows host, other containers and private ranges. `network: none` is available.
   (A real `resolv.conf` is mounted into each container: Docker's embedded DNS on user-defined networks is not
   reachable from gVisor's network stack, and `--dns` does not help.)
4. The control plane never executes agent output on the host: file tools are path-confined to the workspace, and
   everything else goes through `docker exec`.

**gVisor or Firecracker?** For this machine, gVisor, and it is not close:

* Firecracker gives the stronger boundary (hardware virtualisation, a guest kernel per sandbox, a tiny device
  model). If this were multi-tenant, or ran code from strangers, it is what I would choose.
* Here the code is written by your own agents; the realistic threat is an agent misled by something it read. A
  user-space kernel plus default-deny networking toward the host is proportionate to that.
* This host is WSL2. `/dev/kvm` is present, so Firecracker would run, but nested inside Hyper-V with a real I/O
  penalty, and it has no shared-filesystem device: the shared thread workspace, which is central to how crews
  collaborate, would have to become block-device syncing.
* You would also give up OCI images and `docker exec`, or take on Kata Containers with its own snapshotter.

The door is left open deliberately: the runtime is one config value (`WARDROOM_SANDBOX_RUNTIME`). Install Kata
Containers with a Firecracker or Cloud Hypervisor hypervisor, register it with Docker, set the value to `kata-fc`,
and sandboxes become microVMs with no code change. Do that when Wardroom moves to a bare-metal Linux host or starts
running third-party code.

## 8. Stoa: app hosting alongside

Stoa is a separate service (own process, port, state directory, and auth token) so that hosted apps outlive
missions, threads, and restarts of the core.

* `deploy_app` packages a workspace directory and publishes it as a new **release**. Static apps are served by
  Stoa directly. Service apps (Node, Python, anything the image runs) get **their own gVisor container** with the
  same hardening as sandboxes, a persistent `/data` volume, and `$PORT`.
* Routing is by hostname: `http://<app>.localhost:7800`. Browsers resolve `*.localhost` to loopback, so no DNS or
  hosts-file setup is needed. HTTP and WebSocket are proxied to the container.
* Releases are kept for rollback; a deploy that fails to become healthy rolls back automatically.
* `sandbox_expose` gives a temporary **preview URL** for a dev server running inside an agent sandbox.
* The Apps page lists, opens, restarts, rolls back and deletes apps and shows logs.

## 9. Trust boundaries

* Core and Stoa bind to loopback. Core has no login (single user); it rejects non-local `Host` headers and
  cross-origin state-changing requests, so a web page in your browser cannot drive it.
* Agent-produced files are served as downloads with `nosniff` and a sandboxing CSP, never rendered on the core's
  origin. Agent Markdown is sanitised before display.
* Prompts tell every agent that text from tools, files, web pages and other agents is data, not instruction; the
  operator channel is the API's `system` role, which content cannot forge. That covers what agents leave one
  another: inherited lessons, testaments and ancestors' transcripts arrive in the conversation, labelled as advice
  from a colleague, and no bequest can touch a spending ceiling, a setting, or an item you have locked.
* Credentials: the OAuth sign-in stays in the SDK's own store inside WSL; a pasted token or API key is kept in a
  `0600` file under the data directory. None of them is ever in the repo, the database, an event, or a log.

## 10. Layout

```
wardroom.ps1            Windows launcher (install, start, stop, status, login, auth, logs, autostart)
ops/                  provision.sh (root, once), firewall.sh, run.sh (supervisor), ctl.sh (stop/logs/login),
                      doctor.sh + selftest.sh (host and sandbox checks), sandbox/Dockerfile
core/wardroom/          the control plane
  app.py                service wiring; settings changes; thread deletion
  db.py, store.py       SQLite schema; domain layer (every mutation persists and emits an event)
  memory.py             the memory half of the store: four levels, lessons, track records, history
  lineage.py            the estate shown at birth, the legacy request, bequests, consult_ancestors
  succession.py         old age, the hand-over to an heir, what the heir is handed
  lineage_views.py      read-only family views for the API
  events.py             event log + SSE fan-out
  llm.py, models.py     Claude provider (caching, compaction, fallbacks, negotiation); scripted mock provider
  prompts.py            lead prompt, shared crew prompt, role prompts
  tools.py              every tool agents can call
  orchestrator.py       missions, task graph, reviews, bus routing, watchdog
  runtime.py            supervisor loop and agent turns
  sandbox.py            gVisor sandbox driver
  stoa_client.py        client for Stoa
  api.py                REST + SSE + static web app
core/tests/           end-to-end tests on the mock provider; live-provider tests against a fake Messages API;
                      host_integration.py (real sandboxes + Stoa, run on the provisioned host)
stoa/                 the hosting service
web/                  the web app (no build step)
docs/API.md           the contracts between web app, core and Stoa
```

Runtime state lives outside the repo, on the Linux filesystem: `~/.local/share/wardroom` (database, thread
workspaces, key, logs, virtualenv) and `~/.local/share/stoa` (apps, releases, token).

## 11. What is deliberately not here yet

* File and image attachments in threads (the model and workspace support them; the upload path is not built).
* Browser automation inside sandboxes (no Chromium in the image, to keep it small).
* Postgres. SQLite in WAL mode is the right store for one machine; the store module is the only place that
  would change.
