# How far one core process goes

Agents are not processes. Every agent of every thread is an asyncio task in the one core process, and so is every request
of the web app. What lets one process hold hundreds of them is that an agent spends nearly all its time waiting for the model,
which runs elsewhere. What it costs the process is the work around each model call: reading the transcript, writing what came
back, running the tools, telling the browsers. That work is done on one thread, one CPU core, with one SQLite connection. (The second process, Stoa,
hosts apps and has no part in it.)

Measured on a laptop with `ops/loadtest.py` (below), with the real Claude SDK talking to a stand-in for the API: **one core process
makes at most about 65 model calls a second plain and 55 encrypted; it is comfortable at 45.** How many agents that is depends on how long
a call takes. At the 4 seconds a call of this test it is about 200 agents at work at the same moment; with longer calls it is more.
Sandboxes and crews are not in that number (see the end). A person, a team, or tens of people with the default limit of 6 agents each
fit. An organization of hundreds of people whose agents work at once does not, and needs several worker processes and Postgres: see
[Several worker processes](#several-worker-processes).

## Method

`ops/loadtest.py` starts a throwaway core in a child process, on an empty data folder in the temp directory, with the scripted
model and no Docker or Stoa. Three kinds of install: `local` (one user, plain), `local-enc` (`WARDROOM_ENCRYPTION=file`) and
`shared-enc:N` (N people who signed in through the stand-in OIDC provider of the tests, each with a live stream open,
encrypted, as a shared install always is; a quarter of the threads in a namespace they all share).

* **The model.** Each call takes a time drawn from `--delay` (2-6 s here), streams its answer as deltas over that time (40
  characters of text, or 200 of a tool's input, per delta, each parsed as an SSE event would be), and the request is
  serialised to JSON once, as the SDK does before sending it. Usage is reported with the size of that request, so compaction
  and spending see realistic numbers.
* **The work.** Leads only. A turn is 4 model calls: write an 8 KB file, read it back with a memory search beside it, then a
  recall search every fifth turn or a memory save every third (a file listing otherwise), then a 1,500-character answer. When a
  lead's turn ends it gets the next message half a second later, so every agent in a step is always at work. Every agent
  starts with 150 KB of transcript; one big thread has 3 MB of it, 2,000 messages and 500 bus posts. Limits are raised in
  the database (the UI stops at 200 concurrent agents) and spending ceilings are off.
* **Steps** of 0, 100, 200, 400 and 800 agents, 30 seconds each after 7.5 seconds to settle.
* **Measured inside the process:** the event loop's lag (a task that sleeps 20 ms, 50 times a second); how long a message
  waits before its agent takes it; the time between the end of one model call of a turn and the start of the next (tools,
  writes, building the next request, and waiting for the loop); calls made; time spent in SQLite, exactly, by the function that
  asked; socket writes; a sampling profiler of the loop's thread; and cProfile on request.
* **Measured outside:** the thread list, global activity and attention every second, a message posted every two seconds to a
  busy thread, CPU (user and system) and resident memory of the process. At the top step: a recall search over the big
  thread's 3 MB history, its activity, messages, transcript and usage pages, then `kill -9` and the time until the restarted
  process has every agent at work again.

The sampling profiler is biased towards anything that lets go of the GIL (SQLite, socket writes) and cProfile towards code that
makes many small Python calls (recall). Where they disagreed, the question was settled by measuring with the thing switched off
(recall, below) or by exact timing (SQLite by call site).

```
python ops/loadtest.py --sdk --configs local,local-enc --steps 100,200,400 --step-seconds 20 --delay 2-6
python ops/loadtest.py --configs local --steps 0,100,200,400,800 --step-seconds 30 --delay 2-6
python ops/loadtest.py --configs local-enc --steps 0,100,200,400 --step-seconds 30 --delay 2-6
python ops/loadtest.py --configs shared-enc:8 --steps 0,100,200,400 --step-seconds 30 --delay 2-6 --cprofile
```

Machine: Apple M3 (8 cores), 16 GB, macOS 26.3.1, Python 3.13.12, SQLite 3.50.4, on mains power while the battery charged. It is
a shared laptop with other work on it, and two runs of the same step differed by up to 10% in CPU. Every number includes the
instruments themselves: with no agent at work the process used 7-10% of a core.

## With the real SDK

With `--sdk` the calls go through the provider of a real install: the SDK builds, copies and encodes the request, sends it over TLS, and
parses every event of the streamed answer. The stand-in for the API is a process of its own, so what it costs is not counted. Both ways
on the same code, one after the other, 20 seconds a step, calls of 2-6 s. "Between calls" is the median from the end of one model call of
a turn to the start of the next.

| install | agents at work | calls/s (of) | CPU scripted | CPU with the SDK | loop lag p99, scripted / SDK | between calls, scripted / SDK |
|---|---|---|---|---|---|---|
| plain | 100 | 24 (25) | 34% | 44% | 42 / 41 ms | 8 / 9 ms |
| plain | 200 | 47 (50) | 50% | 79% | 40 / 63 ms | 8 / 20 ms |
| plain | 400 | 65 (100) | 87% | 99% | 112 / 1,010 ms | 28 / 1,153 ms |
| encrypted | 100 | 24 (25) | 38% | 50% | 44 / 55 ms | 11 / 13 ms |
| encrypted | 200 | 46 (50) | 63% | 90% | 57 / 114 ms | 14 / 54 ms |
| encrypted | 400 | 55 (100) | 98% | 99% | 154 / 1,162 ms | 99 / 1,558 ms |

(calls/s: with the SDK.) At 400 agents the process is out of room: nothing fails, but everything waits, and the thread list takes 1.5 to 3
seconds. Memory is about 200 MB more at 400 agents. The SDK's share is about a third of the loop's time there: copying the request, encoding
it to JSON, and parsing and accumulating events. It grows with the length of the conversation, which is sent whole with every call.

**The rest of this document was measured with the scripted model**, and before hosted apps and the security watch were part of the core. Read its
numbers as what Wardroom itself costs, not as how many agents fit. The watch (`watch_signals`) is new in the comparison above: it goes
through everything an agent writes with some hundred patterns, which took 10 ms for an 8 KB file.

**Since then the watch looks for words first** (`first_look.py`): a pattern is only searched for in a text that has a word which every match
of it contains. The words are taken from the patterns themselves, and what is found is the same (`test_first_look.py` makes texts that match
each of them and compares). An 8 KB file takes 2 ms. At 200 agents with the SDK, CPU went from 79% to 68% plain and from 90% to 80% encrypted.

## Numbers

Model calls a second: made, and what the agents would have made if the core took no time at all. CPU and SQLite: share of
one core and of wall time. Lag, waits and gaps in milliseconds. "Waits": a message to an agent at rest, until its turn begins.
"Between calls": the end of one model call of a turn to the start of the next.

**Plain, one user, 801 threads** (with the changes below)

| agents at work | calls/s (of) | CPU | in SQLite | loop lag p50 / p99 / worst | waits p50 / p95 | between calls p50 / p95 | memory | thread list p50 / p95 | activity p95 |
|---|---|---|---|---|---|---|---|---|---|
| 0 | – | 10% | 5% | 2 / 70 / 109 | – | – | 95 MB | 82 / 84 | 2 |
| 100 | 23.5 (25) | 39% | 12% | 0.6 / 66 / 81 | 2 / 6 | 8 / 24 | 174 MB | 77 / 87 | 30 |
| 200 | 46.5 (50) | 46% | 14% | 0.4 / 65 / 83 | 2 / 16 | 4 / 43 | 267 MB | 74 / 96 | 67 |
| 400 | 90.8 (100) | 70% | 22% | 1 / 87 / 135 | 3 / 48 | 7 / 119 | 501 MB | 94 / 171 | 183 |
| 800 | 152 (200) | 96% | 28% | 17 / 152 / 313 | 27 / 93 | 93 / 282 | 790 MB | 163 / 329 | 362 |

**Encrypted, one user, 401 threads** (before the changes; at 400 agents CPU is 84% with them)

| agents at work | calls/s (of) | CPU | in SQLite | loop lag p50 / p99 / worst | waits p50 / p95 | between calls p50 / p95 | memory | thread list p50 / p95 | activity p95 |
|---|---|---|---|---|---|---|---|---|---|
| 0 | – | 7% | 4% | 2 / 43 / 59 | – | – | 96 MB | 56 / 62 | 4 |
| 100 | 24.0 (25) | 35% | 16% | 0.5 / 33 / 53 | 2 / 5 | 7 / 28 | 167 MB | 44 / 62 | 42 |
| 200 | 47.4 (50) | 58% | 25% | 0.4 / 52 / 96 | 2 / 19 | 6 / 53 | 261 MB | 48 / 147 | 63 |
| 400 | 87.5 (100) | 93% | 44% | 4 / 109 / 147 | 7 / 54 | 20 / 197 | 496 MB | 79 / 218 | 272 |

**Shared, 8 people, encrypted, 401 threads** (with the changes)

| agents at work | calls/s (of) | CPU | in SQLite | loop lag p50 / p99 / worst | waits p50 / p95 | between calls p50 / p95 | memory | thread list p50 / p95 | activity p95 |
|---|---|---|---|---|---|---|---|---|---|
| 0 | – | 7% | 3% | 2 / 32 / 40 | – | – | 181 MB | 42 / 46 | 4 |
| 100 | 24.3 (25) | 40% | 16% | 0.6 / 19 / 66 | 2 / 5 | 8 / 22 | 249 MB | 27 / 46 | 21 |
| 200 | 46.3 (50) | 61% | 23% | 0.6 / 61 / 96 | 2 / 22 | 7 / 91 | 334 MB | 26 / 59 | 52 |
| 400 | 85.3 (100) | 94% | 41% | 10 / 113 / 167 | 13 / 77 | 36 / 223 | 568 MB | 53 / 264 | 230 |

**A crash.** After `kill -9` at the top step, the new process answered HTTP in 1.9 s (400 agents) to 3.3 s (800) plain, 2.8 s
encrypted and 4.7 s shared (opening the key store and the people's settings), and had every agent at work again 1.1 s later:
800 agents in 4.4 s, 400 encrypted in 3.9 s, 400 shared in 5.8 s. The launcher waits 2 s more before it restarts the core. A
graceful stop took 0.3-0.5 s.

**The heavy things, at the top step.** A recall search over the big thread's 3.2 MB history: plain, 0.9-1.1 s the first time
and 0.06-0.08 s after that at up to 400 agents; encrypted, 1.3-1.6 s and 0.1-1.5 s; shared with 8 people at 400 agents, 8.1 s
and 1.3 s; plain at 800, when the loop was full, 3.8-5.2 s and 6.6-9.4 s, because searches wait for one another
(`History._turn`) and for the loop. The big thread's activity page took 10-70 ms at 200 agents, 25-330 ms at 400 (the most on
the encrypted and shared installs) and 200-460 ms at 800; its messages and transcript pages about the same. The thread list
with 801 threads took 80 ms with nothing at work.

**CPU per model call.** Everything the core does for a call, a quarter of a turn's beginning and end included, less the idle
cost: about 6 ms plain and 8 ms encrypted.

## Where the limits are, and why

1. **One CPU core.** The event loop is one thread. At 800 agents plain it was busy 93% of the time, calls fell to 76% of what
   the agents would have made, the time between calls went from 4 to 93 ms and every request of the web app took 160-360 ms.
   Encrypted, it was nearly there at 400 agents (93% of a core, 88% of the calls). More cores in the machine do not help: SQLite and the decryption run on the loop's
   thread too.
2. **SQLite is not contended; it is slow work on the loop.** Not one busy or locked error in any run: there is one process
   and one writing connection, so SQLite never waits for a lock. But 12-28% of wall time plain, and 40-44% encrypted, is spent
   inside SQLite calls, about 15,000-20,000 of them a second at 400-800 agents. By exact timing at 400 agents (seconds in
   SQLite in a 30 s window, after the changes):
   * plain: `events.emit` 0.94 (every event that is kept is a row), `store.transcript_messages` 0.58, `store.add_usage` 0.36,
     `store.set_agent` 0.27, `store.thread_obj` 0.24, `store.agent_row` 0.24, `store.agent_state` 0.21, `store.unread_of` 0.18;
   * encrypted: `store.transcript_messages` 3.96 (13% of wall time), `events.emit` 1.97, `store.set_agent` 0.72,
     `store.agent_row` 0.55, `store.agent_state` 0.51, `store.append_transcript` 0.46, `store.patch_agent_state` 0.45.
3. **Encryption costs a third more per call,** almost all of it in reading. Every model call sends the whole transcript, and
   `transcript_messages` reads and decrypts every row of it again (in SQLite, through `wr_open`): with cProfile, 122,000
   decryptions in 20 s at 400 agents on the shared install. On top, each decryption asks the key store whether the user's keys still exist
   (`keystore.user`), which is deliberate: another process may have destroyed them.
4. **Requests that read a lot hold everybody up.** A request runs on the same loop, so while it reads nothing else moves. The
   thread list makes about 8 queries per thread (`thread_obj`, `unread_of`, `ownerless`, `open_questions`): 80 ms at 801
   threads with nothing else going on. Global activity builds every running agent: 180-360 ms at 400-800. The worst loop lags
   in the tables (100-300 ms) are these requests and the big thread's pages, not the agents.
5. **Memory** grows by about 1 MB per agent at work (transcripts being sent, recall indexes up to 48 MB in all). 800 agents:
   790 MB.
6. **A crash stops everybody,** for about 6-8 s with the launcher's wait, and the model calls under way are lost though paid
   for. Nothing else is lost: turns start again from their transcripts. One person's heavy request or a runaway loop in one
   agent's tool also slows everybody, because nothing separates them.
7. **Not limits:** the supervisor took a message to its agent in 2-3 ms until the loop was full; restarts are quick; recall
   searches yield every 20 ms and showed no difference in CPU when switched off (`--recall-every 0`: 83.1% against 83.8% at 400
   encrypted), whatever cProfile said.

## Made cheaper here

Three changes the measurements pointed to, which change nothing about what anything does. At 400 agents at work, before and
after on the same machine within minutes:

| | CPU plain | CPU encrypted | socket writes/s plain | encrypted | worst lag plain |
|---|---|---|---|---|---|
| before | 71.3% | 89.3% | 2,690 | 1,963 | 129 ms |
| after | 65.0% | 83.8% | 1,019 | 497 | 77 ms |

* **The latest summary by index** (in `db.LOOKUPS`). `store.last_summary` runs before every model call, two or three times, and
  read every row of the agent's transcript to find the latest `compaction` row. A partial index on `(agent_id, seq) WHERE
  role='compaction'` makes it one lookup: from 0.48 s of SQLite in 30 s at 400 agents (13% of the loop's samples at 800) to too
  little to rank. It is only an index, so it is made on every open: an older Wardroom opens and writes the file as before, and
  no new database version is needed. Test: `test_scale.py::test_the_latest_summary_is_found_by_an_index`, plain and encrypted,
  and on a database of this version that was made without it.
* **A turn asks whether a transcript has a row, not how many** (`runtime._turn`). Test:
  `test_only_the_first_turn_of_an_agent_begins_with_its_context`.
* **A live stream sends what is waiting in one write** (`api.events`, up to `STREAM_BATCH`). The events and their order are
  the same; writes fell by 60-75%. Test: `test_a_live_stream_sends_what_is_waiting_in_one_write_and_in_order`.

## Next, without changing the architecture

In order of what they would save, from the measurements:

1. **A turn's transcript is kept between its calls** (done, `store._go_on`): on an encrypted install the second and later calls of a turn decrypt
   only the new rows. Kept for one turn at most, and dropped when a row is gone or a key is. At 200 agents with the SDK, CPU went from 80% to
   73%; 300 agents are too many (98%, and a third of a second between calls).
2. **The thread list and global activity in a few queries** (done, `store.THREAD_LINES` and `store.agent_objs`). They held the loop longest when
   people open the app. The list was eight queries for each thread: 400 threads take 11 ms instead of 25 plain, 20 instead of 36 encrypted.
   Of 400 agents at work, activity takes 8 ms instead of 24 plain, 9 instead of 27 encrypted.
3. **Fewer kept events** (done, `store.PASSING`). `agent.updated` was written as a row each time an agent's activity line changed ("thinking",
   "calling fs_write", ...), several times a call. That is only sent now. A change of its status is kept, and carries the whole agent.
4. **The pages that read whole tables** (done, `db.LOOKUPS`). Nothing found the tasks of a mission, or of an agent, by an index, which the engine asks
   for all the time and the pages once for each mission. With 158 crews (1,000 tasks) activity takes 15 ms instead of 113, the feed 26 instead of 82,
   and neither grows with the tasks of others any more. The slowest page is now the feed, at 26 ms plain and 44 encrypted. Reading in a worker
   thread, which was planned here, is not worth what it risks for that: decryption is Python and holds the GIL.
5. **Remember for a moment that a user's keys exist** (`keystore.user`), with the destruction of keys clearing it. Needs care:
   another process may destroy them.

Together these might raise the ceiling by a third. They do not change its nature: one core, and everybody stops when the process does.

## Several worker processes

What a large organization needs is several processes, on one machine or several, any of which can die without stopping the
others. This is the order in which it can be built so that each step can be merged alone and a local install keeps working as
it does now: one process, SQLite, nothing else to run.

**What runs where.** The web tier (FastAPI, sign-in, the live streams) and the runtime (supervisor, turns, tools) become two
roles of the same program: `--role web`, `--role worker`, or `--role all`, which is today's process and stays the default.
Web processes are stateless and can be as many as wanted behind the proxy. Workers each run the agents of the threads they
hold.

**Leases, by thread.** A worker holds threads, not single agents: a thread's agents share its workspace, sandboxes, recall
indexes and cached prefixes, and a crew talks within its thread. A table `leases (thread_id, worker_id, generation, expires_at)`;
a worker takes free or expired threads with `UPDATE ... RETURNING` (`FOR UPDATE SKIP LOCKED` in Postgres), renews every 10 s and
lets a lease expire after 30 s. A worker that takes over a thread runs `Runtime.recover` for that thread only, which already
closes dangling tool calls and requeues what was mid-turn. Each write of a turn (transcript, inbox, agent state) is made in a
transaction that checks the lease's generation, so a worker that was thought dead and is not cannot write over its successor.
Threads are spread by load (agents at work per worker), and a person's threads need not be on one worker.

**What moves from SQLite to Postgres.** Everything in `db.py`: the engine's tables need one database that several processes
write. What can stay:

* a local install, on SQLite, unchanged; the two are one schema behind one `DB` class, and CI runs the suite on both;
* the recall indexes, in memory on the worker that holds the thread (made again after a move);
* the workspaces and their history on disk, where the worker that holds the thread can reach them (below).

What needs work besides the dialect (`INSERT OR IGNORE`, `RETURNING`, `strftime` are small):

* **Each person's view** (`viewer.py`) is a set of temporary views on a connection of their own. In Postgres the same rules
  become row-level security policies, with the user set per transaction (`SET LOCAL wardroom.user`). The rules exist as SQL
  already.
* **Encryption** decrypts inside SQLite (`wr_open` in the views), which is what lets `LIKE`, ordering and conditions work on
  content. Postgres cannot call into Python. Decryption moves to after the fetch, and the few queries that look inside content
  (searching memory and messages) search in the process or in an index the process keeps, as recall already does. This is the
  largest piece of work, and the one that decides how long the whole takes.
* **The key store** (`keys/keys.db`) becomes tables in Postgres, with the same checks inside each transaction; with Vault the
  organization key is already outside the process.
* **Global limits.** `max_concurrent_agents` and each person's share are counted from `Runtime.turns` today. With several
  workers a worker takes a slot in a `turns` table in the transaction that starts the turn, and the fair-share order becomes a
  query.
* **Work that is not a thread's** (schedules are a thread's; departures, key care, pruning events, the sandbox reaper are not)
  runs on whichever worker holds a lease named `global`.

**Events and live streams.** Today `Events.emit` writes the row and hands it to each open stream in the same process. With
several processes: kept events are written as now and announced with `NOTIFY wardroom_events, '<id>'`; each web process
`LISTEN`s, reads the new rows and hands them to its streams with the same audience rules. Deltas (ephemeral, a hundred a call)
are not worth a database round trip: each worker serves them on an internal stream, and a web process subscribes to the workers
that hold the threads its readers are looking at. Steering an agent (`interrupt`, a message mid-turn) works as now through the
inbox, plus a `NOTIFY` that wakes the worker that holds the thread.

**Sandboxes and workspaces.** A sandbox mounts its thread's workspace, so the workspace has to be on the worker's machine or
on storage it mounts: one volume per thread (on Kubernetes a persistent volume that follows the lease) or a shared file system.
Moving a thread then moves its volume. Sandboxes run on the worker's node, as now, or as pods (gVisor's `runtimeClass`); the
egress proxy runs per node, and its log, which the core reads today, goes into Postgres. `fs_import` between threads on
different workers copies through the database or the storage, not the local disk.

**Stoa** is already a separate service reached over HTTP with a token. One Stoa, or one per node behind the same name, serves
every worker.

**The order.** Each step leaves a local install as it is:

1. Measure the real SDK against a stand-in for the API (done: `--sdk`, above). It halved the headroom.
2. The cheaper steps above, which raise the ceiling of every install.
3. Split the roles inside one process (done): the web tier, and what it calls, reaches the runtime only through the database
   and `engine.py`, whose calls carry ids and plain values (poke, interrupt, a person's stop, retry, end turns). Still one
   process and SQLite. `test_engine.py` proves that nothing else touches `Runtime`, and runs every route on a thread's records
   with the runtime taken away. Still used directly by routes, and to be parted in step 8: the sandboxes, and hosted apps.
4. `DB` on Postgres as well as SQLite (done: `postgres.py`): dialect, the views as row-level security, CI on both. Plain installs only. Not a
   pool but two connections, the engine's and one that all readers take turns on: everything still asks from one thread.
5. **A working copy, saved in batches** (done: `saving.py`, `crypto/keyserver.py`). A worker keeps the tables in an SQLite file beside it and works on
   them as a local install does. What changes is saved to Postgres in the background. First for one worker that has everything. That already
   lets a shared install use Postgres, since what is encrypted is saved as it is, encrypted. The key store goes to the server as well.
6. Events through `LISTEN/NOTIFY`, deltas from workers. With one worker and several web processes this already gives a web
   tier that can restart without stopping agents. A web process reads a copy of its own that follows what the worker saves
   (`following.py`): the views of `viewer.py` work on it as they do in the worker, and the server is asked nothing for a page.
   Built (`web.py`, `WARDROOM_WORKER_URL`): 31 kinds of pages are answered there. Everything else is handed to the worker as it came, the live
   stream too, and the answer to a change is passed on once the change can be read there. Still to be made: encrypted installs, and live
   streams that do not go through the worker.
7. Several workers: the fence of step 5 for each thread and not for the whole database, which is the lease described above, and a worker loads
   the threads it holds. What several of them change goes to the server directly: budgets, limits, shared memory, requests between crews.
8. Workspaces on volumes that follow the lease, sandboxes per node or as pods, the egress log in Postgres. Then the
   Kubernetes manifests.

## On a PostgreSQL server

The same load on SQLite and on PostgreSQL 17 on the same Mac, reached through a socket, neither waiting for the disk at a commit; plain, one
person, calls of 2-6 s, 15 s a step, one run each:

| Agents | | Calls, of what was possible | Time in the database | Loop delay p99 | Worst |
|---|---|---|---|---|---|
| 100 | SQLite | 98% | 8% | 12 ms | 24 ms |
| 100 | Postgres | 99% | 24% | 49 ms | 60 ms |
| 200 | SQLite | 96% | 9% | 13 ms | 36 ms |
| 200 | Postgres | 95% | 30% | 48 ms | 64 ms |

**One process gains nothing from a server; what it is for is several.** And the server has to be near. Wardroom asks many small things of its
database for each model call, one after the other on the event loop: 97 in the runs above. Most were the same ones again: an agent's own row
was read 24 times and the settings 20, because nothing is cheaper than asking SQLite. The database now remembers those rows until they change
(`db.KEPT`), and what an agent is doing at the moment is told to whoever is looking and not written down. That leaves 52 for each call at 200
agents, 2,600 a second. The cheapest went first, so on the same machine it saves little: on Postgres 25% of the time in the database instead of
30%, on SQLite nothing that can be told from chance. Over a network with a round trip of 0.5 ms (calculated, not measured) it is 1.3 s of waiting
in every second instead of 2.4, so the loop would be full at about 150 agents and not at 80. Before a server on another machine is recommended,
there have to be fewer still, or several workers.

An encrypted install does not gain from it: nothing decrypted is remembered, or it would outlive its key.

### A working copy beside the worker

Asking less often only goes so far, so step 5 stops asking the server at all. The tables are an SQLite file on the worker's own disk, and all
queries run there unchanged. Triggers note which rows were changed; a thread of its own reads their present form in one snapshot and writes it to
Postgres in one transaction. Many changes of one row become one write, and everybody at work shares a batch.

What has to hold:

* **Saved before done.** A tool runs only when the decision to run it is on the server. After a crash an agent may repeat its last model call, and
  does not repeat something that a successor cannot know of.
* **One writer.** Every batch checks in its own transaction that no other worker has taken over. One that was thought dead and is not is refused.
* **Whole transactions.** A batch never has half of one.
* **Encrypted stays encrypted**, in the file and on the server.

Tried out with 200 agents, plain unless it says otherwise, one person, calls of 2-6 s, 15 s, one run each, on one Mac. The round trip to the server is
simulated: a pause for each query, or for each batch.

| | Round trip | Calls, of what was possible | Loop delay p50 | p99 | Waiting for a save before a tool, p50 / p99 |
|---|---|---|---|---|---|
| Postgres directly | 0.5 ms | 30% | 579 ms | 1,311 ms | |
| Working copy | 0.5 ms | 99% | 0.4 ms | 10 ms | 2.4 / 16 ms |
| Working copy | 5 ms | 99% | 0.5 ms | 11 ms | 10 / 24 ms |
| Working copy, encrypted | 0.5 ms | 99% | 0.4 ms | 12 ms | 2.2 / 19 ms |

That is about 1.3 batches for each model call instead of 52 queries. (That a server 0.5 ms away stops at 30% also shows the calculation above, 150
agents, to be too hopeful: a loop that is nearly full is already slow.) In another test 92 workers were killed at any moment, each succeeded by one that
loaded from the server: of 26,185 transactions that had been confirmed none was lost, and none was there by half.

As built (`saving.py`), with the server on the same Mac and no simulated distance: 99% at 200 agents, a loop delay of 8 ms at p99, 6.5% of the time in the
database. Killed and started again with 200 agents at work, all were back after 1.7 s. A database of 1 GB (300,000 transcript rows) takes 7 s to load
from the server, 4 s if the file here can be used again, and 19 s to save the first time.

Not shown yet: several workers, what they share, and web pages that read from the server.

## What was not measured

* **The real API.** The SDK and TLS are measured, with a stand-in that answers as this test needs: no thinking blocks, retries, rate
  limits or prompt sizes of real work.
* **Sandboxes, jobs and the egress proxy** (no Docker on this machine), and **Stoa**.
* **Missions and crews:** directors, specialists, reviews, workspace copies and landings, goals. Only leads were at work;
  the orchestrator's rounds ran with no missions.
* **Compaction and succession under load:** the histories stayed below the size that is summarised.
* **Vault**: only the file key. Every key a Vault would be asked for is a network call.
* **Long runs:** each step lasted 30 s. Not seen: memory growth over hours, the WAL's size, pruning of events, the disk's
  speed (WAL with `synchronous=NORMAL`, so commits do not wait for it).
* **Linux, servers and Windows:** one Mac laptop, on a machine shared with other work.
* **Many browsers:** one live stream per person and one client asking every second; a hundred people with the app open would
  ask more.
