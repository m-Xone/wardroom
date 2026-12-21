"""Which sandbox this machine can offer.

Wardroom runs agent code at the strongest isolation tier the machine has, and says which one that is:

  gvisor     a container whose syscalls are served by a user-space kernel (runsc), or by whatever other runtime
             WARDROOM_SANDBOX_RUNTIME names (a microVM runtime such as kata-fc counts here)
  container  an ordinary container under the engine's default runtime, with the same hardening flags
  process    one bubblewrap namespace sandbox per command: Linux only, no network, the host's own toolchain
  basic      the operating system's own sandbox on Windows and macOS (basic.py): only if the user has turned it on
  off        no code execution at all

`detect()` picks the tier. WARDROOM_SANDBOX_MODE=auto takes the strongest that works; any other value forces that
tier, and a forced tier that does not work means `off` with the reason, never a quietly different one. There is
no tier that runs agent code directly on the host, and nothing here can be configured into one.
"""
from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable

from . import basic
from .sandbox_backends import BWRAP_ENV, CONTAINER_MODES, Engine, bwrap_args, kill as _kill, last_line as _last, \
    parse_json as _json

if TYPE_CHECKING:
    from .config import Config

MODES = ("auto", "gvisor", "container", "process", "basic", "off")

# ====================================================================== detection

@dataclass
class EngineFacts:
    engine: Engine | None = None
    problem: str = ""                 # why no engine can be used; '' means it is up
    state: str = "missing"            # missing | down | up
    runtimes: frozenset = frozenset()
    default_runtime: str = ""
    cpus: int = 0
    image_problem: str = ""
    direct: bool = False              # the firewalled bridge (provisioned Linux) is there


@dataclass
class Detection:
    requested: str                    # WARDROOM_SANDBOX_MODE as configured
    mode: str                         # the tier in force: gvisor | container | process | basic | off
    detail: str
    isolation: str
    improve: str = ""
    host: str = "linux"               # where the core runs: linux | darwin | win32
    engine: Engine | None = None
    runtime: str = ""
    cpus: int = 4
    direct_available: bool = False
    bwrap: str | None = None
    notes: dict = field(default_factory=dict)       # tier -> why it was not used
    basic: basic.Ready | None = None
    basic_on: bool = False            # the user has turned it on, whether or not it is what is used

    @property
    def available(self) -> bool:
        return self.mode != "off"

    @property
    def reduced(self) -> bool:
        return self.mode != "gvisor"

    @property
    def network_modes(self) -> list[str]:
        return {"gvisor": ["egress", "none"], "container": ["egress", "none"], "process": ["none"], "basic": ["none"]}.get(self.mode, [])


def report(d: Detection, image: str, egress: dict) -> dict:
    """The probe result as the API and `python -m wardroom.sandbox_probe` present it (docs/API.md, Settings.sandbox)."""
    return {"available": d.available, "runtime": d.runtime, "image": image, "detail": d.detail,
            "mode": d.mode, "configured": d.requested, "engine": d.engine.kind if d.engine else None,
            "isolation": d.isolation, "reduced": d.reduced, "improve": d.improve,
            "network_modes": d.network_modes, "egress": egress,
            "basic": {"possible": d.host in basic.SYSTEMS and d.mode in ("basic", "off"), "on": d.basic_on, "problem": d.notes.get("basic", "") if d.basic_on else ""}}


def _host(platform: str) -> str:
    return "win32" if platform.startswith(("win", "cygwin", "msys")) else "darwin" if platform == "darwin" else "linux"


OS_NAME = {"linux": "Linux", "darwin": "macOS", "win32": "Windows"}
PLAIN_RUNTIMES = {"runc", "crun", "youki", "runj", "io.containerd.runc.v2"}      # these are the `container` tier


