"""Egress policy: what a sandbox may reach on the network, and the machinery that enforces it.

The policy is the user's. It is a global setting plus a per-thread list of extra hosts, changed only through the
settings API; no agent tool reaches it (the same principle as spending ceilings).

  allowlist   a sandbox reaches only listed hosts (exact names, or *.example.com for subdomains) on the listed
              ports. A built-in list of package registries is included unless the user switches it off.
  public      a sandbox reaches any public host. Private, loopback, link-local, CGNAT and metadata addresses
              are refused in both modes.

Enforcement. Domain rules cannot be written as IP rules, so a sandbox under this policy is started on an
internal container network (`wardroom-int`) that routes nowhere, and the only thing on it besides sandboxes is
one forward proxy (`ops/egress/proxy.py`, in the container `wardroom-egress`). This module writes the policy file
the proxy reads, keeps that container running, and tails the proxy's decision log into the database. The one
exception is `public` mode on a provisioned Linux host, where the firewalled bridge (`ops/firewall.sh`) already
gives exactly "public only" and sandboxes use it directly.

If the proxy or its network cannot be set up, a sandbox that needs them is not created. Nothing here ever gives
a sandbox a direct route as a substitute.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import time
from pathlib import Path
from typing import Any, TYPE_CHECKING

from .config import REPO_ROOT
from .db import ADMINS, EVERYONE, dumps
from .sandbox_backends import CONTAINER_MODES, Engine, SandboxError, container_user, host_path, last_line, parse_json

if TYPE_CHECKING:
    from .app import App
    from .sandbox import Sandboxes
    from .sandbox_detect import Detection

# Package ecosystems, so that installs work out of the box in allowlist mode.
DEFAULT_ALLOW = ("pypi.org", "files.pythonhosted.org", "registry.npmjs.org", "registry.yarnpkg.com", "nodejs.org",
                 "github.com", "api.github.com", "codeload.github.com", "objects.githubusercontent.com",
                 "raw.githubusercontent.com", "crates.io", "static.crates.io", "index.crates.io",
                 "proxy.golang.org", "sum.golang.org")
DEFAULT_PORTS = (80, 443)
POLICY_MODES = ("allowlist", "public")
MAX_DOMAINS, MAX_PORTS = 200, 20
LOG_KEEP = 5000

INT_NETWORK = "wardroom-int"
INT_SUBNET = "10.87.32.0/20"
INT_BRIDGE = "wrdint0"
PROXY_CONTAINER = "wardroom-egress"
PROXY_IP = "10.87.32.2"
PROXY_PORT = 3128
PROXY_URL = f"http://{PROXY_IP}:{PROXY_PORT}"
PROXY_SOURCE = REPO_ROOT / "ops" / "egress" / "proxy.py"
# Addresses handed to proxied sandboxes. Fixed per sandbox, because the address is how the proxy knows the caller.
CLIENT_FIRST = int(ipaddress.IPv4Address("10.87.32.16"))
CLIENT_LAST = int(ipaddress.IPv4Address("10.87.47.250"))
RESOLV_STUB = "# Wardroom: this sandbox has no DNS of its own. Names are resolved by the egress proxy.\n"
PROXY_FAILED = ("the egress proxy could not be started ({why}). Sandboxes with network access cannot be created "
                "until that is fixed; a sandbox is never given a direct route instead. A sandbox created with "
                "network 'none' still works.")

_DOMAIN = re.compile(r"^(?:\*\.)?(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def proxy_env() -> tuple[str, ...]:
    """The environment that points a sandbox's programs at the proxy."""
    env = {name: PROXY_URL for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")}
    env.update(NO_PROXY="localhost,127.0.0.1", no_proxy="localhost,127.0.0.1", NODE_USE_ENV_PROXY="1")
    return tuple(f"{k}={v}" for k, v in env.items())


def validate_domains(value: object, what: str = "allow") -> list[str]:
    """Lower-cased, de-duplicated host patterns: `example.com`, `*.example.com`, or a public IP address."""
    if not isinstance(value, list):
        raise ValueError(f"'{what}' must be a list of host names")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"'{what}' must be a list of host names")
        name = item.strip().lower()
        if not name:
            continue
        if name.endswith(".") and not name.endswith(".."):
            name = name[:-1]
        try:
            address = ipaddress.ip_address(name[1:-1] if name.startswith("[") and name.endswith("]") else name)
        except ValueError:
            address = None
        if address is not None:
            if not address.is_global or address.is_multicast:
                raise ValueError(f"'{item}' is a private, loopback, link-local or reserved address; sandboxes can never reach those")
            name = str(address)
        elif not _DOMAIN.match(name):
            raise ValueError(f"'{item[:80]}' is not a host this list accepts. Use a name like example.com, or "
                             "*.example.com for its subdomains (no scheme, port or path)")
        if name not in out:
            out.append(name)
    if len(out) > MAX_DOMAINS:
        raise ValueError(f"'{what}' may hold at most {MAX_DOMAINS} hosts")
    return out


