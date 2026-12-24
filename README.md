# Wardroom

A personal multi-agent system that runs on your own computer: Windows, macOS, or Debian/Ubuntu Linux.

* **Threads.** Each conversation thread has its own permanent agent, with its own memory and task list, on top of
  shared memory and notes about you.
* **Crews.** Ask for real work and it goes onto a work queue; an always-on director staffs researchers, engineers,
  architects, planners, analysts, writers, creators, reviewers, challengers and fact-checkers, who work a shared
  task queue and talk to each other.
* **Live activity.** Watch every agent in a thread work in real time; open any transcript; message or interrupt
  any agent.
* **Sandboxes.** Agents run code and experiments in sandboxes (Python, Node, build tools), isolated as strongly as
  the machine allows: gVisor containers at best, with weaker tiers as fallbacks (see [Isolation](#isolation)).
* **A security watch.** Looks for agents that behave as if they were trying to get out of what they are allowed to do, and pauses them until
  you decide. It does not replace the sandbox.
* **Stoa.** A hosting service alongside, where agents deploy the web apps they build: `http://<app>.localhost:7800`.

Design and rationale: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Service contracts: [docs/API.md](docs/API.md).

## Quick start

`install` asks two things at most: whether Wardroom is just for you or for others too, and, if this computer has no container
program, whether agents may run code in the operating system's own sandbox. Pressing Enter gives you the usual answer each time.

Wardroom is two Python services (the core on port 7700, Stoa on 7800) and a web app; the only hard requirement is
**Python 3.11 or newer**. One launcher does everything on every OS: `.\wardroom.ps1` in PowerShell on Windows,
`./wardroom` on macOS and Linux. Both take the same commands.

### Windows with WSL2 (strongest isolation)

Everything runs inside a WSL2 distro, where Docker Engine, gVisor and a sandbox firewall can be installed; Windows
only needs a browser. Install the distro first (`wsl --install -d Ubuntu-24.04`), then run
this from PowerShell in this folder:

```powershell
.\wardroom.ps1 install -Mode wsl   # once: Docker Engine, gVisor, isolated networks + firewall, sandbox image, Python env (as root inside the distro)
.\wardroom.ps1 start               # starts core (:7700) and Stoa (:7800), opens http://localhost:7700
```

After that, every command uses the WSL install automatically: `-Mode auto`, the default, picks `wsl` when Wardroom is
installed in the distro, and each command prints the mode it chose. Use `-Distro <name>` for another distro.

### Windows, native (no WSL)

```powershell
.\wardroom.ps1 install             # Python environment and data in %LOCALAPPDATA%\Wardroom; nothing needs administrator rights
.\wardroom.ps1 start
```

Needs Python 3.11+ for Windows (from [python.org](https://www.python.org/downloads/windows/)). With Docker Desktop
or Podman running, sandboxes are ordinary containers; without either, there is no sandbox. Run
`.\wardroom.ps1 doctor` to see which you have and how to improve it. If you also have a WSL install, add `-Mode native`
to use this one.

### macOS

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

### Debian and Ubuntu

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
`start --mock` (PowerShell: `start -Mock`) runs with a scripted offline model, so you can explore the UI and the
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