async def _engine_facts(cfg: "Config", host: str, which: Callable) -> EngineFacts:
    binary = cfg.docker
    if binary == "docker" and not which("docker"):
        binary = which("podman") or binary          # WARDROOM_DOCKER left at its default, and only Podman is installed
    engine = Engine(binary)
    rc, out, err = await engine.run("--version", timeout=10)
    if rc != 0:
        return EngineFacts(problem=f"no container engine was found ({_last(err) or binary + ' could not be run'})")
    engine.kind = "podman" if "podman" in out.lower() else "docker"
    rc, out, err = await engine.run("info", "--format", "{{json .}}", timeout=15)
    info = _json(out)
    if rc != 0 or not isinstance(info, dict) or info.get("ServerErrors"):
        errors = info.get("ServerErrors") if isinstance(info, dict) else None
        reason = _last(err) or (str(errors[0])[:300] if isinstance(errors, list) and errors else "no answer")
        return EngineFacts(state="down", problem=f"{engine.kind} is installed but its engine is not running or "
                                                 f"cannot be reached ({reason})")
    facts = EngineFacts(engine=engine, state="up")
    if engine.kind == "podman":
        node = info.get("host") if isinstance(info.get("host"), dict) else {}
        oci = node.get("ociRuntime") if isinstance(node.get("ociRuntime"), dict) else {}
        facts.default_runtime = str(oci.get("name") or "")
        facts.cpus = node.get("cpus") if type(node.get("cpus")) is int else 0
        names = {facts.default_runtime} - {""}
        # Podman has no list of registered runtimes to ask for. It resolves well-known names (runsc, kata, ...)
        # to binaries on the host, so a runtime counts as there when its binary is.
        if host == "linux" and which(cfg.sandbox_runtime):
            names.add(cfg.sandbox_runtime)
        facts.runtimes = frozenset(names)
    else:
        runtimes = info.get("Runtimes")
        facts.runtimes = frozenset(runtimes) if isinstance(runtimes, dict) else frozenset()
        facts.default_runtime = str(info.get("DefaultRuntime") or "")
        facts.cpus = info.get("NCPU") if type(info.get("NCPU")) is int else 0
    rc, _, _ = await engine.run("image", "inspect", cfg.sandbox_image, "--format", "{{.Id}}", timeout=15)
    if rc != 0:
        facts.image_problem = (f"the sandbox image {cfg.sandbox_image} has not been built (build it with: "
                               f"{engine.kind} build -t {cfg.sandbox_image} ops/sandbox)")
    if cfg.egress_direct is not None:
        facts.direct = cfg.egress_direct
    elif host == "linux":
        # Provisioning (ops/provision.sh) creates this bridge and the firewall that makes it safe to route from.
        rc, _, _ = await engine.run("network", "inspect", cfg.sandbox_network, "--format", "{{.Name}}", timeout=15)
        facts.direct = rc == 0
    return facts


def _container_problem(tier: str, cfg: "Config", facts: EngineFacts) -> str:
    if facts.problem:
        return facts.problem
    if tier == "gvisor":
        if cfg.sandbox_runtime.rsplit("/", 1)[-1] in PLAIN_RUNTIMES:
            # Naming an ordinary runtime must not earn the top tier's label: that would report a plain container
            # as something stronger than it is.
            return (f"WARDROOM_SANDBOX_RUNTIME is '{cfg.sandbox_runtime}', an ordinary container runtime that adds "
                    "no isolation of its own")
        if cfg.sandbox_runtime not in facts.runtimes:
            return f"the '{cfg.sandbox_runtime}' runtime is not registered with {facts.engine.kind}"
    return facts.image_problem


