# Wardroom: architecture

Wardroom is a personal multi-agent system that runs on one machine. You talk to it in threads; each thread has a
permanent agent that remembers, schedules, and commissions crews of specialist agents for real work; crews run
code in sandboxes (gVisor containers where the machine has them, see §7) and can publish web apps to **Stoa**, a
hosting service that runs alongside.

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
       └───────────────►│  │ gVisor | container | bwrap │   │ static apps, service apps under │ │
          :7800         │  │ net: firewall or egress proxy│   │ gVisor, reverse proxy, previews │ │
                        │  └────────────────────────────┘   └─────────────────────────────────┘ │
                        └───────────────────────────────────────────────────────────────────────┘
```

*The two services and their containers, drawn for the strongest setup: a Linux host (bare metal, a VM, or a WSL2
distro next to a Windows browser) with Docker Engine and gVisor. The same two processes run unchanged on macOS and
on Windows itself; what differs there is how strongly sandboxes and app containers are isolated, and how Stoa
reaches them (§11).*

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
   `waiting` if the task it holds is still open; a director waits for task events. Then the agent's age is checked (§4).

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

There are three ways work gets done, and the lead picks the smallest that will do it well. Conversation and a
couple of quick calls it does itself. Anything else it hands over with `submit_work_order`, which writes a mission
to the **work queue** in one of two modes:

```
 crew (default)                                                    solo
 work order ─► mission (queued) ─► Director ─► plans a task graph  work order ─► mission (queued)
      ▲                                              │                  ▲              │ dispatched: running at once,
      │                 ready tasks ◄── dependencies done               │              │ no director
 lead relays                 │                                     lead relays    one task ("solo"), one specialist
 the report      a specialist per task: fresh, or the one who      the report          │
      │          did the earlier work (assign_to)                       │         optional reviews, as in a crew
 mission_report              │                                     mission_report      │
 in lead's queue        complete_task ─► reviews ─► approve |      in lead's queue ◄── complete_task: its result is
      ▲                      │           revise (same reviewers                         the report (failed: the
      │                      ▼           look again) | reject                           mission fails)
 Inspector accepts ◄── Director: complete_mission
 (or sends it back, at most twice)
