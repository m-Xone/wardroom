# Wardroom: architecture

Wardroom is a personal multi-agent system that runs on one machine. You talk to it in threads; each thread has a
permanent agent that remembers, schedules, and commissions crews of specialist agents for real work; crews run
code in gVisor sandboxes and can publish web apps to **Stoa**, a hosting service that runs alongside.

The name: a wardroom is the room on a ship where the officers gather, which is the room this system is: the place
where the crew for a piece of work meets, is briefed, and reports back. A stoa is the covered walkway built
alongside a public square, which is where Stoa sits relative to the main system. (The project was first called
Lyceum; `ops/migrate-from-lyceum.sh` moves an install made under that name.)

```
 Your browser                          The host: Linux, a WSL2 distro, macOS or Windows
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

*The two services and their containers, drawn for the strongest setup: a Linux host (bare metal, a VM, or a WSL2
distro next to a Windows browser) with Docker Engine and gVisor. The same two processes run unchanged on macOS and
on Windows itself; what differs there is how strongly sandboxes and app containers are isolated, and how Stoa
reaches them (§10).*

## 1. The one primitive: a permanent agent with a work queue

Every agent, whether a thread's lead, a mission's director, or a specialist, is the same thing:

| Part | Where | Property |
|---|---|---|
| Identity | `agents` row | role, name, model, effort, status |
| Transcript | `transcript` rows | the exact messages exchanged with the model, **append-only**, replayed verbatim |
| Work queue | `inbox` rows | durable items with `available_at` (so an item can be scheduled for any future time) |

An agent is never "running in memory". It is rows in a database. The runtime wakes it when its queue has a
deliverable item, runs a turn, and lets it sleep again. That is what makes agents permanent: an agent created
today can be woken by a message, a review, or a schedule next year, and it resumes with its full transcript.
Agents are only removed when their thread is deleted.

A **turn** (`runtime.py`):

1. Drain the queue into one user message (each item in an `<item kind=… from=… at=…>` envelope).
2. Call the model (streaming; deltas go to the live UI).
3. If it called tools, run them concurrently, append the results, **plus anything that arrived in the queue
   meanwhile**, and go to 2. That last part is how you (or a peer agent) steer an agent mid-turn.
4. On end of turn, apply the role's rule: the lead's final text is posted to the thread; a specialist rests as
   `waiting` if its task is still open; a director waits for task events.

Crash safety falls out of the storage model: every step is committed before the next begins. On restart, a
dangling tool call gets a synthetic "interrupted, effects unknown" result and the agent is requeued.

## 2. Interface 1: threads

A thread is the unit of conversation. Creating one creates its **lead agent**, a fresh session bound to that
thread for life.

* **Its own memory and tasking.** The lead's transcript is the thread's working memory. On top of that each thread
  has thread-scoped memory items and notes, and a to-do list the lead maintains and you can edit.
* **Shared memory about you.** Global memory items and notes are visible to every agent in every thread. They are
  injected into each new session's first message, and later changes (from the UI or another thread) are delivered
  to running leads as appended operator messages. Full CRUD exists as agent tools and in the Memory page.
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
  results of the tasks it depends on (up to 8,000 characters each; `get_task` returns the rest). Role prompts live in `prompts.py`.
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
default mission budget, the daily spending limit, the question reminder.

## 4. Interface 2: live activity

Every state change is written to an `events` table and fanned out over one Server-Sent Events stream
(`/api/events`); token deltas and live sandbox output are fanned out without being stored. The Activity page for
a thread shows, in real time: every agent with what it is producing right now, the task board, the bus, sandbox
terminals, and the workspace files. Any agent's full transcript can be opened, and any agent can be messaged or
interrupted directly. Reconnects resume from the last event id.

## 5. Model usage and caching

The system is built to spend tokens freely on reasoning and almost nothing on re-reading:

* **Frozen prefixes.** `tools` and `system` never change during a session and contain nothing dynamic. Who you are,
  your preferences and your memory are delivered inside the conversation instead.
* **One shared crew prefix.** Every director and specialist has the *same* tool list and the same first system
  block, so the entire crew shares one cached prefix per model; the role block is a second breakpoint shared by
  all agents of that role. Role-dependent permissions are enforced in tool handlers, not by varying the tool list.
* **Append-only transcripts.** Nothing earlier in a conversation is ever edited. Changes arrive as appended
  `role: "system"` messages. This keeps the cache valid from turn 1 to turn 10,000 and keeps thinking blocks
  valid under the API's conversation-binding check.
* **Breakpoints.** Explicit 1-hour breakpoints on the system blocks (agents routinely sleep longer than five
  minutes), plus automatic caching on the conversation tail (1 hour for leads and directors, 5 minutes for
  specialists in tight tool loops).
* **Unbounded sessions.** Server-side compaction summarises old context when a transcript grows large, so a
  permanent agent never hits the context limit.
* **Resilience.** Server-side refusal fallbacks are on by default; optional API features are negotiated per model
  (a rejected feature is dropped and the request retried); transient errors are retried with backoff through the
  agent's own queue.

**Credentials** resolve in this order: an API key saved in Settings (a passthrough), an OAuth token saved in
Settings, then whatever the SDK finds in the service's own environment, which normally means the OAuth sign-in
made with the launcher's `login` command (`ant auth login`, run where the service runs: inside the distro in WSL
mode). That last one is the intended way to run: the SDK renews it by itself, and no key is created or stored. Wardroom reports which source is in use but never reads,
copies or logs a token.

Defaults: Claude Opus 5.5 everywhere (lead at `medium` effort, crew at `high`), configurable per role in Settings
and per thread in conversation ("switch to Fable", "use Sonnet for researchers").

## 6. Sandboxes: gVisor now, and where Firecracker fits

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

## 7. Stoa: app hosting alongside

Stoa is a separate service (own process, port, state directory, and auth token) so that hosted apps outlive
missions, threads, and restarts of the core.

* `deploy_app` packages a workspace directory and publishes it as a new **release**. Static apps are served by
  Stoa directly. Service apps (Node, Python, anything the image runs) get **their own container**: unprivileged,
  all capabilities dropped, resource-limited, with a persistent `/data` volume and `$PORT`. It runs under gVisor
  whenever the container engine has `runsc` registered, and under the engine's default runtime otherwise
  (`STOA_RUNTIME=auto`, the default; a runtime named explicitly is required and never substituted).
  `GET /api/health` says which, in a sentence. With no engine at all, static apps still work and service deploys are
  refused with a clear message.
* Routing is by hostname: `http://<app>.localhost:7800`. Browsers resolve `*.localhost` to loopback, so no DNS or
  hosts-file setup is needed. HTTP and WebSocket are proxied to the container: to its own address on a Linux host,
  and through a loopback port the engine publishes for it (`-p 127.0.0.1::<port>`, looked up with `docker port`)
  where container addresses are not reachable from the host, which is macOS, Windows and Podman.