async def _probe_bwrap(host: str, which: Callable) -> tuple[str | None, str]:
    """(path, '') when bubblewrap can really build a sandbox here, else (None, why not)."""
    if host != "linux":
        return None, "the process sandbox (bubblewrap) exists only on Linux"
    bwrap = which("bwrap")
    if not bwrap:
        return None, "bubblewrap (bwrap) is not installed"
    scratch = tempfile.mkdtemp(prefix="wardroom-bwrap-")
    try:
        proc = await asyncio.create_subprocess_exec(
            *bwrap_args(bwrap, scratch), "true", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=dict(BWRAP_ENV))
        try:
            _, err = await asyncio.wait_for(proc.communicate(), 15)
        except asyncio.TimeoutError:
            _kill(proc)
            return None, "bubblewrap did not answer"
        if proc.returncode != 0:
            return None, (f"bubblewrap is installed but cannot create a sandbox here ({_last(err.decode('utf-8', 'replace'))}); "
                          "unprivileged user namespaces are probably restricted on this system")
    except (OSError, NotImplementedError, ValueError) as e:
        return None, f"bubblewrap could not be run ({e})"
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return bwrap, ""


def no_sandbox(requested: str, host: str, detail: str, improve: str, notes: dict | None = None) -> Detection:
    return Detection(requested=requested, mode="off", detail=detail, improve=improve, host=host, notes=notes or {},
                     isolation="No sandbox is available, so agents cannot run code on this machine; file tools, "
                               "web tools and everything else still work.")


async def detect(cfg: "Config", *, host: str | None = None, which: Callable = shutil.which, basic_on: bool = False) -> Detection:
    d = await _detect(cfg, host, which, basic_on)
    d.basic_on = basic_on
    return d


async def _detect(cfg: "Config", host: str | None, which: Callable, basic_on: bool) -> Detection:
    """Work out which tier is in force. `host` and `which` are parameters so tests can stand in for another OS."""
    host = _host(host or sys.platform)
    requested = cfg.sandbox_mode
    if requested not in MODES:
        return no_sandbox(requested, host, f"WARDROOM_SANDBOX_MODE is '{requested}', which is not one of "
                    f"{', '.join(MODES)}. No sandbox runs until that is corrected.",
                    "Set WARDROOM_SANDBOX_MODE to auto, or to the tier you want.")
    if requested == "off":
        return no_sandbox(requested, host, "Code execution is switched off on this machine (WARDROOM_SANDBOX_MODE=off).",
                    "Set WARDROOM_SANDBOX_MODE=auto to use the strongest sandbox this machine has.")
    facts = await _engine_facts(cfg, host, which) if requested in ("auto", "gvisor", "container") else EngineFacts()
    notes: dict[str, str] = {}
    for tier in (("gvisor", "container", "process", "basic") if requested == "auto" else (requested,)):
        bwrap = None
        if tier == "basic":
            if not basic_on:                    # forced or not: turning it on is the user's own decision
                notes[tier] = "basic protection has not been turned on in Settings" if host in basic.SYSTEMS else "basic protection does not exist for this system"
                continue
            ready, problem = await basic.check(cfg, host)
            if ready:
                return _basic(requested, host, ready, notes)
        elif tier == "process":
            bwrap, problem = await _probe_bwrap(host, which)
        else:
            problem = _container_problem(tier, cfg, facts)
        if not problem:
            return _describe(tier, requested, host, cfg, facts, bwrap, notes)
        notes[tier] = problem
    if requested != "auto":
        return no_sandbox(requested, host, f"WARDROOM_SANDBOX_MODE={requested} is set, but {notes[requested]}. Wardroom "
                    "does not fall back to a different sandbox while a mode is forced.",
                    "Fix that, or set WARDROOM_SANDBOX_MODE=auto to use the strongest sandbox this machine has.", notes)
    engine_hint = ("Start the container engine" if facts.state == "down" else
                   "Build the sandbox image" if facts.state == "up" else
                   "Install Docker Engine or Podman and build the sandbox image (ops/provision.sh sets up Docker with "
                   "gVisor)" if host == "linux" else
                   "Install and start Docker Desktop, OrbStack, Colima or Podman, then build the sandbox image")
    improve = engine_hint + (", or install bubblewrap for a basic process sandbox." if host == "linux" else
                             ". Without one, you can turn on basic protection below." if host in basic.SYSTEMS and not basic_on else ".")
    return no_sandbox(requested, host, f"No sandbox can run here. Containers: {notes['container']}. "
                f"Process sandbox: {notes['process']}." + (f" Basic protection: {notes['basic']}." if host in basic.SYSTEMS else ""), improve, notes)