def validate_ports(value: object) -> list[int]:
    if not isinstance(value, list) or not value:
        raise ValueError("'ports' must be a non-empty list of port numbers")
    for port in value:
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError(f"'{port}' is not a port number (1-65535)")
    ports = sorted(set(value))
    if len(ports) > MAX_PORTS:
        raise ValueError(f"'ports' may hold at most {MAX_PORTS} ports")
    return ports


def host_listed(host: str, allow: list[str]) -> bool:
    """The proxy's matching rule, for telling the user whether a blocked host is covered by now."""
    host = host.lower().rstrip(".")
    return any(host == entry or (entry.startswith("*.") and host.endswith(entry[1:])) for entry in allow)


def proxy_create_args(*, engine: str, image: str, user: str, rev: str, bin_dir: Path, policy_dir: Path, log_dir: Path,
                      dns: tuple[str, ...] = ()) -> list[str]:
    """Arguments that create (not yet start) the proxy container. It runs our code, not agent code, so it uses the
    engine's default runtime; it is attached to the internal network before it is started."""
    args = ["create", "--name", PROXY_CONTAINER, "--hostname", PROXY_CONTAINER,
            "--network", "podman" if engine == "podman" else "bridge",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "256", "--memory", "256m", "--restart", "unless-stopped",
            "--user", user]
    if engine == "podman":
        args += ["--userns=keep-id"]
    args += ["--label", "wardroom.egress=proxy", "--label", f"wardroom.egress.rev={rev}",
             "-v", f"{host_path(bin_dir)}:/opt/egress:ro", "-v", f"{host_path(policy_dir)}:/policy:ro",
             "-v", f"{host_path(log_dir)}:/log"]
    for server in dns:
        args += ["--dns", server]
    return args + [image, "python3", "-I", "/opt/egress/proxy.py", "--listen", f"{PROXY_IP}:{PROXY_PORT}",
                   "--policy", "/policy/policy.json", "--log", "/log/egress.jsonl"]


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    for attempt in range(6):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:          # Windows: a reader has the old file open for a moment
            if attempt == 5:
                raise
            time.sleep(0.05)


