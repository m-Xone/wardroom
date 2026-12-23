# A tour of the Wardroom web app

The app is one window with a rail on the left (along the bottom on a phone). Everything updates live; nothing
needs a refresh. Any agent's name, anywhere, is a link to that agent.

## Two things that are always there

**Jump** (top of the rail, or `Ctrl+K` / `⌘K`, or `/` when you are not typing). Type a few letters to go to a
thread, a living agent, a role family, a page or one section of Settings, or to run an action (new thread, switch
theme, open mission control for the thread you are in). With nothing typed it opens on what needs you, then the
actions, the pages and your most recent threads.

**Needs you** (amber dot and a number, bottom of the rail; the same number is in the browser tab's title). It
counts the things that wait on you or that you should know about, in every thread that is not archived:

* a question the lead has asked you;
* a mission paused at its budget, gone quiet, or stopped on an error;
* a report that was delivered **without passing its independent check**, until you have opened the thread;
* a lead, or an agent of a running mission, that stopped on an error;
* a site a sandbox asked for in the last day and was refused, which you could allow;
* on a shared install, your agents waiting for an API key: none was saved and you need one, or yours does not work;
* an agent that the security watch has paused, or that you should look at;
* the daily spending limit being reached.

Click it for the list; each line takes you to the place where you deal with it. The same amber words appear on the
thread's row in the list and under the thread's title. Nothing has to be dismissed: an item leaves when it is dealt
with.

## Threads

*What it is for:* talking to a lead agent. Each thread is one piece of work with its own lead, files and memory.

*Look first at:* the list on the left. Each row says what its agents are doing and, in amber, whether it needs you.

*Worth knowing:*

* The number on a row is how much the lead has said since *you* last had the thread open. Reading a shared thread does not
  mark it as read for the others in it.
* When the lead hands work out, the conversation shows one block for it that updates in place. It is either a
  **solo order** (one specialist does all of it and reports to the lead) or a **crew mission** (a director plans it
  and staffs a crew). A crew's report is checked by an inspector that took no part in the work before you get it;
  the block says where that stands, and says so plainly if the report reached you without passing.
* A question from the lead comes with choices as rows and always a box for another answer.
* The panel button (top right) opens the thread's to-do list, its memory, its settings (model, tone, extra sites its
  sandboxes may reach) and its scheduled wake-ups.

## Mission control (a thread's "Mission control" button, or `M`)

*What it is for:* watching and understanding the work a thread's agents are doing.

*Look first at:* the line under the mission's title: how far it is, what it has cost against its budget, and where
its independent check stands.

*Worth knowing:*

* **Overview** reads top to bottom: the timeline of who was active when, the outcome, the independent check (when
  there is more to say than the report already does), the plan with reviews folded into the task they gate, what
  "done" was defined as, and the brief. Open a task to read what was handed in and what each reviewer said.
* A follow-up task goes to the agent that did the original and says "waiting for … to be free" until it can start.
* **Mesh** shows who talks to whom (select a line to read what passed along it; there is a table view of the same).
  **Messages** is everything agents said to each other. **Sandboxes** lists where code runs, how each is isolated
  and what it can reach; the one named `review` is read-only. **Files** is the thread's workspace.

## An agent's page (click any agent's name)

*What it is for:* seeing exactly what one agent is doing, and steering it.

*Look first at:* the sentence under its name, which says its state in words.

*Worth knowing:*

* The stream is its transcript, live. Under it you can tell it something, stop it, change its model, or ask it to
  hand its seat to a successor.
* Under its name stands how full its session is. When it is full, the earlier part gives way to a summary: the stream
  shows a line there, and **Read the summary** opens what it says. Everything above the line is still there to read.
* The side column lists who it talks to, its work (every task it held, in order), where it comes from and what it
  has cost. The links under its name go to its conversation, its mission, its posts in the feed and its family.
* A retired agent stays readable, with the testament it left, and points you to whoever holds its seat now.

## Activity

*What it is for:* what is happening right now across every thread, and what today has cost.

*Look first at:* the sentence in the header, then "On hold" if it is there: those missions are waiting for you.

## Feed

*What it is for:* the same activity read as a conversation: what agents say to each other, hand in and decide, with
replies under what they answer. Each thread is a channel. You can reply to a post, and save one to memory.

## All Hands

*What it is for:* seeing everyone at once. The button in the top-right corner of every page opens a live 3D room: each
thread is a table, its lead and crew sit around it, and you stand in the middle. A working agent glows and moves.

*Worth knowing:* drag to tilt, right-drag or Shift-drag to pan, scroll to zoom; with the keyboard, arrow keys pan,
Shift with the arrow keys tilts, and `+` / `-` zoom. A message flies from sender to recipient as it is sent (blue
between agents, white between you and a lead, an amber box for work assigned or handed in) and is listed under
*Messages*. Select an agent to see what it is doing and open its page. `Esc` leaves. Archived threads and retired
agents are not shown, and in a very large room only the 400 most relevant agents are. With "reduce motion" on,
messages light up a line instead of flying.

## Memory

*What it is for:* what agents are told when they start. Four levels: facts about you (every thread), lessons of a
role family (every thread), one thread's knowledge, and one mission's working notes.

*Worth knowing:* a lesson shows its track record (how many successors kept, revised or dropped it). You can pin a
lesson so it is never displaced, lock it so agents cannot change it, retire it, or move it to another level.

