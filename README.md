<p align="center"><img src="web/logo.svg" width="76" alt=""></p>
<h1 align="center">Wardroom</h1>
<p align="center"><b>Give a crew of agents something ambitious, and watch them get it done.</b><br>
It runs on your own computer: Windows, macOS or Linux.</p>

<p align="center"><img src="docs/media/demo.webp" width="1000" alt="Somebody asks for a flood-warning map. A crew forms, works side by side, reviews each other, and hands in the result."></p>

You ask for something in a sentence. A director makes a plan and staffs it with researchers, engineers, analysts, writers and whoever else it needs.
They work side by side, talk to each other, and send work back until it is good. An inspector who took no part in it checks the result against
what you asked. Then you get an answer, not a transcript.

**See it for yourself in a minute, without an API key or any cost:**

```sh
./wardroom install && ./wardroom demo        # Windows: .\wardroom.ps1 install, then .\wardroom.ps1 demo
```

The demo is three invented projects played by a scripted model. Everything but the words is the real thing, and the pictures on this page come from it.

## Everybody in one room

<p align="center"><img src="docs/media/all-hands.webp" width="900" alt="The All Hands view: three crews on lamplit decks at sea, with messages passing between them"></p>

**All Hands** shows every agent you have, live. Each crew has a deck of its own, tied to yours. The table in the middle is a chart of their work, with a
part for each task: glass is done, lamplight is being worked on. A spark between two people is a message, and you can read it. Click anybody to see what
they are doing, or to talk to them.

It is made for swarms. This is the most the room shows, 400 agents (with test data):

<p align="center"><img src="docs/media/fleet.webp" width="900" alt="Thirty-one crews with 400 agents, spread over dark water"></p>

## See the work, not just the result

<table>
<tr>
<td width="50%"><img src="docs/media/mission-control.webp" alt="Mission control: the crew's timeline, the plan, and who is doing what"></td>
<td width="50%"><img src="docs/media/mesh.webp" alt="The mesh: who talked with whom"></td>
</tr>
<tr>
<td><b>Mission control.</b> Who did what and when, the plan as it fills, what it has cost, and what each agent is doing now.</td>
<td><b>The mesh.</b> Who talks with whom. Select a line to read what was said.</td>
</tr>
</table>

## What it can do