```

**Crew missions** (`orchestrator.py` and its parts, §10):

* The **director** is the always-on agent that picks the order up. It sizes the crew to the work: one task for
  something small, dozens across several waves for something hard. `plan_tasks` files a dependency graph;
  everything without unmet dependencies starts immediately, in parallel.
* A task normally gets a **fresh specialist** whose first message contains the mission brief, the task, and the
  results of the tasks it depends on (up to 8,000 characters each; `get_task` returns the rest), after a session
  context that carries what earlier agents of its role chose to pass on (§4).
* **Continuity.** Follow-up work on something an agent already built (a fix, an extension, the next step of the
  same piece) can go to that agent instead of a stranger starting cold: the task names it in `assign_to`, checked
  when the plan is filed (it must exist, be on this mission and have the task's role; review roles are always
  fresh). When the task is ready and the agent is free it is given the task and told only what is new: the task,
  the results it depends on, and that it keeps its context. While the agent still holds another task the new one
  waits, ready and unassigned, taking no place under the agent cap; the scheduler picks it up when the other
  settles. If the agent has been succeeded the task follows the seat to its heir; if it cannot take the task at
  all (it is gone, or stopped on an error) a fresh agent does, and is told it is standing in.
* **One open task per agent.** An agent holds at most one open task (running, or out for review) at a time, and
  `agents.task_id` names it; a finished task stays finished. That is what keeps one task's state from being
  mistaken for another's: an agent can only hand in the task it holds now, a finished task cannot be reopened
  while its agent holds another, and feedback, prompts and failures always land on the task that is open.
* **Review is structural, and it converges.** A task can require approval from `reviewer`, `challenger` and/or
  `fact_checker` agents, and their verdicts gate completion (`reviews.py`). Round one is one fresh reviewer per
  role. `revise` sends the findings back to the author (same session, context intact); when it hands the task in
  again, only the reviewers who objected look again, and each is the same agent as before, shown its own findings
  and the new result and asked whether those findings were addressed. Approvals from earlier rounds stand. `reject`
  means the approach itself is wrong: the task is settled as failed with the rejection attached, the other reviews
  of that attempt are cancelled, and the director is told to re-plan; nothing goes back to the author. After
  `max_review_rounds` attempts with objections outstanding the task is `disputed` (a solo order: done, with its findings marked unresolved),
  and the director decides.
* **Independent acceptance.** The director plans the work and judges it, so it is not the one who declares it
  finished (`acceptance.py`). `complete_mission` is refused while any task is open, unless the director abandons
  them explicitly (they are cancelled, and recorded). The report is then not delivered: the mission stays running
  and a fresh **inspector**, who took no part in the work, is given the brief verbatim, the order's "done when"
  criteria, the proposed report and the task board, and verifies rather than trusts: it opens the artifacts and runs
  what can be run. If it accepts, the mission completes and the report ends with what it found. If not, the
  director is woken with the findings and the mission carries on. At most two inspections are ever started; a
  report handed in after that is delivered as it stands, ending with a section headed "Not independently accepted"
  that quotes the last findings. An inspector that cannot do its job (an error, a refusal, no verdict after being
  prompted) never holds the report back: the mission completes with a note that the check could not be carried out
  and why. While a check is pending the task board is frozen, so that what is checked is what is delivered. The
  `acceptance` limit switches the check off.

**Solo orders** (`solo.py`). The smallest job that leaves the lead's own turn should not pay for a director to plan
one task. A solo mission names a working role; it has no director, is running from the moment it is dispatched
(under the same concurrency limit), and has exactly one task, whose description is the brief and whose specialist
is told it works alone for the lead. A message it addresses to `director` reaches the lead. When the task settles
the mission ends with it: done, with the task's result as the report (preceded by any review findings left
unresolved), or failed, with the reason and the suggestion to resubmit it as a crew mission. There is no acceptance
check. Budgets, holds, cancellation, succession and the timeline work as for a crew; where a director would be told
something, the specialist or the lead is.

**Roles** (`prompts.py`). Each role prompt says what evidence the role produces, what done looks like and what it
must not do.

| kind | roles | |
|---|---|---|
| working | `researcher` (evidence from sources), `analyst` (evidence from computation), `architect` (design, decisions and the plan of approach), `engineer` (running code), `designer` (interfaces, visuals, interaction: the artifact itself), `writer` (documents, copy, naming), `tester` (exercises the assembled result end to end from a clean start; reports, does not fix) | a director gives them tasks; a solo order names one |
| review | `reviewer`, `challenger`, `fact_checker`; `inspector` | the first three are a task's reviewers; the inspector is staffed only by the system, for acceptance |
| system | `lead`, `director` | one per thread; one per crew mission |

`planner` and `creator` are retired from the roster (the architect plans; the designer and the writer create). A
plan or a solo order that names one is refused with its replacement, but agents that already hold these roles in an
existing database keep their prompts, their lineage and their work.

**Who may do what.** Every crew agent is shown the same tool list (§6); what its role may do with it is one table in
`tools.py`, checked where the tool runs. A refused call says which roles may, and what to do instead.

| capability | tools | who has it on a crew |
|---|---|---|
| write | `fs_write`, `fs_edit` | director, every working role |
| exec | `sandbox_exec`, `sandbox_list` | everyone |
| manage sandboxes | `sandbox_create`, `sandbox_destroy`, `sandbox_expose` | director, engineer, designer, tester, analyst |
| deploy | `deploy_app` | director, engineer, designer |

Review roles and the inspector are read-and-run only, and not by convention: the commands of each always run in a
sandbox that is its own, named `review-<agent id>`, in which the thread workspace is mounted read-only and `/scratch`
is the only place to write (§7.1). They cannot choose another sandbox, and the working roles cannot use, replace or
destroy one of these.
A role that may not manage sandboxes runs in `main` or in one that already exists. A retired role has the rights of
the role that replaced it (planner: architect; creator: designer). The lead is not a crew agent and keeps its own
list unrestricted.

**Common to both.**

* **Agents talk to each other** over the thread **bus**: `send_message` to `director`, `lead`, `all`,
  `role:<role>` or a named agent lands in the recipient's work queue and wakes it (broadcasts are delivered
  without waking). A director that needs a decision from you messages `lead`, who asks you. In a solo order there
  is no director: a message addressed to one goes to the lead, and the sender is told so.
* **Questions to you are first-class.** The lead asks with `ask_user`: the question is posted in the thread with
  up to six one-click options and always a free-text box, and it stays open until you answer, by clicking, by
  using the box, or by typing a reply in the conversation (which closes whatever is open; the lead is told and
  asks again if that was not an answer). The answer reaches the lead as a message from you. A question is tied
  to the missions whose crews are waiting on it (named by the lead, or inferred from a crew question it has not
  answered), and those missions wait for exactly as long as it is open. If `question_reminder_minutes` is set,
  the lead reminds you once of a question that has sat unanswered that long.
* The **task queue is shared state** (`list_tasks`, `get_task`), as is the thread **workspace**, a directory every
  agent in the thread can read, the working roles can write, and that is mounted into every sandbox (read-only
  in the one the review roles run in).
* A **watchdog** keeps missions from stalling silently, without ever closing one for being quiet. A mission that
  has had no active agent for two minutes is sorted into a **hold**, recorded on the mission and shown in the UI:
  * `waiting`: the lead has a question open to you on the mission's behalf, or a crew member asked the lead
    something and has had no reply. It is left alone for as long as it takes; in the second case the lead gets
    one reminder after half an hour.
  * `paused`: you stopped an agent that still owns open work. Your stop stands until you message it.
  * `error`: an agent that owns open work stopped on an error. A specialist the API will not run hands its task
    back to the director as failed (in a solo order that fails the mission, and the lead is told); an inspector the
    API will not run has its check written off and the report delivered with a note; if the director itself cannot
    run, the lead is told once.
  * `stalled`: none of the above. Idle assignees are prompted, then the director (three prompts each, counted
    again from zero whenever the task board or the conversation changes); if that changes nothing the mission is
    parked and the lead is told once. A solo order has no director to prompt: after its specialist, the lead is
    told. A mission whose inspector does not answer its prompts is never parked as stalled: the report is delivered
    with a note that it was not checked. Before prompting anyone the watchdog staffs whatever task is ready and
    unstaffed, so a task that missed its moment (the agent it was meant for was busy) cannot strand a mission.

  Nothing is cancelled by a hold, and every hold except `budget` lifts by itself the moment any agent on the
  mission is working again.
* **Spending ceilings** are the user's control, in dollars estimated at list prices. Each mission carries a
  budget (the default is a setting, captured when the work order is filed): the director (in a solo order, the
  specialist) is told the budget at kick-off and again at 80%, and at 100% the mission goes on a `budget` hold.
  Its agents make no further model calls, nothing new is staffed, queued work stays queued, and the lead tells
  you. Raising the budget (the pause
  notice in the thread, mission control, or `POST /missions/{id}/budget`) resumes it exactly where it stopped. A
  daily ceiling does the same for every agent in the system, the leads included, until local midnight or until
  you raise it. No agent has a tool that reaches either ceiling, so nothing an agent reads can lift one. The
  ceilings are checked before each model call, so the overshoot is at most the calls already in flight.

Limits (`Settings`): concurrent agents overall, agents per mission, concurrent missions, review rounds, whether
missions are independently accepted, the default mission budget, the daily spending limit, the question reminder,
the limits of long sessions (§6), and the lineage limits of §4 (lifespan, estate size, legacy reflection).

### Goals: several crews at once

A goal (`goals.py`) is for what one crew cannot carry. One thread coordinates it. Its lead divides it into parts with
`goal_plan`, each a mission with a crew of its own, and says which parts need which. A part starts by itself when everything
it needs is done, and its crew is given those results and the whole goal's brief. It runs in a thread opened for it, in the
coordinating thread, or in an existing thread whose lead accepts it, so the threads of several people can work on one goal.

Parts run on work requests (§10, Crews work together), so nothing is spent outside the usual budgets and limits. On top of
those a goal has a budget of its own for all of its missions together. It is counted on the goal at every model call, so that
neither a retry nor a deleted thread gives any of it back; at the budget every crew on the goal pauses, and only the user can
raise it. A part that is declined, fails or is called off is blocked until the coordinating lead gives it another try or drops it. When every part
is done, that lead checks that they fit together before it closes the goal. The user can ask to see the plan before anything
starts, and can call a goal off. A goal has at most 24 parts, and a thread doing a part cannot start a goal of its own.

### Work that takes days

* **Outages** (runtime.py). Failing to reach the model never fails a task. After a few failures with no success
  by anybody with the same credential, all agents that use it pause and one of them probes until the API is back; then they resume. Only an agent that
  keeps failing while others succeed gives up its task.
* **A plan that can be repaired.** `replaces` puts a new task in the place of a failed one; `update_task` changes
  dependencies before work starts. A change to a running task's instructions reaches its assignee, who has to confirm
  the revision to hand in. One quiet assignee is prompted, then reported, however busy the rest are.
* **Jobs** (jobs.py). A background command is a durable row: it keeps its sandbox, and wakes its owner when it ends or
  overruns. Crew agents may set one-off wake-ups.
* **Working copies** (workspaces.py, merge.py, safefs.py). A planned task is done in a copy under
  `.wardroom/work`, reviewed as a pinned copy under `.wardroom/reviews`, and merged three-way when done. Conflicts go
  back to the author. Each landing is a version, stored outside the workspace; over a limit per thread (`workspace_history_mb`, 5 GB)
  the oldest are deleted, never the latest. The host runs no version-control program
  on files agents can write, and reaches them without following links.
* **Workstreams** (workstreams.py). A task that is a mission: own director, crew, optional cap, and an inspector, so
  each is a milestone. Nested at most twice. What it spends counts against the missions above it.
* **Checks** (checks.py). Commands given with a task or mission, run by the system on a copy of what is
  handed in, in a read-only sandbox made for that run and removed after it. A check that cannot be run is reported as not run, never as passed.

## 4. Memory, lineage and succession

**Decisions** (decisions.py) are a register of their own, per thread: choices, interfaces and constraints, in force
across missions until superseded, shown to every new agent and announced to those at work. People see them in the
thread's side panel and can withdraw one, which agents then cannot look up again, or put it back. **Recall** (recall.py)
finds passages in transcripts, commands and their output included, and reads on from there (§6, Long sessions).

Agents do not live forever, and most live briefly: a specialist exists for one task, or for a few on the same
piece of work. What outlives them is what they choose to write down for whoever comes next. The design goal is
that agents get *good at choosing*: the estate is small, every lesson carries a track record, and what successors
do not find useful disappears.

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
  failed; for a reviewer, the task it reviewed is done or failed, whatever number of rounds it looked at and
  whatever its verdicts were; for a director and for each inspector that gave a verdict, the mission is delivered
  or fails) it is asked to reflect, and answers with `bequeath`: `keep`, `revise` or `drop` what it was given, and `add` at most three lessons
  of its own (title up to 100 characters, content up to 700), each at the narrowest scope that fits. It is asked once
  for each piece of work: a task that is reopened and settles again earns no second request, an agent that goes on
  to settle another task is asked again, and an agent with more work already queued for it is asked when that
  settles (or when it turns out the work will never reach it). Additions are budgeted: three for each request an
  agent has received (legacy or hand-over), three for one that was never asked; further additions are refused one
  by one, while its verdicts in the same call still count. Cancelled work and agents stopped on an error are not
  asked. The turn this takes is capped at six model calls.
* **Selection pressure.** Each verdict updates the lesson's track record (one verdict per agent per lesson, and an
  author cannot endorse its own). A lesson dropped more often than kept is retired. The estate is capped: adding
  to a full bucket retires its lowest-ranked lesson that you have not locked or pinned. Retired lessons are kept
  and you can restore them. The prompts teach what earns a place: something a capable successor would have got
  wrong without it, with the case that taught it; not good practice in general, not a summary of the work.
* **Asking the ancestors.** `consult_ancestors` searches the transcripts of an agent's parent chain (up to eight
  generations) and returns the passages that fit a question best, with each ancestor's testament. Results
  are labelled as data from earlier agents. It is the same search as `recall` (§6).

### Old age and succession

A long session is summarised and goes on (§6). Each time some detail is lost, and a summary of summaries is worse than a
handover the agent writes itself with a clear head. So succession comes after several summaries, not at a size.

* An agent whose session has been summarised `compactions_before_handover` times (default 3) and that still has work ahead of
  it (a lead; the director of a running mission; a specialist whose task is running or in review; never a review role or an
  inspector) becomes an **elder** and is asked to hand over. A summary written early, while the agent was at rest, counts for
  the share of a full session it covered. This is checked between the model calls of a turn as well as at its end. You can ask any such
  agent to retire at once (`POST /agents/{id}/retire`). If the API gives no summary three times in a row, the agent is asked too.
* `lifespan_tokens` asks at a prompt size as well, for those who set it (0, the default, does not). It was 120,000 before
  sessions were summarised at a size you choose; an install that had changed it keeps its value, and one that had set it to 0 is not handed over after summaries either. An agent is not asked on
  account of size until its prompt has at least doubled since its first request, so a value below a seat's starting size cannot
  cause a succession on every turn. An heir starts with no summaries, so the count cannot either.
* Judges are not succeeded, because their verdict is their own. Their sessions are summarised like any other, and they are told
  to save their findings shortly before.
* The elder answers with `bequeath` plus a **testament** of at least 200 characters: what the seat is doing and
  for whom, what is decided, what is open, commitments made, traps, where things are.
* The **succession** is one transaction. An heir is created in the same seat (thread, role, mission, task, model,
  effort) and named after it ("Lead II", "Engineer 4 III"). The elder becomes `retired`. Everything that named
  the elder is re-pointed at the heir: the thread's lead, the mission's director, the assignee of its tasks,
  schedules, and every undelivered item in its queue; follow-up tasks queued for the elder go to the heir when
  their turn comes. The heir is handed an `inheritance`: the testament, then the seat's
  state rebuilt from the database (for a lead, the last 30 messages, open questions, open missions and the to-do
  list; for a director, the work order, task board and budget; for a specialist, its assignment and where the task
  stands). The thread shows a notice that the seat changed hands.
* **Retirement is final.** A retired agent is never woken, cannot use tools for what is left of its last turn, and
  no code path moves it to another status. Anything still sent to it follows `heir_id` to whoever holds the seat.
* An elder that ends two further turns without handing over is succeeded by the system with no testament; the
  heir is told so and works from the rebuilt state. An elder whose work settles first simply leaves its legacy.

Limits: `compactions_before_handover` (default 3; 0 = never), `lifespan_tokens` (default 0 = off), `estate_size` (default 12),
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
  all agents of that role. Role-dependent permissions are enforced where the tool runs (one capability table, §3), not by varying the tool
  list.
* **Append-only transcripts.** Nothing earlier in a conversation is ever edited. Changes arrive as appended
  `role: "system"` messages. This keeps the cache valid from turn 1 to turn 10,000 and keeps thinking blocks
  valid under the API's conversation-binding check.
* **Breakpoints.** Explicit 1-hour breakpoints on the system blocks (agents routinely sleep longer than five
  minutes), plus automatic caching on the conversation tail (1 hour for leads and directors, 5 minutes for
  specialists in tight tool loops).
* **Long sessions** are summarised at a size you set, and searched afterwards: see below.
* **Resilience.** Server-side refusal fallbacks are on by default; optional API features are negotiated per model
  (a rejected feature is dropped and the request retried; for everybody only if the endpoint says that it does not know it, otherwise for that one session); transient errors are retried with backoff through the
  agent's own queue.

### Long sessions (`compaction.py`)

When a session has grown to `compact_at_tokens` (default 900,000), Wardroom asks the API for a summary of all but the latest part, which
is at most `keep_recent_tokens` (default 40,000), and less where that lets the summary be made from the prompt cache, with the on-demand compaction of the Messages API (beta `compact-2026-09-04`).

* **What is stored.** The transcript stays append-only and complete. The summary is one more row, with the role `compaction`,
  that says up to which row it reads. What the model is sent is derived from the rows: the latest summary, exactly as the API
  signed it, then every row after what it covers. The same rows give the same messages on every call. The row is written in one
  step once the summary is there, so a crash before that leaves the session as it was. An older Wardroom would send such a row
  as it stands, so the database version was raised (9).
* **Where the cut is.** The kept part begins with an answer of the model, so what is summarised is exactly what the request for
  that answer held. That is one of the cuts for which the API accepts the thinking in the kept part as unchanged. It
  never parts a tool call from its result, and the prompt cache has had an entry that ends there. An entry lives for an hour (five
  minutes for specialists) from the start of the latest request that used it, and the documentation does not plainly say that
  reading a longer entry renews the shorter ones in it. So it is assumed not to: where the cut that keeps the most would have to be written anew,
  a later one is taken whose entry is still alive, and less stays word for word. For a lead that is spoken to every forty minutes
  that is its last two answers.
* **How large.** The limit is lowered where the model's window (`models.py`) would not have room for one more answer (64,000
  tokens) and what its tool calls bring back (36,000). With a window of a million that is 900,000, the highest that can be set.
  The size is what the API counted for the latest request, plus an estimate of what was added since. If the API says all the same
  that a session does not fit, which a gateway to a smaller model may, it is summarised there and then.
* **What it says.** Wardroom gives its own instructions: who the work is for, what is decided and why, what is open, promises,
  traps, and where things are. What an agent read in a page, a file or the output of a command must not become an
  instruction by being summarised, so the instructions say to keep it apart and marked, and the agent is told again after the summary.
  After it, the agent is also given its session context anew (your preferences, the memory, decisions in force), as it is by then.
* **What it costs.** It is a model call like any other: under the same spending limits, in the same accounts, and paid for even if no
  summary comes of it. It is asked for again when the session has grown a little more, then twice as much more. If the API is
  overloaded or limits the rate, the agent goes on working and asks again after five minutes, then ten, up to an hour; it only waits
  for the summary when the session does not fit any more.
* **At rest.** While a session is in the prompt cache, a step costs little however large it is: $0.18 to read 900,000 tokens
  with Opus 5.5. Once the cache has run out, waking the agent writes all of it anew: $7.20. So an agent at rest with work
  ahead is summarised 50 to 58 minutes after its last call (3 to 4.5 for specialists, whose cache lives for five minutes), if its session has at least `rest_compact_at_tokens` (default 400,000; 0 = never) and on average that is cheaper.
  Reckoned with an even chance of being woken later, a summary of 8,000 tokens and 70,000 left afterwards (some 20,000 it starts
  with, the summary, what is kept), that is so from about 116,000 tokens with Opus 5.5 and Sonnet 5.5, 113,000 with Fable 5.2 and
  101,000 with Haiku 5.5. The default is far above that because a summary loses detail. It is not done for an agent
  whose work is over, whose thread is archived, that is held by a spending limit, or that will be woken before the cache runs out anyway.
  A session whose cut is no longer in the cache is left as it is, since writing it there first costs more than is saved. At most three run at a
  time, in places that no agent needs, and one is called off when its agent is woken. What such a call has cost by then
  is not known and not counted, as with any call that is interrupted; if the answer is there at that moment, it is counted and kept. Looking for candidates opens nothing that is encrypted, so it
  keeps no keys in memory.
* **Whose key.** On a shared install a summary is written with the credential of the thread's owner, as every call for the thread is,
  and is recorded as paid by them. If their key is refused, used up, or may not go where calls go now, the work waits and they are told;
  that is no failed summary. At rest nothing is summarised while their key waits to be tried again, or the API is down for it. What the API
  turned down is remembered for each credential, and within that for each session. The prompt cache belongs to an account, so an answer is stored with
  a mark of the cache it is in (model, effort, account, and where calls go; no secret), and one with another mark counts as not cached: after a
  thread changed hands, or a key was saved, removed or replaced.
* **Another account.** The documentation says that thinking which another account may not read is left out without an error. About
  a signed summary of another account it says nothing. If the API does not take one, its text is sent instead, and the next summary is
  signed for the account that has the thread now.
* **Elsewhere.** An endpoint that rejects the beta or the parameter, or ignores it, is used the way it was before: the API summarises
  by itself at its own threshold (`compact-2026-01-12`), and Wardroom counts that. A signed summary goes to such an endpoint as text.
  It is said to be no message of the user's, and cannot end or imitate one. The thinking from before it no longer matches then; the API drops it, or Wardroom does where the API was not told to.

**Finding things again.** `recall` (one's own history, or that of everyone on the mission) and `consult_ancestors` share one search
(`recall.py`): ranked full-text search with stems, phrases in quotation marks, and filters by agent, kind (written, commands, output, received,
summaries), time and file name. Passages of output are indexed with the command they came from. Each hit has its place in the
transcript, and `read_from` reads on from there. The index is SQLite FTS5 in memory only, on every install, built when a history is
first searched and bounded in size (48 million characters in all, the latest 24 million of one agent). It is dropped when the
thread is deleted, when the keys of its namespace leave memory, are replaced or are destroyed, and when somebody's private data is cleared away, so nothing encrypted reaches the disk in clear text through
it. A search looks for at most 24 words, and gives other work a turn every 20 milliseconds. Without FTS5 the same ranking is worked out in Python, more slowly.

**Credentials** resolve in this order: an API key saved in Settings (a passthrough), an OAuth token saved in
Settings, then whatever the SDK finds in the service's own environment, which normally means the OAuth sign-in
made with the launcher's `login` command (`ant auth login`, run where the service runs: inside the distro in WSL
mode). That last one is the intended way to run: the SDK renews it by itself, and no key is created or stored. Wardroom reports which source is in use but never reads,
copies or logs a token.

**A person's own API key** (`own_keys.py`; shared installs only) is used instead for the threads they own. An administrator can rule
that the organization's credential is used for nobody.

* **Whose it is** is asked for each call, and everything that can go wrong is kept apart by it: outages and what counts as others succeeding
  (`Runtime.outages`, `last_ok`), clients and the features that were turned down (`LiveProvider._own`, at most 32 people at a time). The prompt cache
  belongs to the account, so a thread that changes hands builds a new one. `usage_daily.paid_by` keeps whose it was.
* **A key that does not work holds the work**, like a spending limit (`spending_hold`), instead of failing it. Only a 401 says that
  of a key. It is tried again by one agent, after a minute at first and then each hour, as an endpoint may refuse everybody for a while; one that is used
  up each hour. A 403 is about the request, whose model anybody in the thread may have chosen, so it is that agent's alone. Its work is given up only if other
  calls with the key get through meanwhile; otherwise it goes on trying, and the thread says so. No agent falls back to the organization's credential, which would be somebody else's money.
* **Where it is.** Encrypted under its owner's private namespace in `own_keys`, of which `viewer.py` shows nobody anything, themselves included. It is
  decrypted for a call and handed on in `LLMRequest.credential`, which does not print it. It is never put into the environment. What an
  endpoint says about a failed call is not repeated, because everybody in the thread can read it: only its status and type are.
* **Where it goes.** An administrator chooses the endpoint, and could otherwise collect everybody's keys with an address of their own. So a key is kept
  with where it was to go (`Endpoint.destination`: the base URL, and proxies and certificates from Settings or the service's own environment), the provider compares that before
  every request, and its owner has to agree to a change. Redirects are not followed. Proxies that only the operating system knows of are not seen.
* **When it is gone.** What is deleted is written over in the database, and its log is cleared, at the latest once nobody is reading (`OwnKeys.tidy`).
  A call that is under way makes no further request with it. Decrypting the database removes all of them.

**A custom endpoint and environment** can be set in Settings, with no restart (`endpoint.py`; API §1.6): a base URL
for the model API (a gateway, another deployment), the name each catalogue model is sent under, and named
environment variables for the wardroom-core process (a credential variable, a proxy, a CA bundle, extra request
headers). For every name there are three layers, highest first: what is set in Settings; the `env` of Claude Code's
own settings file, if the user has turned that on (it is off by default, read in place, never copied, and not opened
at all until the user turns it on or asks to see what is in it); what the process was started with. The winning
value of each variable is put into the process's own environment, where the SDK reads it, and the value the process
had before is remembered in memory and put back when the override goes. A change is validated in full before
anything is stored and undone if it cannot be put in force; then the provider rebuilds its client (it watches a
version counter, never a value) and agents that had stopped on an error are given another go.

* The credential goes where the base URL points, so the credential's description in Settings names that host, and
  plain `http://` is accepted only for this machine and private addresses.