def _basic(requested: str, host: str, ready: basic.Ready, notes: dict) -> Detection:
    return Detection(requested=requested, mode="basic", host=host, basic=ready, runtime=ready.runtime, notes=notes,
                     isolation=f"Basic protection: each command runs in the sandbox built into {OS_NAME[host]}. It can write only the thread's workspace, and cannot read your "
                               "other files or use the network. It shares this computer's system, so it is weaker than a container.",
                     detail=f"{ready.runtime}, checked just now by trying to get out of it. Programs found inside: "
                            + (", ".join(f"{n} {v}".strip() for n, v in ready.tools.items()) or "none") + ".",
                     improve="Install and start Docker Desktop, OrbStack, Colima or Podman, then build the sandbox image, for containers and network access.")


def _describe(tier: str, requested: str, host: str, cfg: "Config", facts: EngineFacts, bwrap: str | None,
              notes: dict) -> Detection:
    engine = facts.engine
    kind = engine.kind if engine else ""
    image = f"image {cfg.sandbox_image}"
    if tier == "gvisor":
        runtime = cfg.sandbox_runtime
        if runtime.rsplit("/", 1)[-1].startswith("runsc"):
            isolation = ("Sandboxes are containers whose system calls are served by gVisor's user-space kernel "
                         "(runsc) instead of this machine's kernel.")
        else:
            isolation = (f"Sandboxes are containers run by the '{runtime}' runtime, which WARDROOM_SANDBOX_RUNTIME "
                         "selects in place of gVisor.")
        detail, improve = f"{kind} with the {runtime} runtime; {image}", ""
    elif tier == "container":
        runtime = facts.default_runtime or "default"
        if host == "linux":
            isolation = (f"Sandboxes are ordinary {kind} containers with capabilities dropped and resource limits. "
                         "They share this machine's Linux kernel, which is a weaker boundary than gVisor.")
            improve = ("Install gVisor (runsc) and register it with Docker to run sandboxes under a user-space kernel; "
                       "ops/provision.sh does both." if kind == "docker" else
                       "Install gVisor (runsc) so that Podman can run sandboxes under a user-space kernel.")
        else:
            isolation = (f"Sandboxes are ordinary {kind} containers with capabilities dropped and resource limits, "
                         f"inside the container engine's Linux virtual machine, which separates them from {OS_NAME[host]}.")
            improve = ""
        detail = f"{kind} with its default runtime ({runtime}); {image}."
        if "gvisor" in notes:
            detail += f" Not used: gVisor, because {notes['gvisor']}."
    else:
        runtime = "bwrap"
        isolation = ("Each command runs in a bubblewrap namespace sandbox with no network, a read-only view of this "
                     "machine's system directories, this machine's own toolchain, and only the thread workspace "
                     "writable. It shares this machine's kernel.")
        detail = f"bubblewrap ({bwrap}); no container image, so commands use the programs installed on this machine."
        if "container" in notes:
            detail += f" Not used: containers, because {notes['container']}."
        improve = ("Build the sandbox image to get container isolation and network access."
                   if facts.state == "up" else
                   "Start the container engine to get container isolation and network access."
                   if facts.state == "down" else
                   "Install Docker Engine or Podman and build the sandbox image to get container isolation and "
                   "network access.")
    if requested != "auto" and tier != "gvisor":
        improve = (f"WARDROOM_SANDBOX_MODE={requested} forces this tier; set it to auto to use a stronger one "
                   "whenever this machine has it.")
    return Detection(requested=requested, mode=tier, detail=detail, isolation=isolation, improve=improve, host=host,
                     engine=engine if tier in CONTAINER_MODES else None, runtime=runtime,
                     cpus=max(1, min(4, facts.cpus)) if facts.cpus else 4,
                     direct_available=facts.direct if tier in CONTAINER_MODES else False, bwrap=bwrap, notes=notes)