* **Threads that remember.** Each conversation has a permanent agent of its own, with its own memory and task list, on top of what all of them know about you.
* **Crews.** Real work goes to an always-on director, who staffs it, and has it reviewed, challenged and fact-checked. Several crews can work towards one goal.
* **Agents that learn.** What a crew found out the hard way is passed on to the next agents in the same role.
* **You stay in charge.** Open any transcript, message or interrupt anybody, and set budgets that hold.
* **Sandboxes.** Agents run code in the strongest isolation your machine offers: gVisor containers at best, with weaker tiers as fallbacks ([Isolation](#isolation)).
* **A security watch.** It looks for agents that behave as if they were trying to get out of what they are allowed to do, and pauses them until you decide.
  It does not replace the sandbox.
* **Apps.** Stoa, a hosting service alongside, runs the web apps that agents build: `http://<app>.localhost:7800`.

```mermaid
flowchart LR
  You([You]) -- ask --> Lead
  Lead -- work order --> Director
  Director -- plans and staffs --> Crew["Researchers, engineers,<br>analysts, writers…"]
  Crew -- hand in --> Review["Reviewers, challengers,<br>fact-checkers"]
  Review -- send back --> Crew
  Review --> Inspector["An independent inspector"]
  Inspector -- accepted --> Lead
  Lead -- answer --> You
```

How it is built, and why: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). The services' contracts: [docs/API.md](docs/API.md).

## Quick start

`install` asks two things at most: whether Wardroom is just for you or for others too, and, if this computer has no container
program, whether agents may run code in the operating system's own sandbox. Pressing Enter gives you the usual answer each time.

Wardroom is two Python services (the core on port 7700, Stoa on 7800) and a web app; the only hard requirement is
**Python 3.11 or newer**. One launcher does everything on every OS: `.\wardroom.ps1` in PowerShell on Windows,
`./wardroom` on macOS and Linux. Both take the same commands.

Open the part for your system:

<details>
<summary><b>Windows with WSL2 (strongest isolation)</b></summary>

Everything runs inside a WSL2 distro, where Docker Engine, gVisor and a sandbox firewall can be installed; Windows
only needs a browser. Install the distro first (`wsl --install -d Ubuntu-24.04`), then run
this from PowerShell in this folder:

```powershell
.\wardroom.ps1 install -Mode wsl   # once: Docker Engine, gVisor, isolated networks + firewall, sandbox image, Python env (as root inside the distro)
.\wardroom.ps1 start               # starts core (:7700) and Stoa (:7800), opens http://localhost:7700
```

After that, every command uses the WSL install automatically: `-Mode auto`, the default, picks `wsl` when Wardroom is
installed in the distro, and each command prints the mode it chose. Use `-Distro <name>` for another distro.

</details>

<details>
<summary><b>Windows, native (no WSL)</b></summary>

```powershell
.\wardroom.ps1 install             # Python environment and data in %LOCALAPPDATA%\Wardroom; nothing needs administrator rights
.\wardroom.ps1 start
```

Needs Python 3.11+ for Windows (from [python.org](https://www.python.org/downloads/windows/)). With Docker Desktop
or Podman running, sandboxes are ordinary containers; without either, there is no sandbox. Run
`.\wardroom.ps1 doctor` to see which you have and how to improve it. If you also have a WSL install, add `-Mode native`
to use this one.

</details>

<details>
<summary><b>macOS</b></summary>

```sh
./wardroom install                 # Python environment and data in ~/Library/Application Support/Wardroom
./wardroom start
```

Needs Python 3.11+. The installer searches PATH first, then Homebrew, MacPorts, python.org, pyenv, asdf, mise, conda,
Nix and uv. To choose a specific Python, put it first on PATH: `PATH="/path/to/python/bin:$PATH" ./wardroom install`.
Docker Desktop, OrbStack, Colima and Podman all give the `container` tier. Without one of them there is no sandbox until
you turn on **basic protection** in **Settings → Sandbox**: agents then run code inside the sandbox built into macOS, with
the Python, Node, Git and compiler you have installed. The code can change only its thread's workspace, and cannot read
your other files or use the network. It is weaker than a container: a flaw in macOS could let code out, there is no limit
on processor time or disk space, the one on memory can be got around, and Apple does not support the tool it uses
(`sandbox-exec`), so an update of macOS may end it. Wardroom tries to get out of it before relying on it, and runs
nothing if that works
([details](docs/ARCHITECTURE.md#71-isolation-tiers)).
`./wardroom doctor` reports what it found.

</details>

<details>
<summary><b>Debian and Ubuntu</b></summary>

For the strongest tier (Debian 12 or newer, Ubuntu 22.04 or newer; bare metal, a VM, or WSL):

```sh
sudo bash ops/provision.sh "$USER" # once: Docker Engine, gVisor, isolated networks + firewall, sandbox image, Python env
./wardroom start                   # after logging out and in again, so your session is in the docker group
```

Or without root, at whatever tier the machine already offers (containers with Docker or Podman, a process sandbox
with bubblewrap, otherwise none):

```sh
./wardroom install
./wardroom start
```

Ubuntu 22.04 ships Python 3.10; install a newer Python beside it first. Other distributions are not provisioned by
`ops/provision.sh`, but `./wardroom install` works on them the same way.

</details>

### Sign in

No API key is needed:

```sh
./wardroom login                   # Windows: .\wardroom.ps1 login      ('auth' shows who is signed in)
```

This signs in to the Claude API with OAuth, using Anthropic's `ant` CLI. Wardroom reads and renews the sign-in
automatically. In WSL and on Linux the CLI is fetched for you into `~/.local/bin`; on macOS and native Windows
`login` uses it if it is installed and otherwise tells you where to get it. The sign-in lasts a few weeks. When it
expires, agents stop with a notice in their thread; run `login` again to fix it. Usage is billed to the Claude
Console organization you pick at sign-in (the API is billed separately from a claude.ai plan).
Alternatives, both in **Settings → Model access**: paste an OAuth token (Wardroom cannot renew a pasted one), or save an
API key, which takes precedence over OAuth. Saved secrets live in files under `secrets` in the data
directory (mode `0600` on macOS and Linux; on Windows they rely on the permissions of your profile folder). Without
a credential, agents stop with a notice and resume once you add one.

### Everyday commands

`status`, `stop`, `restart`, `logs`, `open`, `doctor`. `start --no-browser` (PowerShell: `start -NoBrowser`) skips
opening a tab; `./wardroom start --foreground` stays attached to the terminal.
`demo` opens a sample workspace with three invented projects, in a data folder of its own.
`start --mock` (PowerShell: `start -Mock`) runs your own install with a scripted offline model, so you can explore the UI and the
whole queue → director → crew → review → report pipeline without spending anything.
`./wardroom restore` lists the copies of the database that are made before each upgrade and kept for 30 days, and
`./wardroom restore <name>` goes back to one (Windows: `python ops\wardroomctl.py restore`; with WSL, run `./wardroom
restore` inside the distro). An older Wardroom refuses a database that a newer one has upgraded.
On Windows, `.\wardroom.ps1 autostart` / `unautostart` starts Wardroom when you sign in.

## Isolation

Agents write and run code, and what they read can influence it, so that code runs in a sandbox. Wardroom uses the
strongest tier your machine offers. `doctor`, `status` and the Settings page show which one that is and how to improve
it:

| Tier | What stands between agent code and your computer | Where you get it |
|---|---|---|
| `gvisor` | A container under gVisor: a user-space kernel answers the code's system calls instead of the host kernel | Linux with Docker Engine and gVisor: `ops/provision.sh` on Debian/Ubuntu, including inside WSL2 |
| `container` | An ordinary container | Docker Engine or Desktop, OrbStack, Colima or Podman, on any OS |
| `process` | A bubblewrap process sandbox | Linux with bubblewrap and no container engine |
| `basic` | The sandbox built into macOS, with no network and only the workspace writable. Weaker than a container | macOS without a container engine, after you turn it on in Settings |
| `off` | Nothing: no sandbox is available | anywhere, when none of the above is installed or allowed |

No configuration is needed: Wardroom still runs, at a lower tier, on a machine without containers or VMs.
Stoa follows the same idea for the apps it hosts: gVisor when the engine has it, the engine's default runtime
otherwise, and static apps only when there is no engine. On macOS and Windows hosts Stoa reaches app containers
through loopback ports the engine publishes, and temporary previews of a sandbox port are not available (deployed
apps are).

## Where data lives

| OS | Wardroom (database, thread workspaces, saved credentials, logs, Python env) | Stoa (apps, releases, token) |
|---|---|---|
| Linux, and inside WSL | `~/.local/share/wardroom` | `~/.local/share/stoa` |
| macOS | `~/Library/Application Support/Wardroom` | `~/Library/Application Support/Stoa` |
| Windows (native) | `%LOCALAPPDATA%\Wardroom` | `%LOCALAPPDATA%\Stoa` |

`WARDROOM_HOME` and `STOA_HOME` move them.

## Check the host

`./wardroom doctor` (`.\wardroom.ps1 doctor`) works everywhere: OS, Python, data directory, ports, container
engine, isolation tier, credentials, and one line per problem with its fix. It exits non-zero only when Wardroom
cannot start at all.

On a host provisioned with `ops/provision.sh` (inside the distro, for WSL), three deeper checks exist:

```bash
bash ops/doctor.sh       # read-only: Docker, gVisor, image, networks, firewall, Python env
bash ops/selftest.sh     # the sandbox boundary: gVisor, no privileges, internet yes, host/LAN/neighbours no
~/.local/share/wardroom/venv/bin/python core/tests/host_integration.py   # agent tools against real sandboxes + Stoa
```

To measure prompt caching on real calls (prints the per-request cache accounting the API reported; `--mission`
also runs a small real mission and measures the crew), with a dev virtualenv as below:

```powershell
.\.venv-dev\Scripts\python.exe core\tests\measure_caching.py --mission
```

## Develop

```powershell
.\.venv-dev\Scripts\python.exe -m pytest core\tests stoa -q
```

A dev virtualenv is just `python -m venv .venv-dev` plus `pip install -r ops/requirements.txt pytest` (on macOS
and Linux the interpreter is `.venv-dev/bin/python`). The core tests drive real missions end to end on the mock
provider and exercise the Claude provider against a local fake of the Messages API; the launcher tests start and
stop both services for real on throwaway ports, and need no container engine.

`python ops/dev-mock.py` runs a throwaway core for UI work: scripted model, no sandboxes, no Stoa, an empty data
folder under the system temp directory, on port 7711.

## Sharing one install

An organization can run one Wardroom for everybody, with its own sign-in: `./wardroom install --for others` asks for what it needs and
tries each part, and [docs/SHARED.md](docs/SHARED.md) explains it. Administrators cannot read anybody's work, except through
[supervised access](docs/SHARED.md#supervised-access): a second process, two people's security keys, a log outside Wardroom, and
everybody concerned told. It is not ready for real use yet; that page says what is missing.

## Configuration

Environment variables read at start-up (defaults in parentheses): `WARDROOM_HOME` and `STOA_HOME` (see
[Where data lives](#where-data-lives)), `WARDROOM_PORT` (7700), `WARDROOM_BIND` (127.0.0.1), `WARDROOM_LLM`
(`live` | `mock`), `WARDROOM_SANDBOX_IMAGE` (`wardroom-sandbox:latest`), `WARDROOM_DOCKER` (`docker`), `STOA_PORT`
(7800), `STOA_URL` and `STOA_PUBLIC_URL` (derived from `STOA_PORT` by the launcher), `STOA_RUNTIME` (`auto`: gVisor
if the engine has it, else its default runtime; a runtime named here is required, never substituted),
`STOA_PUBLISH` (`1` on macOS and Windows and with Podman, else `0`: reach app containers through published
loopback ports), `STOA_DOCKER` (`docker`, or `podman` when only that is installed), and `WARDROOM_PYTHON` (make the
launcher run the services with this interpreter instead of the virtualenv it would create). The rest of Stoa's
variables are in [stoa/README.md](stoa/README.md). Everything else (models per role, effort, concurrency limits,
how agents address you) is in the Settings page.

`WARDROOM_ENCRYPTION=file` encrypts what is in the database, with a key kept in the data directory (`keys`); see
[docs/SHARED.md](docs/SHARED.md#encryption). It protects a database that is copied or backed up without that folder. Lose the folder, and
nothing can be read again.

To send model calls through a gateway or to another deployment, use **Settings → Model endpoint and environment**
rather than the service's start-up environment: a base URL, the name each model goes by there, and named variables
for the service (`ANTHROPIC_AUTH_TOKEN`, `HTTPS_PROXY`, `ANTHROPIC_CUSTOM_HEADERS`, …), all in force from the next
model call with no restart. If Claude Code is already set up that way on this machine, the same section can use the
`env` of its `~/.claude/settings.json` in place: it shows what it found and asks first. (Inside WSL, Claude Code's
settings are usually on the Windows side; the section lists the files it finds under `/mnt` for you to pick.) The
variables are kept in `secrets/env.json` in the data directory, with the saved credentials.
