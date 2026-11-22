# Wardroom

A personal multi-agent system that runs on this computer.

* **Threads.** Each conversation thread has its own permanent agent, with its own memory and task list, on top of
  shared memory and notes about you.
* **Crews.** Ask for real work and it goes onto a work queue; an always-on director staffs researchers, engineers,
  architects, planners, analysts, writers, creators, reviewers, challengers and fact-checkers, who work a shared
  task queue and talk to each other.
* **Live activity.** Watch every agent in a thread work in real time; open any transcript; message or interrupt
  any agent.
* **Sandboxes.** Agents run code and experiments in gVisor-isolated containers (Python, Node, build tools).
* **Stoa.** A hosting service alongside, where agents deploy the web apps they build: `http://<app>.localhost:7800`.

Design and rationale: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Service contracts: [docs/API.md](docs/API.md).

## Run it

Wardroom runs inside WSL2 (gVisor needs Linux); Windows only needs a browser. From PowerShell in this folder:

```powershell
.\wardroom.ps1 install   # once: Docker Engine, gVisor, isolated networks + firewall, sandbox image, Python env (root inside WSL)
.\wardroom.ps1 start     # starts core (:7700) and Stoa (:7800), opens http://localhost:7700
```

Then sign in. No API key is needed:

```powershell
.\wardroom.ps1 login     # OAuth sign-in to the Claude API, done inside WSL next to the service; 'auth' shows who is signed in
```

The sign-in is stored in WSL (`~/.config/anthropic`), where the SDK reads and renews it by itself. It lasts some
weeks; when it runs out, agents stop with a notice in their thread and `login` again fixes it. Usage is billed to
the Claude Console organization you pick at sign-in (the API is billed separately from a claude.ai plan).
Alternatives, both in **Settings → Model access**: paste an OAuth token (Wardroom cannot renew a pasted one), or pass
through an API key, which takes precedence while saved. Saved secrets live in `0600` files under
`~/.local/share/wardroom/secrets`. Until some credential exists, agents stop with a clear notice and resume once it does.

Other commands: `status`, `stop`, `restart`, `logs`, `open`, `autostart` / `unautostart` (start at Windows sign-in);
`start -NoBrowser` skips opening a tab.
`.\wardroom.ps1 start -Mock` runs with a scripted offline model so you can explore the UI and the whole
queue → director → crew → review → report pipeline without spending anything.

## Check the host

Inside WSL, from this folder:

```bash
bash ops/doctor.sh       # read-only: Docker, gVisor, image, networks, firewall, Python env
bash ops/selftest.sh     # the sandbox boundary: gVisor, no privileges, internet yes, host/LAN/neighbours no
~/.local/share/wardroom/venv/bin/python core/tests/host_integration.py   # agent tools against real sandboxes + Stoa
```

To measure prompt caching on real calls (prints the per-request cache accounting the API reported; `--mission`
also runs a small real mission and measures the crew):

```powershell
.\.venv-dev\Scripts\python.exe core\tests\measure_caching.py --mission
```

## Develop

```powershell
.\.venv-dev\Scripts\python.exe -m pytest core\tests stoa\tests -q
```

The core tests drive real missions end to end on the mock provider and exercise the Claude provider against a
local fake of the Messages API. A dev virtualenv is just `python -m venv .venv-dev` plus `pip install -r
ops/requirements.txt pytest`.

To run the core alone on Windows without WSL (no sandboxes, no Stoa), from `core/`:
`$env:WARDROOM_LLM='mock'; $env:WARDROOM_HOME="$env:TEMP\wardroom-dev"; ..\.venv-dev\Scripts\python.exe -m wardroom`

## Configuration

Environment variables read at start-up (defaults in parentheses): `WARDROOM_HOME` (`~/.local/share/wardroom`),
`WARDROOM_PORT` (7700), `WARDROOM_BIND` (127.0.0.1), `WARDROOM_LLM` (`live` | `mock`), `WARDROOM_SANDBOX_RUNTIME` (`runsc`),
`WARDROOM_SANDBOX_IMAGE` (`wardroom-sandbox:latest`), `STOA_URL` (`http://127.0.0.1:7800`), `STOA_HOME`
(`~/.local/share/stoa`). Everything else (models per role, effort, concurrency limits, how agents address you)
is in the Settings page.