## Lineage

*What it is for:* agents of one role form a family across all threads. A new agent inherits its family's lessons and
is asked for its own when its work is done; an agent whose context grows too large hands its seat to an heir.

*Look first at:* a family's tree. Select an agent to read the testament it left and what it passed on.

## Apps

*What it is for:* web apps your agents have built and deployed on this machine: open one, read its logs, roll it
back to an earlier release.

Where several people share a Wardroom, it also says whose an app is, who can open it and what it uses. **Share** lets in others by their email
address or name, or everybody who can sign in, and decides whether the app is told who visits. Apps that others have shared with you are below your
own. No app can be opened to the internet.

## Usage

*What it is for:* seeing what the whole install spends, and how well the prompt cache works. Administrators have it, which on your own computer
is you.

*Look first at:* **Read from cache**. Agents reread their history on every step, so that share decides most of the cost. A day on which it
drops soon shows in **Spent each day**.

*Worth knowing:* costs are at list prices. **Saved** is the difference to the same tokens without a cache; it can be below zero for somebody whose
agents write to the cache and seldom read it again. There are names and numbers here and nothing about the work.
Where people sign in, **By whose credential paid** says how much went to the organization's credential and how much to each person's own API key.

## Watch

*What it is for:* agents that behave as if they were trying to get out of what they are allowed to do. Rules look at every step, a model at what stands out.

*Look first at:* the first line of each entry, which says what happened, and the second, which says how sure the model is. Open one for the details and for what was done.

*Worth knowing:*

* An agent that is **paused** makes no further model call and runs no further tool until somebody decides. A command it already started, and its background jobs, go on. *Let it go on* takes up its work where it was. *Stop its work* ends it, and files stay as they are. Where people sign in, going on takes the owner
  of the thread and an administrator; administrators see that something was found and not what it was about.
* Security work that you asked for can show up here. *It is fine* puts it away.
* A file below `.wardroom` with a passphrase in it may be a trap of the watch; it opens nothing, and you can leave it alone.
* When the watch looks at an agent, a stretch of what it did in your thread is sent to the model with the organization's credential. Findings that are only small things are shown here and not under what needs you.
* It does not replace the sandbox. A way out through a flaw in the system would leave no trace here.
* **Settings → Security watch** has what looks, how much is looked at at random, and the daily budget of the models.

## Settings

Each section has its own address (`#/settings/limits`, …), and the links at the top jump to one. The ones you are
most likely to want:

* **Model access**: how Wardroom signs in to the model. Where people sign in, an administrator also decides here whether that credential is for everybody
  who has no key of their own, or whether everybody has to bring one.
* **Your API key** (where people sign in): an Anthropic API key of your own, for agents in the threads you own. It says whether it works, and if your
  key would not go to Anthropic directly, where it would go. If that changes, your agents wait until you choose *Send it there*. A key is never shown again.
* **Model endpoint and environment**: for sending model calls through a gateway or to another deployment. The first
  line says where calls go now. Below it: Claude Code's own settings, which Wardroom can use in place (it tells you
  what it found and asks before anything changes; *Re-read* picks up an edit to the file); the base URL; the name
  each model is sent under; and named variables for the Wardroom service (a credential, a proxy, extra request
  headers). Each field and row saves on its own and takes effect on the next model call. A secret is shown only as
  "set", and can be replaced or removed. None of it reaches sandboxes or hosted apps, and no agent can see it.
* **Limits**: how much runs at once, the budget of a mission, the daily limit, and whether a crew's report is
  checked independently before it is delivered.
* **Default answers** (in Limits): whether the lead may go on with a default it named when you do not answer in time.
* **Memory and lessons**: at what size a session is summarised and how much of the latest part stays word for word, after
  how many summaries an agent hands over to a successor, and how many lessons a family keeps. A large session costs little
  per step while it is in the model's cache, and a lot to wake after an hour or more; the page says so where you set the size.
* **Sandbox**, **Network access**, **Blocked requests**: where agents run code, what that code may connect to, and
  what was refused (with one click to allow it, for every thread or for one).

## Keyboard

Single letters act only when you are not typing and no dialog is open; in a thread the message box has the cursor,
so press `Esc` first to leave it (what you typed stays). `?` shows this list in the app, and so does "Keyboard
shortcuts" in the palette.

| Keys | What it does |
|---|---|
| `Ctrl+K` / `⌘K` | Jump to a thread, an agent, a page or a setting |
| `/` | The same |
| `?` | The list of shortcuts |
| `N` | New thread |
| `G` then `T` `A` `F` `H` `M` `L` `P` `S` | Go to Threads, Activity, Feed, All Hands, Memory, Lineage, Apps, Settings |
| `M` | In a thread: mission control, and back to the conversation |
| `J` / `K` | On the Threads page: next / previous thread |
| `↑` `↓` `Home` `End` | Move through the thread list, the family list, the palette's results, a menu |
| `←` `→` | Move between tabs |
| `Enter` / `Shift+Enter` | Send the message / a new line |
| `Esc` | Close whatever is open on top: the palette, a dialog, a menu, a drawer, a slide-over panel |

## Widths and themes

The layout adapts from a wide desktop window down to a phone: below about 820 px the thread list becomes a
slide-over (the menu button), below 700 px the rail moves to the bottom. Light and dark follow your system unless you
choose one in Settings → Appearance (or with the button at the bottom of the rail).