class Egress:
    def __init__(self, app: "App", sandboxes: "Sandboxes"):
        self.app, self.cfg, self.sandboxes = app, app.cfg, sandboxes
        self.dir = self.cfg.home / "egress"
        self.policy_dir, self.log_dir, self.bin_dir = self.dir / "policy", self.dir / "log", self.dir / "bin"
        self.policy_path = self.policy_dir / "policy.json"
        self.log_path = self.log_dir / "egress.jsonl"
        self.settle = 0.5                 # seconds to let a freshly started proxy fall over before trusting it
        self._policy_text: str | None = None
        self._policy_version = 0
        self._proxy_lock = asyncio.Lock()
        self._proxy_ok = 0.0
        self._last_tail = 0.0
        self._cursor: dict | None = None
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ the policy
    def settings(self) -> dict:
        raw = self.app.db.get_setting("egress", {})
        raw = raw if isinstance(raw, dict) else {}
        ports = [p for p in raw.get("ports") or [] if type(p) is int and 1 <= p <= 65535]
        return {"mode": raw.get("mode") if raw.get("mode") in POLICY_MODES else None,
                "allow": [a for a in raw.get("allow") or [] if isinstance(a, str)],
                "ports": ports or list(DEFAULT_PORTS),
                "use_defaults": raw.get("use_defaults") is not False}

    def thread_allow(self, thread_id: str | None) -> list[str]:
        raw = self.app.db.val("SELECT settings FROM threads WHERE id=?", thread_id) if thread_id else None
        try:
            allow = json.loads(raw).get("egress_allow") if raw else None
        except (ValueError, AttributeError):
            allow = None
        return [a for a in allow if isinstance(a, str)] if isinstance(allow, list) else []

    def allow_list(self, thread_id: str | None = None) -> list[str]:
        """Everything a sandbox of this thread may reach in allowlist mode: defaults, the user's list, the thread's."""
        s = self.settings()
        return list(dict.fromkeys((list(DEFAULT_ALLOW) if s["use_defaults"] else []) + s["allow"] + self.thread_allow(thread_id)))

    def facts(self, d: "Detection | None" = None) -> dict:
        """The policy in force on this machine. With nothing known about the machine yet, the strict reading."""
        d = d if d is not None else self.sandboxes.cached()
        s = self.settings()
        direct = bool(d and d.mode in CONTAINER_MODES and d.direct_available)
        default_mode = "public" if direct else "allowlist"
        mode = s["mode"] or default_mode
        if d is None or d.mode == "off":
            enforced, detail = "none", "No sandbox can run on this machine, so there is no sandbox network for this policy to govern."
        elif d.mode in ("process", "basic"):
            enforced, detail = "none", f"The {'process sandbox' if d.mode == 'process' else 'basic protection'} on this machine has no network at all, whatever this policy says."
        elif mode == "public" and direct:
            enforced, detail = "firewall", ("Sandboxes reach the internet directly over the firewalled bridge "
                                            "(ops/firewall.sh), which drops traffic to this machine and to private networks.")
        elif mode == "public":
            enforced, detail = "proxy", ("Sandboxes have no route except Wardroom's egress proxy, which lets them reach "
                                         "any public host over HTTP and HTTPS and refuses private, loopback, "
                                         "link-local and metadata addresses.")
        else:
            enforced, detail = "proxy", ("Sandboxes have no route except Wardroom's egress proxy, which lets them reach "
                                         f"only the listed hosts, on ports {', '.join(map(str, s['ports']))}, over HTTP and HTTPS.")
        return {"mode": mode, "configured_mode": s["mode"], "default_mode": default_mode, "direct_available": direct,
                "enforced_by": enforced, "detail": detail}

    def route(self, d: "Detection", network: str) -> str:
        """How a sandbox on this machine is wired: 'none', 'direct' (the firewalled bridge) or 'proxy'.
        'direct' has exactly one way to happen: the policy is public AND the firewalled bridge is there."""
        if network == "none" or d.mode not in CONTAINER_MODES:
            return "none"
        return "direct" if self.facts(d)["enforced_by"] == "firewall" else "proxy"

    async def describe(self) -> dict:
        """The `egress` object of GET /api/settings."""
        s = self.settings()
        return {**self.facts(await self.sandboxes.detection()), "defaults": list(DEFAULT_ALLOW),
                "use_defaults": s["use_defaults"], "allow": s["allow"], "ports": s["ports"]}

    def apply(self, patch: dict) -> None:
        """PATCH /api/settings {egress: {mode?, allow?, ports?, use_defaults?}}. Validates everything before storing."""
        s = self.settings()
        before = dumps(s)
        if "mode" in patch:
            if patch["mode"] is not None and patch["mode"] not in POLICY_MODES:
                raise ValueError("egress mode must be 'allowlist', 'public', or null for this machine's default")
            s["mode"] = patch["mode"]
        if patch.get("allow") is not None:
            s["allow"] = validate_domains(patch["allow"])
        if patch.get("ports") is not None:
            s["ports"] = validate_ports(patch["ports"])
        if patch.get("use_defaults") is not None:
            if not isinstance(patch["use_defaults"], bool):
                raise ValueError("'use_defaults' must be true or false")
            s["use_defaults"] = patch["use_defaults"]
        if dumps(s) == before:
            return
        self.app.db.set_setting("egress", s)
        self._changed()
        note = f"Operator update: the user changed the sandbox network policy. {self.sandboxes.context_line()}"
        for t in self.app.db.all("SELECT lead_agent_id FROM threads WHERE archived=0"):
            if self.app.db.val("SELECT COUNT(*) FROM transcript WHERE agent_id=?", t["lead_agent_id"]):
                self.app.store.add_system_note(t["lead_agent_id"], note)

    def set_thread_allow(self, thread_id: str, value: object) -> None:
        """PATCH /api/threads/{id} {settings: {egress_allow: [...]}}: extra hosts for this thread's sandboxes."""
        thread = self.app.store.thread_row(thread_id)
        allow = validate_domains(value, "egress_allow")
        settings = json.loads(thread["settings"])
        if (settings.get("egress_allow") or []) == allow:
            return
        settings["egress_allow"] = allow
        self.app.store.touch_thread(thread_id, settings=dumps(settings))
        self._changed()
        self.app.events.emit("settings.changed", {}, to=EVERYONE)
        if self.app.db.val("SELECT COUNT(*) FROM transcript WHERE agent_id=?", thread["lead_agent_id"]):
            self.app.store.add_system_note(
                thread["lead_agent_id"], "Operator update: the user changed which hosts this thread's sandboxes may "
                "reach, in addition to the global list. This thread's extra hosts are now: " + (", ".join(allow) or "none") + ".")

    def _changed(self) -> None:
        """The policy changed: publish it to the proxy now, and take down sandboxes wired for the old one."""
        self.write_policy()
        try:
            task = asyncio.get_running_loop().create_task(self.sandboxes.reconcile())
        except RuntimeError:
            return                          # no event loop (a script or a test): ensure() reconciles on next use
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def policy(self) -> dict:
        """The document the proxy enforces (without its version number)."""
        s, mode = self.settings(), self.facts()["mode"]
        clients = {}
        for row in self.app.db.all("SELECT id, thread_id, ip FROM sandboxes WHERE egress='proxy' AND ip != '' "
                                   "AND status IN ('creating','running','stopped') ORDER BY created_at, id"):
            clients[row["ip"]] = {"thread_id": row["thread_id"], "sandbox_id": row["id"], "mode": mode,
                                  "allow": self.allow_list(row["thread_id"])}
        return {"ports": s["ports"], "default": {"mode": mode, "allow": self.allow_list()}, "clients": clients}

    def write_policy(self) -> None:
        """Write policy.json if what it should say has changed. Atomic, so the proxy never reads half a file."""
        body = self.policy()
        text = dumps(body)
        try:
            if self._policy_text is None and self.policy_path.is_file():
                try:
                    old = json.loads(self.policy_path.read_text(encoding="utf-8"))
                    self._policy_version = int(old.pop("version", 0))
                    self._policy_text = dumps(old)
                except (ValueError, TypeError, AttributeError):
                    pass
            if text == self._policy_text and self.policy_path.is_file():
                return
            self.policy_dir.mkdir(parents=True, exist_ok=True)
            self._policy_version += 1
            _atomic_write(self.policy_path, dumps({"version": self._policy_version, **body}).encode("utf-8"))
            self._policy_text = text
        except OSError as e:
            raise SandboxError(f"could not write the egress policy file {self.policy_path}: {e}") from e

    def next_address(self) -> str:
        """A free fixed address on the proxy network. Call and insert the row without awaiting in between."""
        used = {r["ip"] for r in self.app.db.all("SELECT ip FROM sandboxes WHERE ip != '' AND status NOT IN ('destroyed','error')")}
        for n in range(CLIENT_FIRST, CLIENT_LAST + 1):
            address = str(ipaddress.IPv4Address(n))
            if address not in used:
                return address
        raise SandboxError("no free address is left on the sandbox proxy network; destroy sandboxes that are no longer needed")

    def resolv_stub(self) -> Path:
        """A resolv.conf with no name servers, mounted into proxied sandboxes: lookups fail at once instead of
        reaching the engine's built-in resolver."""
        path = self.dir / "resolv.conf"
        if not path.is_file() or path.read_text(encoding="utf-8") != RESOLV_STUB:
            self.dir.mkdir(parents=True, exist_ok=True)
            path.write_text(RESOLV_STUB, encoding="utf-8", newline="\n")
            path.chmod(0o644)
        return path

    # ------------------------------------------------------------------ the proxy and its network
    def _install(self) -> bytes:
        """Lay out <home>/egress and copy the proxy script into it (the state directory is the one place every
        engine can be relied on to share). Returns the script, for the revision the container is labelled with."""
        for directory in (self.policy_dir, self.log_dir, self.bin_dir):
            directory.mkdir(parents=True, exist_ok=True)
        source = PROXY_SOURCE.read_bytes()
        target = self.bin_dir / "proxy.py"
        if not target.is_file() or target.read_bytes() != source:
            _atomic_write(target, source)
        return source

    async def _ensure_network(self, engine: Engine) -> None:
        """The internal network exists and really is internal. A network of that name that is not internal would
        give sandboxes a route out, so it is refused rather than used."""
        for attempt in (1, 2):
            rc, out, _ = await engine.run("network", "inspect", INT_NETWORK, timeout=30)
            if rc == 0:
                doc = parse_json(out)
                doc = doc[0] if isinstance(doc, list) and doc else doc
                if not isinstance(doc, dict):
                    raise SandboxError(PROXY_FAILED.format(why=f"the {INT_NETWORK} network could not be inspected"))
                ipam = doc.get("IPAM") if isinstance(doc.get("IPAM"), dict) else {}
                subnets = [c.get("Subnet") for c in ipam.get("Config") or [] if isinstance(c, dict)]
                subnets += [c.get("subnet") for c in doc.get("subnets") or [] if isinstance(c, dict)]
                if doc.get("Internal", doc.get("internal")) is not True:
                    raise SandboxError(PROXY_FAILED.format(
                        why=f"a network named {INT_NETWORK} exists but is not an internal network; remove it with "
                            f"'{engine.kind} network rm {INT_NETWORK}' and Wardroom will create it correctly"))
                if INT_SUBNET not in subnets:
                    raise SandboxError(PROXY_FAILED.format(
                        why=f"the {INT_NETWORK} network does not use the subnet {INT_SUBNET}; remove it with "
                            f"'{engine.kind} network rm {INT_NETWORK}' and Wardroom will create it correctly"))
                return
            if attempt == 2:
                break
            args = ["network", "create", "--internal", "--subnet", INT_SUBNET]
            if engine.kind == "docker":
                args += ["-o", f"com.docker.network.bridge.name={INT_BRIDGE}"]
            rc, _, err = await engine.run(*args, INT_NETWORK, timeout=60)
            if rc != 0 and "already exists" not in err.lower():
                raise SandboxError(PROXY_FAILED.format(why=f"the internal network could not be created: {last_line(err)}"))
        raise SandboxError(PROXY_FAILED.format(why=f"the {INT_NETWORK} network is not there after creating it"))

    async def _proxy_healthy(self, engine: Engine, rev: str) -> bool:
        rc, out, _ = await engine.run("inspect", "--type", "container", PROXY_CONTAINER, timeout=20)
        doc = parse_json(out) if rc == 0 else None
        doc = doc[0] if isinstance(doc, list) and doc else doc
        if not isinstance(doc, dict):
            return False
        state = doc.get("State") if isinstance(doc.get("State"), dict) else {}
        config = doc.get("Config") if isinstance(doc.get("Config"), dict) else {}
        nets = (doc.get("NetworkSettings") or {}).get("Networks") if isinstance(doc.get("NetworkSettings"), dict) else {}
        attached = (nets or {}).get(INT_NETWORK) or {}
        return (state.get("Running") is True and not state.get("Restarting")
                and (config.get("Labels") or {}).get("wardroom.egress.rev") == rev
                and attached.get("IPAddress") == PROXY_IP)

    def _proxy_user(self, host: str) -> str:
        """The proxy only has to write its log directory, which this process created: on Linux run it as this
        process's own user (never root); elsewhere as the image's user, like the sandboxes."""
        if host == "linux" and hasattr(os, "getuid") and os.getuid() != 0:
            return f"{os.getuid()}:{os.getgid()}"
        return container_user(host, self.cfg.sandbox_uid)

    async def ensure_proxy(self, d: "Detection", force: bool = False) -> None:
        """Make sure the internal network and the proxy container are up. Raises SandboxError if they cannot be;
        the caller must then not start the sandbox."""
        engine = d.engine
        if engine is None:
            raise SandboxError(PROXY_FAILED.format(why="there is no container engine"))
        async with self._proxy_lock:
            if not force and self._proxy_ok and time.monotonic() - self._proxy_ok < 30:
                return
            self._proxy_ok = 0.0
            await self._ensure_network(engine)
            try:
                source = self._install()
            except OSError as e:
                raise SandboxError(PROXY_FAILED.format(why=f"its files could not be prepared under {self.dir}: {e}")) from e
            self.write_policy()
            servers = tuple(s.strip() for s in os.environ.get("WARDROOM_SANDBOX_DNS", "").split(",") if s.strip())
            settings = dict(engine=engine.kind, image=self.cfg.sandbox_image, dns=servers, user=self._proxy_user(d.host),
                            bin_dir=self.bin_dir, policy_dir=self.policy_dir, log_dir=self.log_dir)
            # The revision covers the script and everything the container is created with (image, user, and the
            # directories it mounts): a proxy left over from another version or another data directory is replaced,
            # never trusted to be reading this policy.
            rev = hashlib.sha256(source + dumps(proxy_create_args(rev="", **settings)).encode()).hexdigest()[:16]
            if not await self._proxy_healthy(engine, rev):
                await engine.run("rm", "-f", PROXY_CONTAINER, timeout=60)
                create = proxy_create_args(rev=rev, **settings)
                # Created, attached to the internal network at its fixed address, and only then started.
                for args in (create, ["network", "connect", "--ip", PROXY_IP, INT_NETWORK, PROXY_CONTAINER],
                             ["start", PROXY_CONTAINER]):
                    rc, _, err = await engine.run(*args, timeout=180)
                    if rc != 0:
                        await engine.run("rm", "-f", PROXY_CONTAINER, timeout=60)
                        raise SandboxError(PROXY_FAILED.format(why=last_line(err) or f"{engine.kind} {args[0]} failed"))
                await asyncio.sleep(self.settle)
                if not await self._proxy_healthy(engine, rev):
                    _, out, err = await engine.run("logs", "--tail", "20", PROXY_CONTAINER, timeout=30)
                    raise SandboxError(PROXY_FAILED.format(why=last_line(err) or last_line(out) or "its container did not stay up"))
            self._proxy_ok = time.monotonic()

    # ------------------------------------------------------------------ the decision log
    def tick(self) -> None:
        """Called from the supervisor loop. Cheap, at most once a second, and never raises."""
        if time.monotonic() - self._last_tail < 1.0:
            return
        self._last_tail = time.monotonic()
        try:
            self.ingest()
        except Exception:
            self.app.log.exception("egress log tail failed")

    @staticmethod
    def _head(path: Path) -> str:
        """The first bytes of a log file: enough to tell one file from the one that replaced it."""
        try:
            with open(path, "rb") as fh:
                return fh.read(96).hex()
        except OSError:
            return ""

    @staticmethod
    def _read(path: Path, offset: int, limit: int = 1_000_000) -> bytes:
        try:
            with open(path, "rb") as fh:
                fh.seek(offset)
                return fh.read(limit)
        except OSError:
            return b""

    def ingest(self) -> int:
        """Read what the proxy has logged since last time into `egress_log`, and announce denials. The position
        (and the identity of the file it refers to) is remembered across restarts; rotation and truncation
        start again from the top of the new file, after finishing the old one."""
        if self._cursor is None:
            saved = self.app.db.get_setting("egress_log_cursor", {})
            saved = saved if isinstance(saved, dict) else {}
            self._cursor = {"offset": saved.get("offset") if type(saved.get("offset")) is int else 0,
                            "head": saved.get("head") if isinstance(saved.get("head"), str) else ""}
        try:
            size = self.log_path.stat().st_size
        except OSError:
            return 0
        offset, known = self._cursor["offset"], self._cursor["head"]
        head = self._head(self.log_path)
        data = b""
        if known and not head.startswith(known[:len(head)]):
            # The log only ever grows, so a different beginning means a different file is here now. If the old
            # one was rotated aside, finish reading it first.
            rotated = self.log_path.with_name(self.log_path.name + ".1")
            if self._head(rotated).startswith(known):
                rest = self._read(rotated, offset)
                data = rest[:rest.rfind(b"\n") + 1]
            offset = 0
        elif size < offset:
            offset = 0                                   # truncated in place
        fresh = self._read(self.log_path, offset)
        fresh = fresh[:fresh.rfind(b"\n") + 1]           # whole lines only; a line still being written waits
        if not data and not fresh:
            if offset != self._cursor["offset"]:
                self._save_cursor(offset, head if size else "")
            return 0
        rows = []
        for line in (data + fresh).splitlines():
            row = self._row(line)
            if row:
                rows.append(row)
        denied: dict[tuple, dict] = {}
        with self.app.db.tx():
            for row in rows:
                self.app.db.insert("egress_log", row)
                if row["action"] == "deny":
                    denied[(row["thread_id"], row["sandbox_id"], row["host"], row["port"], row["reason"])] = row
            self.app.db.run("DELETE FROM egress_log WHERE id <= (SELECT MAX(id) FROM egress_log) - ?", LOG_KEEP)
            self._save_cursor(offset + len(fresh), self._head(self.log_path))
        for row in denied.values():                      # one event per distinct denial in a batch, not per retry
            self.app.events.emit("egress.event", dict(row), row["thread_id"], to=None if row["thread_id"] else ADMINS)      # a sandbox nobody can place
        self.app.watch.refused(rows)                 # refused ones, and the decoy in any
        return len(rows)

    def _save_cursor(self, offset: int, head: str) -> None:
        self._cursor = {"offset": offset, "head": head}
        self.app.db.set_setting("egress_log_cursor", self._cursor)

    def _row(self, line: bytes) -> dict | None:
        """One log line as an `egress_log` row. The log is written by our proxy, but it is still read as data."""
        try:
            entry = json.loads(line)
        except ValueError:
            return None
        if not isinstance(entry, dict) or entry.get("action") not in ("allow", "deny"):
            return None
        thread_id = entry.get("thread_id") if isinstance(entry.get("thread_id"), str) else None
        if thread_id and not self.app.db.val("SELECT 1 FROM threads WHERE id=?", thread_id):
            return None                                  # the thread has been deleted since
        return {"ts": str(entry.get("ts") or "")[:40], "thread_id": thread_id,
                "sandbox_id": entry.get("sandbox_id") if isinstance(entry.get("sandbox_id"), str) else None,
                "host": str(entry.get("host") or "")[:255],
                "port": entry.get("port") if type(entry.get("port")) is int else 0,
                "action": entry["action"], "reason": str(entry.get("reason") or "")[:300]}

    def log_rows(self, thread_id: str | None = None, action: str | None = None, limit: int = 200, db: Any = None) -> list[dict]:
        """`db`: read what one user may see (viewer.py) rather than everything."""
        where, params = [], []
        if thread_id:
            where.append("thread_id=?")
            params.append(thread_id)
        if action:
            if action not in ("allow", "deny"):
                raise ValueError("action must be 'allow' or 'deny'")
            where.append("action=?")
            params.append(action)
        sql = "SELECT * FROM egress_log" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
        return (db or self.app.db).all(sql, *params, max(1, min(int(limit), 1000)))

    def blocked(self, thread_id: str | None = None, db: Any = None) -> list[dict]:
        """Distinct hosts the proxy has refused, newest first: what the UI offers the user to allow."""
        db = db or self.app.db
        scope, params = (" AND thread_id=?", [thread_id]) if thread_id else ("", [])
        groups = db.all("SELECT host, COUNT(*) AS count, MAX(id) AS last_id FROM egress_log "
                                 f"WHERE action='deny' AND host != ''{scope} GROUP BY host ORDER BY last_id DESC", *params)
        out = []
        for g in groups:
            last = db.one("SELECT ts, thread_id, sandbox_id, port, reason FROM egress_log WHERE id=?", g["last_id"])
            out.append({"host": g["host"], "count": g["count"], "last_ts": last["ts"], "port": last["port"],
                        "reason": last["reason"], "thread_id": last["thread_id"], "sandbox_id": last["sandbox_id"],
                        "allowed": host_listed(g["host"], self.allow_list(thread_id or last["thread_id"]))})
        return out

    def forget_thread(self, thread_id: str) -> None:
        self.app.db.run("DELETE FROM egress_log WHERE thread_id=?", thread_id)