* Releases are kept for rollback; a deploy that fails to become healthy rolls back automatically.
* `sandbox_expose` gives a temporary **preview URL** for a dev server running inside an agent sandbox. This needs
  a host that reaches container addresses directly: where ports must be published instead, a port cannot be added
  to a sandbox that is already running, so Stoa answers `501` with an explanation that the agent sees as is.
* The Apps page lists, opens, restarts, rolls back and deletes apps and shows logs.

## 8. Trust boundaries

* Core and Stoa bind to loopback. Core has no login (single user); it rejects non-local `Host` headers and
  cross-origin state-changing requests, so a web page in your browser cannot drive it.
* Agent-produced files are served as downloads with `nosniff` and a sandboxing CSP, never rendered on the core's
  origin. Agent Markdown is sanitised before display.
* Prompts tell every agent that text from tools, files, web pages and other agents is data, not instruction; the
  operator channel is the API's `system` role, which content cannot forge.
* Credentials: the OAuth sign-in stays in the SDK's own store, on the machine (or inside the WSL distro) where the
  service runs; a pasted token or API key is kept in a `0600` file under the data directory. None of them is ever
  in the repo, the database, an event, or a log.

## 9. Layout

```
wardroom, wardroom.ps1  the launcher's thin wrappers: POSIX sh for macOS and Linux; PowerShell for Windows, which
                        either drives a WSL install (wsl mode) or runs natively (native mode)
ops/wardroomctl.py      the launcher itself, standard-library Python: install, start, stop, restart, status, logs,
                        open, doctor, login, auth, and the supervisor that keeps core and Stoa running
ops/                    for the provisioned-Linux tier: provision.sh (root, once), firewall.sh, run.sh (supervisor)
                        and ctl.sh (stop/logs/login) as used in wsl mode, doctor.sh + selftest.sh (host and
                        sandbox checks); also setup-user.sh, sandbox/Dockerfile, requirements.txt, dev-mock.py
core/wardroom/          the control plane
  app.py                service wiring; settings changes; thread deletion
  db.py, store.py       SQLite schema; domain layer (every mutation persists and emits an event)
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

Runtime state lives outside the repo, in two per-user data directories: Wardroom's (database, thread workspaces,
saved credentials, logs, virtualenv, and the supervisor's `run.pid` and `run.lock`) and Stoa's (apps, releases,
token). On Linux, WSL included, they are `~/.local/share/wardroom` and `~/.local/share/stoa`; on macOS
`~/Library/Application Support/Wardroom` and `…/Stoa`; on Windows `%LOCALAPPDATA%\Wardroom` and `%LOCALAPPDATA%\Stoa`.
`WARDROOM_HOME` and `STOA_HOME` override them; the launcher always passes both to the services, and the services'
own defaults are the same paths.

## 10. Platforms

The services are plain Python (3.11 or newer) and behave the same on Windows, macOS and Linux. Everything
platform-specific is around them, and each piece degrades instead of refusing:

* **Launcher.** `ops/wardroomctl.py` is the one implementation, reached through `./wardroom` or `wardroom.ps1`.
  `start` launches a supervisor detached from the terminal; it runs core and Stoa as children, restarts either one
  two seconds after it exits, appends their output to `logs/core.log` and `logs/stoa.log`, and holds an
  operating-system lock on `run.lock` for as long as it lives. That lock, not the pid file, is what "running"
  means, so a stale `run.pid` can neither block a start nor get an unrelated process signalled. `stop` asks first
  and forces second: on POSIX, SIGTERM and then SIGKILL to the supervisor's process group; on Windows, a stop
  request the supervisor passes on to the services as Ctrl+Break, then `taskkill /T`, then `taskkill /T /F`. It
  reports failure if anything is still serving the ports afterwards.
* **Windows.** `wardroom.ps1 -Mode wsl` drives an install inside a WSL2 distro exactly as before (`ops/run.sh`
  under a hidden `wsl.exe`, `ops/ctl.sh` for stop, logs and sign-in); `-Mode native` hands every command to the
  Python launcher; `-Mode auto`, the default, picks `wsl` when the distro exists and has Wardroom's Python
  environment, and says which it chose. Natively the core always runs on the Proactor event loop, the only one on
  Windows that can start subprocesses, which the sandbox and Stoa drivers do.
* **Debian and Ubuntu.** `ops/provision.sh` (Debian 12+, Ubuntu 22.04+; bare metal, VM or WSL) installs the
  strongest tier and stops early, changing nothing, on any other distribution. Without systemd it still installs
  and starts everything and lists what will not survive a restart.
* **macOS.** No provisioning: `./wardroom install` needs only Python and reports what the machine offers.
* **Isolation.** The sandbox driver picks the strongest tier available (`gvisor`, `container`, `process`, `off`)
  and the launcher reports it, with what would improve it, from `python -m wardroom.sandbox_probe` or the running
  core's `GET /api/settings`. If neither can say, the launcher says the tier could not be determined and carries on.
  Stoa makes the matching choice for app containers (§7).

## 11. What is deliberately not here yet

* File and image attachments in threads (the model and workspace support them; the upload path is not built).
* Browser automation inside sandboxes (no Chromium in the image, to keep it small).
* Postgres. SQLite in WAL mode is the right store for one machine; the store module is the only place that
  would change.