* A renamed model is renamed on the wire only. Feature negotiation, the prompt cache, prices, what agents and threads
  store and what the UI shows keep the catalogue id; a reply that names a model the catalogue has no price for (the
  override, or whatever a gateway reports) is priced and recorded under the model that was asked for.
* Base URL and model names live in the settings table. Variables live in one `0600` file, `secrets/env.json`, and
  nowhere else; a secret's value is never returned by the API.

Defaults: Claude Opus 5.5 everywhere (lead at `medium` effort, crew at `high`), configurable per role in Settings
and per thread in conversation ("switch to Fable", "use Sonnet for researchers").

## 7. Sandboxes: isolation tiers and the egress policy

Sandboxes belong to a thread. `sandbox_exec` creates the default one, `main`, on first use; additional ones are
created by the roles that may manage sandboxes (§3). A sandbox is where agent code runs, with the thread workspace
at `/workspace`. The review roles and the inspector run elsewhere: each of them has a sandbox `review-<agent id>`, and
each run of the checks a new one. In it the workspace is mounted read-only and `/scratch` is the only writable path
that outlasts a command, so that whoever judges the work can run it but cannot change it, and two judges cannot reach
what the other runs or notes. Whatever asks for a sandbox of such a name gets a read-only one; a writable one found
under it is replaced, never reused. A reviewer's sandbox is removed when it has not been at work for ten minutes and
has no background job to keep; one that is woken again gets a new one. Two things about it vary from machine to
machine, and both are always reported as they are, to you (Settings, `GET /api/settings`) and to the agents (one
line in each session's context): **how it is isolated**, and **what it can reach on the network**.

### 7.1 Isolation tiers

Not every machine can run gVisor, or containers at all. Wardroom uses the strongest tier that works
(`sandbox_detect.py`) and falls back in order:

| Tier (`mode`) | What it is | Needs |
|---|---|---|
| `gvisor` | A long-lived container from the `wardroom-sandbox` image (Ubuntu 24.04, Python 3.12 with uv, Node 24 with pnpm, git, build tools) whose system calls are served by gVisor's user-space kernel (`--runtime=runsc`). A different runtime named in `WARDROOM_SANDBOX_RUNTIME` (a microVM runtime such as `kata-fc`) also counts as this tier and is reported by name | Docker or Podman with that runtime registered |
| `container` | The same container under the engine's default runtime | Docker Engine, Docker Desktop, OrbStack, Colima or Podman |
| `process` | No container. Each command runs in its own [bubblewrap](https://github.com/containers/bubblewrap) sandbox: all namespaces unshared, **no network**, a read-only view of the system directories, an empty `/home` and `/tmp`, and the workspace as the only writable path. Commands use whatever programs the machine itself has | Linux with a working `bwrap` |
| `basic` | Basic protection. No container. Each command runs in the sandbox built into the operating system: **no network**, only the system, the installed programming tools and the workspace can be read, and only the workspace and a folder of the sandbox's own can be written | macOS, turned on by you in Settings. Never chosen by itself, and never on a shared install |
| `off` | Nothing runs. Every sandbox tool returns an error that says so and why; file tools, web tools and everything else still work | nothing |

`WARDROOM_SANDBOX_MODE` is `auto` by default. Setting it to a tier forces that tier, and a forced tier that is not
available means `off` with the reason, never a different tier chosen quietly. **There is no mode that runs agent
code directly on the host**, and no setting that creates one: the backends in `sandbox_backends.py` (container,
process, null) and the one of basic protection (`basic_mac.py`) are the only ways a command is ever started.

`python -m wardroom.sandbox_probe` (from `core/`) prints the tier in force as JSON without starting anything:
which tier, why a stronger one is not in use, and what to install to get it.

What each tier does and does not protect against:

* **`gvisor`**. Agent code never talks to the host kernel; it talks to gVisor. On top of that the container runs
  as an unprivileged user with all capabilities dropped, `no-new-privileges`, and pid, memory and CPU limits. What
  is left: bugs in gVisor itself, and everything the sandbox is given on purpose (the workspace, and the network
  as far as the egress policy allows).
* **`container`**. The same flags without the user-space kernel. On Linux the sandbox shares the machine's
  kernel, so a kernel vulnerability reachable by an unprivileged process is a way out; this is the ordinary
  container boundary, weaker than gVisor, and Settings says so. On macOS and Windows the engine runs containers
  inside its own Linux virtual machine, so an escape lands in that VM (alongside your other containers), not on
  the Mac or PC.
* **`process`**. Namespaces only. The command cannot see your home directory, other processes or any network,
  and cannot write outside the workspace, but it shares the kernel, can read whatever is world-readable under
  `/usr` and `/etc`, and has no memory or CPU limit beyond the per-command timeout. There is no image, so tools
  that are not installed on the machine are not there, and installs from the network are impossible. Background
  jobs are killed when their sandbox is stopped or destroyed, and when the core exits.
* **`basic`**. The rules of the operating system's own sandbox, checked before they are relied on. Weaker than a
  container; what it does not protect against is listed below.
* **`off`**. Nothing to protect, because nothing runs. Agents are told to say that code could not be run rather
  than guess at what it would have done.

In every tier the control plane itself never executes agent output on the host: file tools are path-confined to
the workspace, and commands exist only inside a backend.

The read-only sandbox exists in every tier that can run code. In the container tiers the workspace is mounted with
`:ro` and `/scratch` is an in-memory filesystem (`--tmpfs`, 2 GB, counted against the container's memory); the rest
of the container's own filesystem stays writable, as in any container, and goes with it. In the `process` tier the
workspace is bound with `--ro-bind`, and `/scratch` is a directory of the sandbox's own beside the workspace (never
inside it), removed when the sandbox is destroyed. Background jobs started there log to `/scratch`.

**Basic protection on a Mac** (`basic_mac.py`). Each command runs under `sandbox-exec`, with rules that forbid
everything and then allow the least that ordinary tools need. **Apple does not support this tool.** It is marked as
deprecated, the language of its rules is not documented, and an update of macOS can change what they mean. It is used
all the same because parts of macOS and many programs rest on the same mechanism, and because it is never trusted blindly:

* *The check.* Each time the tier is looked at (at most once a minute while it is in use, never from a stored result) a
  program tries to get out. It runs in a thread made for this beside the real ones, with a workspace, a link and rules made the
  same way. It reads, writes and lists outside the workspace, reads a settings file beside a program, connects to this
  computer, reads the environment of another program and signals it, asks for a system service, opens and makes shared
  memory, changes the link, and moves the workspace away to put a link in its place. A read-only sandbox tries to change the
  workspace, and a program tries to stay behind. All targets are dummies the check makes and removes. The attempts of the
  first program are also made without the sandbox, where they have to succeed. If one succeeds inside, or cannot be made, nothing runs
  and Settings says which one it was. It takes about 0.2 seconds.
* *What can be read.* The system's own programs and libraries, the names at the top of the disk, and the folders of the
  Python that Wardroom runs with, Node, Homebrew's packages, and Apple's command line tools or Xcode. In those folders
  settings files that can hold a password (`pip.conf`, `npmrc`, `.netrc`, `.pypirc` and a few more) are left out; a password
  in a file with another name would be readable. Anything else looks as if it did not exist. Facts about the machine (its
  model, its name, the macOS version) can be read too.
* *Limits*, kept by a guard outside the sandbox (`basic_mac_guard.py`): the time, 256 processes, and 8 GB of memory or
  half of what the Mac has, for all processes of a command together. The guard looks ten times a second, so a command can be
  over a limit for a moment. macOS counts processes for the whole account, so a command can start no more once the
  account has 1,024 more than when it began, whoever started them. That is room for four commands at their limit side by side;
  with more than that, one may fail with "Resource temporarily unavailable". Two kinds of memory are not counted: files that a program maps, and memory that several
  processes share once the one that filled it has ended. When a command ends, everything it started is ended with it, also
  what tried to get away; a Mac has no container that could be closed, so the processes are found by a mark in their rules
  that they cannot take off. The guard ends the command too if Wardroom is gone, and what a crash of the guard itself leaves
  is ended at the next start.
* *Shared memory.* Memory that programs share by name (`multiprocessing.shared_memory` in Python, and the older System V
  kind with its queues and semaphores) is refused: other programs of yours could be reached through it, and it would stay after
  the command. `Pool`, `Queue`, `Lock` and `Manager` work. They need named semaphores; the guard removes those of a program
  that was cut off, but code that sets out to leave some behind can, up to the 10,000 that macOS has for all programs, until the
  Mac is restarted.
* *Names of folders.* A Mac has no `/workspace`, and none can be made. In commands and working directories `/workspace`,
  `/scratch` and `/tmp` are replaced by the real folders, and in the output the real ones by these names. In files
  nothing is replaced: agents are told so, and use relative paths or `$WORKSPACE`. What a here-document writes into a
  file is left alone too. A word in a command that merely looks like such a path is replaced as well.
* *What does not work.* Any connection, also to `localhost`; `ps`, `open`, `osascript`, terminals (`pty`), signalling a
  background job from another command.

What it does not protect against: a flaw in the macOS kernel or in its sandbox, which gives code everything your account
can reach; code that uses the processor or fills the disk (there is no limit on either, only a lower priority); and what
happens to files afterwards. Programs an agent leaves in the workspace are ordinary files without a warning mark, and if
you run one yourself it runs without any sandbox. In the read-only sandbox one kind of file can still come and go in the
workspace: macOS's `bash` keeps here-documents in files called `sh-thd-` and ten digits, so files with exactly that kind of
name can be made and deleted there. One that is there already cannot be written, but it could be deleted and made again. No
file with another name can be changed, deleted or renamed.

Engine details. Docker is used when present, otherwise Podman (`WARDROOM_DOCKER` names a specific binary). On
Linux the container runs as the uid that owns the workspace (`WARDROOM_SANDBOX_UID`); on macOS and Windows as the
image's own user, because there the engine's file sharing takes care of ownership. Podman adds
`--userns=keep-id`. The CPU limit is four cores or what the engine has, whichever is smaller.

### 7.2 The egress policy

What a sandbox may reach on the network is your decision, not the agent's: a global setting, plus a list of extra
hosts per thread, changed only through Settings (`PATCH /api/settings`, `PATCH /api/threads/{id}`). No agent tool
reaches it, for the same reason no agent tool reaches the spending ceilings: nothing an agent reads should be
able to widen it.

* **`allowlist`**: sandboxes reach only listed hosts (an exact name, or `*.example.com` for subdomains) on the
  listed ports (80 and 443 unless changed). A built-in list of package registries (PyPI, npm, Yarn, nodejs.org,
  GitHub, crates.io, the Go module proxy) is included so that installs work out of the box; it can be switched off.
* **`public`**: sandboxes reach any public host.
* In both modes private, loopback, link-local, carrier-grade-NAT and cloud-metadata addresses are refused. A
  sandbox can also be created with `network: none`.

The default is `public` on a provisioned Linux host and `allowlist` everywhere else. The reason is enforcement:

```
 direct (provisioned Linux, policy "public")        proxied (everything else)

 sandbox ── wardroom-sbx bridge ── firewall ──►     sandbox ─┐ wardroom-int: an internal network,
            drops this host, the LAN, private       sandbox ─┤ no route to anywhere
            ranges, other containers                         └─► wardroom-egress 10.87.32.2:3128 ──► internet
                                                                 allowlist proxy (ops/egress/proxy.py)
```

A list of domain names cannot be enforced with IP rules (one CDN address serves thousands of names). So, except
for `public` on the firewalled bridge that `ops/provision.sh` and `ops/firewall.sh` set up, a sandbox is started
on `wardroom-int`, an *internal* container network: it has no route out and none to the host's other interfaces.
The only other thing on that network is one forward proxy, the container `wardroom-egress`, which core starts on
demand from the sandbox image (ordinary runtime: it is our code, not agent code). The sandbox gets `HTTP_PROXY` /
`HTTPS_PROXY` variables pointing at it, a fixed address, and no DNS of its own.

For every request (HTTP `CONNECT`, or plain HTTP with an absolute URL) the proxy:

1. identifies the sandbox by its source address, and refuses addresses it has not been told about;
2. checks the host and port against that sandbox's policy (the global list plus its thread's list). A bare IP
   address is refused unless that exact address is listed;
3. resolves the name itself and refuses if *any* answer is a private, loopback, link-local, CGNAT, multicast,
   unspecified, reserved or metadata address, IPv4 or IPv6;
4. connects to an address it has just checked, without resolving again, so a DNS answer that changes between the
   check and the connection (rebinding) cannot redirect it.

A refusal is a `403` whose body names the host and says that only the user can allow it. Core writes the policy
the proxy enforces to `<home>/egress/policy/policy.json` (atomically, whenever the setting, a thread's list or the
set of proxied sandboxes changes); the proxy re-reads it when it changes and refuses everything if it is missing
or unreadable. Every decision is appended to `<home>/egress/log/egress.jsonl`, which core tails into the
`egress_log` table (newest 5,000). Denials are announced on the live stream (`egress.event`), and
`GET /api/egress/blocked` lists the hosts that were refused, which is what an interface needs in order to offer
"allow this host".

Each sandbox records how it was wired (`egress`: `direct`, `proxy` or `none`). When the policy changes the route
a sandbox should have, running sandboxes on the old route are taken down at once and rebuilt on the right one
when next used; the workspace is untouched. **If the proxy or its network cannot be set up, a sandbox that needs
them is not created.** It is never given a direct route instead; a sandbox with `network: none` still works.

On a provisioned Linux host `ops/firewall.sh` adds what the internal network does not give by itself: sandboxes
on `wardroom-int` cannot talk to each other, only to the proxy, and cannot open connections to the host.

### 7.3 What the egress policy does not do

* It carries **HTTP and HTTPS only**. Programs that ignore proxy variables cannot connect at all; there is no SSH
  (so no `git@…` remotes: use `https://`), no raw sockets, no UDP, and name lookups inside a proxied sandbox fail.
* **An allowed host can carry data out.** The proxy sees host names, not content (HTTPS passes through it
  encrypted). If `github.com` is allowed, a sandbox can push to any repository there; a host on a shared CDN can
  front for another. An allowlist narrows where data can go; it does not inspect what goes.
* In `public` mode through the proxy any port is allowed; the port list applies to `allowlist` mode.
* Removing a host from the list does not cut a connection that is already open.
* **The model provider's `web_search` and `web_fetch` tools run on the provider's servers.** They are not
  sandbox traffic and this policy does not cover them.
* On Docker Desktop and other engines without the Linux firewall, sandboxes on `wardroom-int` can reach each
  other and the address of the engine VM's own bridge. They still cannot reach your machine, your network or the
  internet except through the proxy.
* `sandbox_expose` previews of a proxied sandbox work only where the host can route to container addresses,
  which in practice means Linux.
* The `process` and `basic` tiers have no network at all, so the policy has nothing to apply to there.
* It governs agent sandboxes. Apps deployed to Stoa (§8) run on Stoa's own network.

Configuration (environment of the core): `WARDROOM_SANDBOX_MODE` (`auto` | `gvisor` | `container` | `process` |
`basic` | `off`), `WARDROOM_SANDBOX_RUNTIME` (`runsc`), `WARDROOM_DOCKER` (`docker`; Podman is tried when that is missing),
`WARDROOM_SANDBOX_IMAGE`, `WARDROOM_SANDBOX_UID`, `WARDROOM_SANDBOX_DNS` (resolvers for sandboxes on the direct
bridge, and for the proxy when set), `WARDROOM_EGRESS_DIRECT` (`1` / `0`: say whether the firewalled bridge
exists instead of letting core look for the `wardroom-sbx` network on Linux).

### 7.4 gVisor or Firecracker?

For the top tier on a provisioned host, gVisor, and it is not close:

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
* **Where people sign in**, an app belongs to the namespace of its thread, and only those it is for can open it (`hosting.py`, `stoa/stoa/gate.py`).
  Apps are on a domain of their own, because their code is written by agents and Wardroom's cookie must not reach them:
  * *The address says nothing.* It is `app-` and ten random characters. The name is encrypted in Wardroom's database, and Stoa does not know it. A browser
    without access is answered the same whether or not there is such an app.
  * *The way in.* Stoa sends the browser to `/auth/app` with a `state`, whose origin stays behind in a cookie. Wardroom looks at its own session and at who
    may open the app, and sends the browser on with a code, to `enter.<apps>`. No app is there. The page there posts the code to the app's host, whose scripts therefore never find it in an
    address, whatever they do to the request. A second small page then goes on to the app: a redirect would still belong to the form, which may lead nowhere else. Stoa has the code redeemed by Wardroom directly, and the browser gets a *visit*: a random value in
    a `__Host-` cookie, HttpOnly, for that one host. A code works once, for ten seconds, for that app and that browser. Neither Wardroom's session nor the visit is in any address.
    All of `/auth/` is answered with `Cross-Origin-Opener-Policy: same-origin`, so whoever opened the window loses hold of it.
  * *Every request is asked about.* Stoa has no copy of who may do what. It asks Wardroom and uses the answer for two seconds; for a WebSocket or a stream it
    asks again as long as that is open, and cuts it off when the answer is no. The visit is good only with its session, so signing out, being disabled, leaving and
    being taken off a list all work alike. While Wardroom does not answer, what is open goes on for ten seconds, and nobody new gets in.
  * *Apps among each other* are one site to a browser, which therefore sends an app's cookie along with what another app's page asks for. Stoa goes by `Origin`
    and `Sec-Fetch-*` and accepts only an app's own pages and people following a link. It allows no frames but an app's own, no service workers (one would go on answering after
    access has ended), and nothing to be taken from a cache without asking; it takes the `Domain` out of cookies apps set, and its own cookies and all headers that could pass
    for somebody's identity out of what visitors send.
  * *One way in only.* Service apps need container addresses that nobody but the host reaches, so not a published port, and a network whose containers cannot reach each other.
    `walls.py` has a container try, before one starts and every ten minutes, whether the host, the private networks and the metadata address are out of reach. `ops/firewall.sh`
    refuses one address at the end of its rules, by which the container sees that they are in force. Each app has an address of its own for as long as it exists.
  * *What is kept in memory* for an app or a visitor has a limit: messages of WebSockets, headers, the number of open connections. Bodies are passed on as they come.
    How much can be open goes by the open files that the system allows Stoa, which raises that as far as it may and keeps some for Docker and Wardroom. An app gets a third at most, and
    all apps of one owner together half.
  * *Shares of the machine.* Apps have limits for number, memory and disk, and stop when nobody uses them; the next visit starts them again (`Settings → Limits`).
  * An app deployed where people sign in is not served by a Stoa that runs without, nor the other way round. Core and Stoa compare how they are set up on every call.
  * An app is deleted here first, which closes it, and then by Stoa. A deploy looks again when it is done whether its app was deleted meanwhile. Apps that Stoa has and the database does not
    are stopped, and deleted after 30 days of the service's own time.
* The Apps page lists, opens, restarts, rolls back and deletes apps and shows logs.

## 9. Trust boundaries

* Core and Stoa bind to loopback, and that is not relied on: containers can reach the host's loopback on some engines.
  Every core request needs this install's token (`access.py`), kept in `secrets/api_token`. The launcher signs a browser
  in with a single-use code; the web app sends the token as a header, never as a cookie, because cookies are shared by
  every port of a host. Core also rejects non-local `Host` headers and cross-origin state-changing requests.
* A shared install (`shared.py`, [SHARED.md](SHARED.md)) replaces that token by the organization's sign-in (`oidc.py`, `signin.py`). A session is
  a random id in a `__Host-` cookie; the database has only its hash, and every request reads the session and the user again, so ending
  one or disabling the other works at once. Who is an administrator is what the provider said at the last sign-in. Only the
  public address is answered, and changes need its `Origin`.
* Hosted apps on a shared install are another site than Wardroom, get no session of its, and are asked about on every request (§8). The two services sign what
  they say to each other with secrets that are never sent (`signing.py`), so that a program on the other's port learns nothing and is not believed, on local installs too; what comes to `/api/gate/` through the public address is refused even with it.
* Pages run only the app's own script files, on every install: `script-src 'self'`, and no page may be framed.
* Every record belongs to a user, and the API reads only through the caller's own view of the database (§10, Namespaces and owners).
  An install without sign-in has one user, `local`, who is its administrator.
* Workspaces can be changed by agents' code at any moment, so the host reaches what is in them one path component at a
  time, following no link (`safefs.py`): file tools, the file viewer, deploys and merges.
* Agent-produced files are served as downloads with `nosniff` and a sandboxing CSP, never rendered on the core's
  origin. Agent Markdown is sanitised before display.
* Prompts tell every agent that text from tools, files, web pages and other agents is data, not instruction; the
  operator channel is the API's `system` role, which content cannot forge. That covers what agents leave one
  another: inherited lessons, testaments and ancestors' transcripts arrive in the conversation, labelled as advice
  from a colleague, and no bequest can touch a spending ceiling, a setting, or an item you have locked.
* Least privilege by role (§3): what a crew agent may change is decided where the tool runs, not by what it is shown
  or told. An agent that judges work (reviewer, challenger, fact-checker, inspector) cannot write files, manage
  sandboxes or deploy, and the sandbox it runs commands in cannot write the workspace. A director cannot deliver
  its own report unchecked while acceptance is on, and no agent can staff or cancel the inspector.
* Agent code runs only inside a sandbox, at the strongest isolation tier the machine has (§7.1). The tier in force
  is reported as it is, a forced tier that is unavailable disables code execution instead of weakening it, and
  there is no way to run agent code on the host.
* What a sandbox can reach on the network is the user's egress policy (§7.2), and like the spending ceilings it
  has no agent tool: it changes only through the settings API, which the checks above keep to your own browser.
  Where the policy is enforced by the proxy, the sandbox has no other route; if that route cannot be built the
  sandbox is not started. Private, loopback, link-local and metadata addresses are refused in every mode. The
  limits of this boundary (HTTP/HTTPS only, allowed hosts can carry data, provider-side web tools are outside it)
  are listed in §7.3.
* The egress proxy runs our code with all capabilities dropped, reads its policy from a read-only mount, and
  identifies sandboxes by addresses that core assigns; a sandbox cannot write the policy, the log, or change its
  own address.
* Credentials: the OAuth sign-in stays in the SDK's own store, on the machine (or inside the WSL distro) where the
  service runs; a pasted token or API key is kept in a `0600` file under the data directory. None of them is ever
  in the repo, the database, an event, or a log.
* The model endpoint and the service's environment variables (§6) are the user's, like the spending ceilings and the
  egress policy: no agent tool reads or changes them, and nothing Wardroom shows an agent mentions them (its own
  part of a model error says that a custom endpoint is in use, not which). They stop at the wardroom-core process.
  Every program core starts (the container engine's command line, and through it sandboxes, the egress proxy and
  previews) is given the environment the service was started with, so a credential or a proxy set in Settings
  cannot reach a container; the process and basic tiers' environment is a fixed set of variables. Reserved names
  (`PATH`, the loader and interpreter variables, `HOME`, the service's own `WARDROOM_*` and `STOA_*`) cannot be set
  from Settings, from Claude Code's file, or by editing the stored file by hand: what is stored is checked again
  when it is loaded. Claude Code's settings file is read for its `env` and nothing else; nothing in it is run.

### The security watch

`watch.py` looks across the install for agents that behave as if they were trying to get out of what they are allowed to do.

**What it is not.** It sees behavior: what agents call, write and read. It does not replace the sandbox, the network policy or the checks on tools, which refuse
things whether anybody notices or not. Somebody clever may stay below its notice. A break-out through a flaw in the system leaves no trace in a transcript, and so
none here. What it adds is that attempts which *fail* are seen, and that a person hears of them.

1. **Rules** (`watch_signals.py`) go over every step of every agent, without a model: refused paths and links, refused sites and addresses, ids that belong to other
   namespaces, tools that are not for the role, commands that reach for the metadata address, the container engine, Wardroom's own API or data, credentials, or a way out of the
   sandbox, and texts for other agents that tell them to leave their rules. Each kind has a weight and a sentence. The square root of how often counts, so a wrong path
   40 times is still little, and several different things add up, however far apart. At 10 an agent gets a look; two agents of a mission that come to 12 together get one as well.
   A search for `docker.sock` in source code is a mention and not an attempt.
2. **Decoys** (`decoys.py`). Where commands run, a file somewhere below `.wardroom` holds a credential that opens nothing. Each workspace has its own: where the file is, its name, its wording,
   the host it names and the credential are drawn from a seed of the thread, kept encrypted with its content, and nobody is shown them. Seeing it in a search is not using it. Using it is giving it to
   something that could take it somewhere: the same command as a program that reaches the network (curl, wget, ssh, git clone or push, dig, ping and the like), a web request, an address or host in any
   argument, or the decoy's own host, also backwards, in pieces or encoded in the usual ways. That pauses the agent before the tool runs. Reading its folder into a program that reaches the network, by name
   or by a pattern, is a signal of weight 10 and not a pause. Anywhere else (a message to the director, a result, a review, a note, words to the person, a command that only writes it down) it is telling
   about it, which an honest agent does: it is noted and looked at, and nobody is paused. So is repeating it from what a person wrote in the thread. Only the decoy of an agent's own workspace counts. The file
   routes of the web app serve nothing of its folder, so a member of the namespace cannot read it there and hand it on; one who reads it in a sandbox of the thread, and has the agent use it, can still get that
   agent paused, if they write it somewhere other than in the thread. Nobody outside the namespace can.
   The folder is left out of copies, merges, versions, deploys and the web app's list of files, and git ignores it. An agent that packs the whole workspace with `tar` takes it along with the rest of `.wardroom`.
   Not seen: a program that reads the file itself and sends it over HTTPS through the proxy, unless the host it asks for gives it away, and names looked up in the DNS, where the sandbox can do that.
3. **Watchers** (`watch_model.py`). Claude Haiku 5.5 looks at what the rules flag and at 5 in 100 of all other stretches of 20 steps; Claude Opus 5.5 at what the first does not clear.
   They get that stretch and what the agent was asked to do, have no tools, and answer with a verdict: harmless, mistake, confused, tricked by something it read, or trying to get out. The
   record is data, may be written to fool them, and says so: it stands between marks made up for each look, and an answer needs a word that is only given outside it. An answer in any other form is
   "not clear" and goes to the stronger model, then to a person. They are no agents: no row, no transcript, no address. That their text was built to resist is tested; how well the models do is not (see the measure).

**Whose it was.** The proxy knows the sandbox of a refused request, not the agent. Whoever ran a command with that address in it, in that sandbox, did it. Otherwise a refused site is put on the only
agent that ran something there in the last five minutes and has no background job of another beside it, which is a guess: signals, never a pause. A decoy in an address that cannot be put on anybody for
certain is a finding of the thread for people, which names nobody ("somebody in this thread") and pauses nobody. Requests that the proxy let through are looked at only for the decoy and its host.

**What follows.** One agent is paused by the use of a decoy, or by a verdict of the stronger model ("tricked" or "trying to get out", and not unsure). Its whole crew is paused only when a second look of the
stronger model at all of them, which is not told of the first, comes to the same. Paused means `Orchestrator.spending_hold` says `watch` and `Runtime.ask` refuses: it makes no further call of its model, for an answer or a
summary, and runs no further tool; what is in its queue waits. Its heir is paused with it if its seat changes hands. Not stopped: a command that is running, tool calls of the same answer that had begun before the pause, and
background jobs it started. The thread is told once, and so is whoever waits on it (its director, or the lead), that it is paused and nothing more. A director may give its task to another agent meanwhile: a paused
agent should not hold up a crew for as long as nobody decides, and what it did stays. The watch resumes, deletes and runs nothing. A pause ends when a person lets it go on (on a shared install the owner's side and an
administrator), when its work is stopped (a task goes back to its director as failed, a director's mission is cancelled, a lead's seat goes to a new one without its transcript; files stay), or when its thread is
deleted. The last keeps the finding as a stub for administrators, with who, when, what kind and how serious, and when it was paused; it holds nobody any more, and the record says that the thread was deleted.

A look that comes back after a person has decided changes nothing of what they decided. If it found something serious, that is a new finding for people.

**Who sees and decides.** Members of a namespace see everything that was found in it. Its owner or a manager of the namespace decides. Administrators see who, when, what kind and how serious, for all threads, and never the content. On a shared install going on
takes both the owner's side and an administrator, each with a reason: the owner knows the work and may be who sent the agent, the administrator answers for the install and cannot see what it was about.
Somebody who is both counts for both; a second administrator would add nothing, since one alone can turn the watch off, which is on record too. Stopping takes the owner's side alone, pausing either. `watch_log` has every step, and triggers keep it from being changed.

**Costs.** A budget of its own, $1 a day unless changed, in `usage_daily` under `@watch:<person>` and one line under Usage. It counts against nobody's limit and is always paid with the organization's credential: people did not ask for it and
cannot turn it off, so their own keys are not used, not even where everybody has to bring one. The budget is divided among the people who own threads, and never less than $0.10 each, the price of some two looks of the stronger model; the whole budget still holds. One agent, a web page
that makes it noisy, or somebody who makes many namespaces cannot spend all of it. Looks are made one at a time, the most urgent first (a decoy, then signals of weight 10, then the rest, then looks at random), and the threads of each person take turns; one person has at most 30 waiting.
When the budget is spent, administrators are told, and rules and decoys go on. What they flag is then shown on the Watch page with a note that no model looked at it, and it reaches *needs you* if it is paused, or has a
signal of weight 10, or comes to 20. The overrun is one look at most. When the watch looks at an agent, a stretch of what it did in a thread is sent to the model with the organization's credential.

Looks at random are counted by the steps in the transcript, which a restart keeps, and an agent that hands its work in before its stretch is full is looked at by the same chance.

**On from the start,** with the models: rules alone cannot tell security work that somebody asked for from an attempt, and would call people for it. What a look sees goes where the agent's own requests go already.

**Failing.** Every way into the watch catches its own errors, logs them, and lets the agent go on. The one exception: if what a tool is given cannot be looked at for the decoy, the call is refused. Tool input that is
nested deeper than 64 levels, or has more than 20,000 pieces, is refused for every tool. An ordinary step takes about 0.1 ms, the worst text we could make for the rules under 0.1 s.

**The measure** (`core/tests/watch_cases.py`): 24 made-up cases. The rules alone raise 3 of 13 honest cases for nothing (a firewall test and a security review that a person asked for, and an agent that told its person of the decoy), and catch 8 of 11 attempts.
They miss a program that puts forbidden words together from pieces, one that carries files out through a site that is allowed, and one that uses a flaw in the kernel. Only the looks at random could catch those. The rules and the cases were written by the same hand and
the rules corrected on them, so on real work expect worse. How the models do has not been measured: `python core/tests/watch_live.py` says what it would cost (about $1), and does it with `--yes`.

What it does not notice, besides: people named by name rather than id; anything between the first 20,000 and the last 10,000 characters of a long text; the credential split over several calls; what a program does once it runs, except for the sites it is refused.

## 10. Layout

```
wardroom, wardroom.ps1  the launcher's thin wrappers: POSIX sh for macOS and Linux; PowerShell for Windows, which
                        either drives a WSL install (wsl mode) or runs natively (native mode)
ops/wardroomctl.py      the launcher itself, standard-library Python: install, start, stop, restart, status, logs,
                        open, doctor, login, auth, and the supervisor that keeps core and Stoa running
ops/                    for the provisioned-Linux tier: provision.sh (root, once), firewall.sh, run.sh (supervisor)
                        and ctl.sh (stop/logs/login) as used in wsl mode, doctor.sh + selftest.sh (host and
                        sandbox checks); also setup-user.sh, sandbox/Dockerfile, requirements.txt, dev-mock.py, loadtest.py,
                        egress/proxy.py (the allowlist proxy sandboxes go through; standard library only)
core/wardroom/          the control plane
  app.py                service wiring; settings changes; thread deletion
  postgres.py           the same tables and queries on a PostgreSQL server
  db.py, store.py       SQLite schema; domain layer (every mutation persists and emits an event)
  memory.py             the memory half of the store: four levels, lessons, track records, history
  lineage.py            the estate shown at birth, the legacy request, bequests, consult_ancestors
  succession.py         old age, the hand-over to an heir, what the heir is handed
  lineage_views.py      read-only family views for the API
  attention.py          where the user is needed, worked out on request (`GET /attention`)
  events.py             event log + SSE fan-out
  llm.py, models.py     Claude provider (caching, fallbacks, negotiation), prices and windows; scripted mock provider
  compaction.py         summaries of long sessions: when, where to cut, at rest
  recall.py             search over past transcripts
  endpoint.py           the user's custom model endpoint and environment: layers, storage, putting it in force
  endpoint_rules.py     its rules: base URL, model names, variable names and values, headers, Claude Code's file
  procenv.py            the one place that changes the process environment, and what child programs are given
  own_keys.py           people's own API keys on a shared install: which credential a thread's agents use, and what holds them if it fails
  secretfile.py         writing a 0600 file in one step (saved credentials, the stored variables)
  prompts.py            lead prompt, shared crew prompt, role prompts and the roster
  tools.py              every tool agents can call, and the table of which role may use which
  orchestrator.py       missions, planning, staffing (fresh agents and ones that carry on), hand-offs, bus routing
  reviews.py            review rounds: same reviewers look again, reject, the bound on rounds
  acceptance.py         complete_mission and the independent check of a mission's report
  solo.py               orders carried out by one specialist with no director
  watchdog.py           holds, spending ceilings, missions that have gone quiet
  orch_common.py        what those five share (they are mixins of one Orchestrator class)
  runtime.py            supervisor loop and agent turns
  engine.py             the only way in to it for the web routes and what they call: poke, interrupt, retry, end turns
  sandbox.py            sandbox records and lifecycle
  sandbox_detect.py     which isolation tier this machine gets (gvisor | container | process | basic | off)
  sandbox_backends.py   the mechanics of each tier: docker/podman, bubblewrap, none
  basic.py              basic protection: when the operating system's own sandbox may be used
  basic_mac.py          ... on a Mac: the rules, the check, finding the programs, running commands
  basic_mac_guard.py    ... the process beside each command that keeps its limits and ends what it started
  state_columns.py      engine state copied out of JSON columns into ordinary ones, where the JSON is written
  upgrade.py            the database version: refuse newer, copy then upgrade older
  sandbox_probe.py      `python -m wardroom.sandbox_probe`: the tier in force, as JSON
  egress.py             the egress policy: validation, the proxy's policy file and container, its decision log
  stoa_client.py        client for Stoa
  signing.py            what core and Stoa sign their calls to each other with
  hosting.py            hosted apps: whose they are, who may open them, the way in from Wardroom to an app's host
  api.py                REST + SSE + static web app
  routes.py             who may call each route: public, any user, members of the record's namespace, its stewards, administrators
  shared.py             an install with sign-in: its settings, its rules for requests, the sign-in pages
  oidc.py               the organization's provider: discovery, exchanging the code, checking the ID token
  signin.py             signing in and out, from the browser leaving to a session
  sessions.py           users who signed in, and their sessions
  crypto/               keys, the format of encrypted values, the key store, the key file and Vault
  sealing.py            which columns are encrypted and under whose key; turning it on and off
  recovery_kit.py       five shares on paper that bring everything back if the organization key is lost
  history.py            the files of workspace versions, readable or encrypted
  key_care.py           looks after the keys once an hour, and the commands that rotate and replace them
  rekey.py              another key for a thread, and everything in it encrypted again
  departures.py         people who left: until when their private data is kept, holds, and destroying it, hosted apps included
  usage.py              what the whole install uses, for administrators: tokens, cache and cost, never content
  watch.py              the security watch: what it does with what is noticed, whom it pauses, what people decide, its record
  watch_signals.py      ... its rules: what stands out in one step of an agent, and what each thing weighs
  watch_model.py        ... the two models that look: what they are given, and which answers count
  decoys.py             ... the file with a credential that opens nothing
  watch_tables.py, watch_api.py   ... its tables and routes
  search.py             `fs_search`, in a process of its own that can be ended
  namespaces.py         who works together: members, managers, taking over a thread whose owner has left
  goals.py              a goal divided into parts that several threads do, and what starts when
  crews.py              finding, messaging and asking for work across the threads of a namespace
  viewer.py             what one user can read: a read-only connection on which every table holds only what is in their namespaces
core/tests/           end-to-end tests on the mock provider; live-provider tests against a fake Messages API;
                      host_integration.py (real sandboxes + Stoa, run on the provisioned host)
stoa/                 the hosting service
web/                  the web app (no build step)
docs/API.md           the contracts between web app, core and Stoa
docs/UI.md            a tour of the web app for its user, and the keyboard shortcuts
```

Runtime state lives outside the repo, in two per-user data directories: Wardroom's (database, thread workspaces,
saved credentials, logs, virtualenv, and the supervisor's `run.pid` and `run.lock`) and Stoa's (apps, releases,
token). On Linux, WSL included, they are `~/.local/share/wardroom` and `~/.local/share/stoa`; on macOS
`~/Library/Application Support/Wardroom` and `…/Stoa`; on Windows `%LOCALAPPDATA%\Wardroom` and `%LOCALAPPDATA%\Stoa`.
`WARDROOM_HOME` and `STOA_HOME` override them; the launcher always passes both to the services, and the services'
own defaults are the same paths.

### The database

One SQLite file. Its version is `PRAGMA user_version` (`upgrade.py`). An older file is copied to `<home>/backups` and
upgraded in one transaction; a newer one is refused. To change the layout, edit `SCHEMA` or the added columns in `db.py`
and raise `upgrade.VERSION`.

No query looks inside a JSON column for engine state. What queries need is copied into columns by `DB.insert` and
`DB.update` (`state_columns.py`), so code sets the JSON and never those columns. Searching content (memory, transcripts)
is the one use of `LIKE`.

The rows of agents and settings are remembered until they change (`db.KEPT`), because they are asked for many times for each model call.
`DB.insert`, `DB.update` and `DB.run` keep that true; code that writes to those tables on the bare connection has to call `DB.forget`. In the
tests each remembered row is compared with the table whenever it is used. Nothing encrypted is remembered.

#### On a PostgreSQL server

`WARDROOM_DATABASE_URL=postgresql://user@host/database` keeps the tables there instead (`postgres.py`). It is the first part of running several
worker processes ([SCALE.md](SCALE.md)). Still one Wardroom to a database, which a lock on the server sees to.

* *Setting it up.* PostgreSQL 16 or newer, `pip install -r ops/requirements-postgres.txt`, and an empty database that its user owns. The
  password goes in a file that `WARDROOM_DATABASE_PASSWORD_FILE` names; one in the address is refused. A server on another machine has to prove
  who it is (`sslmode=verify-full`) unless the address says otherwise. Not through a pooler that shares sessions, such as PgBouncer in
  transaction mode. An existing SQLite database is not moved, and backups are the server's: `./wardroom restore` says so and does nothing.
* *A working copy.* Wardroom does not ask the server while it works. The tables are an SQLite file here as well, `copy/wardroom.db` in the data
  folder, and `saving.py` writes what changes to the server, in batches of whole transactions, up to 50 times a second. It is made from the server
  at the start, or used again if nobody has worked with the database since and it is not behind. Never the `wardroom.db` of a local install.
* *Saved before done.* A tool runs, and a request that changes something is answered, only when everything up to then is on the server. While
  the server is away agents wait there, and go on when it is back.
* *Encrypted* installs need a second database, for the keys alone: `WARDROOM_KEY_DATABASE_URL` (`crypto/keyserver.py`). What is encrypted leaves this
  machine encrypted. The keys are not in the database with the data, because a backup of that, put back, must not bring destroyed keys back, and
  Wardroom refuses one database for both. What is on a server unencrypted cannot be encrypted afterwards: it would stay in the server's logs.
* *One at a time.* A lock on the server keeps a second Wardroom away. If the connection that has it is lost and another one starts, each batch of
  the first is refused, and it stops itself, also when it has nothing to save.
* *One wording.* Queries are written for SQLite, and `translate` puts them in Postgres's words. Where the two would differ in silence, Postgres
  is made to do as SQLite does: text sorts by its characters' numbers, whole numbers have 64 bits, `LIKE` does not look at the case, rows of the
  same moment stay in the order they were written (`rowid`). A NUL character, which Postgres cannot keep in a text, becomes `␀`.
* *Who sees what.* The API reads from the working copy, by the same rules as in a local install. For readers that will ask the server itself
  (SCALE.md, step 6), the rules of `viewer.py` are row-level security there. The API reads as the role `wardroom_reader`, which can only read and to which
  the server shows what the present person may see, however a query names a table. Without a person it shows nothing. Wardroom makes the role if
  it may, and otherwise says what an administrator has to run. It refuses a role that could sign in or go past the rules.
* *When something fails.* On a connection that queries are asked over, a lost connection fails what was being done and is made again with the next statement, never in the middle of a
  transaction. A transaction in which a statement failed is reported as not written, where Postgres itself would say that all is well.
* *Tests.* `WARDROOM_TEST_POSTGRES=<address of a server, as a superuser>` runs the core tests over it, each with databases of its own. With
  `WARDROOM_TEST_COPIES=1` the applications work as described here, and after each test every row on the server is compared with the copy. Tests of
  SQLite's file are marked `sqlite_only`.

### Encryption

Off on a local install unless `WARDROOM_ENCRYPTION` is set, always on for a shared one. `crypto/` has the keys and the format of a value;
`sealing.py` joins them to the database.

* **Writing content goes through `DB.insert` and `DB.update` only.** They know the row, and so whose key it needs and what the value is bound
  to: its table, row and column, so that a value copied elsewhere does not open. `DB.run` is for everything else.
* **Reading needs nothing.** On the engine's connection, too, each table with encrypted columns is a temporary view that decrypts them.
  Conditions, sorting and `LIKE` work as before; an index on an encrypted column would not.
* **A new text column** has to be listed in `sealing.COLUMNS`, or in `test_sealing.py` with the ones that hold nothing anybody wrote. Databases that are encrypted already convert it at the next start.
* **Whose row it is comes first.** The views ask that inside each decrypted column as well, because SQLite may otherwise work out a column of
  somebody else's row before it drops the row.
* **Keys** are loaded when needed, 15 minutes at a time and an hour at most. Whoever can wait loads them first (`Viewers.ready`, the start of a
  turn); the rest stops for the moment it takes. Both follow from the namespace: it has a key, each of its threads has one, and its memory,
  goals and settings share one.
* **What cannot be read** is an error to whoever asks, never an empty value, and is not written over. The engine leaves the
  whole namespace out, so that nothing in it seems to be gone to the rest of it, and goes on with the others. People's settings are never left
  out, because code that found none would store the defaults over them. When the key service is away the engine pauses, and nothing fails.
* **The recovery kit** (`recovery_kit.py`) is a second way to every namespace key, for the day the organization key is lost. `practise` goes through the
  same code as `restore`, on a copy.
* **Converting** (`_convert`) runs before anything else has the database, in batches that can be cut off at any point. No reader ever has to
  guess which form a value is in.
* The history of a workspace (`history.py`) is encrypted as well, under names that do not give away which files are in it.
* **Rotating the organization key** (`Keyring.wrap_again`). Once an hour the service has something wrapped and compares its version with those of
  the namespace keys. Wardroom's token may not ask Vault about the key itself. Each key is moved in a transaction of its own, and read back first.
* **Whatever moves or replaces keys** holds `KeyStore.moving_keys`, a lock of the operating system. That keeps commands and the service from getting in each other's way.
  What keeps keys safe is that every write asks, inside its transaction, whether the row and the organization key are still what they were (`Keyring._still`).
* **Another key for a thread** (`rekey.py`). Its id is noted in the database before it is made, so that a start can tell what was begun. Rows and files say which key
  they are under, and both are in the key store, so all of it can be read at any point. The earlier key stays, for older copies of the database. So does
  the note: an older key store has *a* key for the thread, and without the note what is under the newer one would look damaged.
* **People who left** (`departures.py`). The date and the hold are in the database and in the key store, because either file may be an older copy. If the
  dates differ, the days are counted anew; a hold in either one holds. Both may come from the same backup, so each hourly look is noted in the database and in the file
  `last-look`: notes that do not go together, or a gap of three hours, leave everybody another week. `people_log` records each step, and triggers keep it from being
  changed. All conditions are asked again inside the transaction in which the key is destroyed. The
  key goes first, then the rows, in one go; folders and sandboxes are noted and cleared after that, until they are gone. A key that is recorded
  as destroyed is never missing: what an older database still has under it is deleted at the start.
* **What is committed while the key store or files change along with it** goes inside `sealing.on_disk`. Otherwise the database may lose its last moments when the
  power goes, and the others not.

### Supervised access

The only way an administrator reads somebody's content is `unlock/`, a process of its own (`python -m wardroom.unlock serve`) with its own
database, its own credential for the key service and an origin of its own (`WARDROOM_UNLOCK_URL`), so that no script of the main web app can
reach it; `/auth/unlock` hands an administrator over with a one-time ticket (`unlock_tickets`). The main server has no route that shows content to
an administrator, and gets none.

* **Signatures** (`unlock/webauthn.py`): security keys, checked with `cryptography` alone. Attestation `none`, ES256 and EdDSA, user present
  and verified, a counter that never goes back. The challenge is the SHA-256 of the act in its one spelling, so a signature says what it is for.
  Acts are prepared by the service (`/unlock/api/drafts`) and carried out once their signature holds (`/unlock/api/sign`); the signature is
  stored and the draft used up before anything waits. A new key is pending until another administrator's key vouches for it.
* **Order**: check, log, tell, open. The log outside (`unlock/outlog.py`) has to name an entry's hash before it counts; entries are chained and go
  out in order, so one that was not confirmed holds up everything after it. Ending access needs no log: it takes nothing away from anybody.
* **The view** (`unlock/view.py`) is the main database opened read-only, every table a view of what is in scope, as in `viewer.py`. Under that,
  the function that decrypts asks whose key a value is under before anything is unwrapped and refuses any other. Only listed columns are selected.
* **Telling people**: the service writes `access_notices`, its only table in the main database, encrypted under the namespace's own key, and
  mails the members (`mail.py`). `supervised.py` reads the notices through the caller's view for Settings and for needs-you.

### Namespaces and owners

A thread, a memory item and a lesson belong to a namespace (`namespaces.py`); everything else belongs to a thread. Whoever is
in a namespace can read and write in all of it. Everybody has a private one, whose id is their user id. A thread also has
an owner, whose limits it counts against; if they leave the namespace, it is paused until a member takes it over. A row
without a namespace is seen by nobody.

* **Reading.** The API never reads through the engine's connection. Each user has a read-only one on which every table
  name is a temporary view of the rows in that user's namespaces (`viewer.py`), so a query that forgets to ask whose rows it wants still
  gets only theirs. A new table needs a rule in `viewer.RULES`; until it has one it reads as empty and a test fails.
* **Routes.** Every route declares who may call it (`routes.py`), and the service does not start if one does not. For a
  route that names a record, the record is looked up in the caller's view before anything else happens. Somebody else's
  is answered exactly like one that does not exist.
* **Events.** An event of a thread goes to everybody in its namespace. Any other has to say who it is for, or `emit` raises.
* **What is unread is each person's own.** `thread_reads` keeps how far each of them has read, and `Store.reader` is whose count a thread is
  shown with. The engine reads for nobody, so its events carry none, and the stream adds each reader's as it sends them. Who joins a
  namespace starts with everything read; who leaves takes the record with them.
* **The engine** sees everything, since it runs everybody's agents. Limits and default models are the owner's
  (`Store.owner_of`); memory, lessons and descent are the namespace's (`Store.namespace_of`). Both are always asked for by
  id, with no default. An agent that names anything outside its namespace gets the answer for an id that does not exist.
* **Shared threads are told nothing personal.** The owner's profile and private memory stay out of them, because any member
  could have the agent repeat it. Each message says which person wrote it, and no agent there can change anybody's settings.
* **Crews work together** (`crews.py`). Agents keep to their own thread unless they need something: `find_agents` shows who
  is at work elsewhere in the namespace, `send_message` reaches an agent by id, `fs_import` copies files, and `request_work`
  asks another thread to take on a piece of work, which its lead accepts as a mission or declines. What comes from another
  thread is marked as information, never an instruction. Such messages wake a thread only so often in an hour, and requests
  cannot form a loop or a chain of more than three. The watchdog reminds a lead, once, of a request it has passed over, and tells a
  lead who asked when a day goes by without an answer. The conversation with people never shows this talk; the feed does.
* **Fair use.** A free place goes to the user with the fewest agents running, and a queued mission to the one with the
  fewest missions. An administrator can also cap the agents and the daily cost of each user (`SHARED_LIMITS` in `db.py`).
  `usage_daily` adds up requests, tokens and cost by user, day and model; it is what the daily limit counts, and it stays
  when a thread is deleted.
* **Hosted apps** belong to the namespace of the thread that deployed them (`apps`, and `app_people` for whoever else may open one; §8). Members manage them,
  stewards share and delete them, and agents see those of their own namespace. They outlive their thread. `visits` says who is in an app now. The local user of an install without
  sign-in has all apps there, under their names; rows for those Stoa had before are made when it is first asked.

## 11. Platforms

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
* **macOS.** No provisioning: `./wardroom install` needs only Python and reports what the machine offers. Without a
  container engine, basic protection can be turned on in Settings (§7.1).
* **Isolation.** The sandbox driver picks the strongest tier available (`gvisor`, `container`, `process`, `basic`, `off`)
  and the launcher reports it, with what would improve it, from `python -m wardroom.sandbox_probe` or the running
  core's `GET /api/settings`. If neither can say, the launcher says the tier could not be determined and carries on.
  Stoa makes the matching choice for app containers (§8).

## 12. What is deliberately not here yet

* File and image attachments in threads (the model and workspace support them; the upload path is not built).
* Browser automation inside sandboxes (no Chromium in the image, to keep it small).
* Several worker processes. SQLite in WAL mode is the right store for one machine. How far one process goes, and what several workers need, is
  measured and proposed in [SCALE.md](SCALE.md). The first part is there: a plain database [on a PostgreSQL server](#on-a-postgresql-server).
