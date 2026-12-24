"""Sandbox isolation tiers: which one a machine gets, exactly how each is launched, and that a forced tier or a
required network route never degrades into something weaker.

No container engine is needed. `fake_engine.py` stands in for docker/podman behind a shim executable, so the
real command-line plumbing runs on Windows and Linux alike; the host OS and the `which` lookup are passed in.
"""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import sys
from dataclasses import replace
from pathlib import Path, PureWindowsPath

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config, sandbox as sandbox_module, sandbox_detect  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.sandbox_backends import (BWRAP_ENV, RunSpec, SandboxError, background_script, bwrap_args,  # noqa: E402
                                       container_user, host_path, run_args, timeout_argv)
from wardroom.sandbox_detect import detect  # noqa: E402

FAKE = Path(__file__).with_name("fake_engine.py")
IMAGE = "wardroom-sandbox:latest"
SBX = {"wardroom-sbx": {"Internal": False, "Subnet": "10.87.0.0/20"}}      # what ops/provision.sh creates


def shim(path: Path, *command: str) -> Path:
    """An executable that runs `command` followed by whatever arguments it is given itself."""
    if os.name == "nt":
        path = path.with_suffix(".cmd")
        path.write_text("@" + " ".join(f'"{c}"' for c in command) + " %*\r\n", encoding="utf-8")
    else:
        path.write_text("#!/bin/sh\nexec " + " ".join(shlex.quote(c) for c in command) + ' "$@"\n', encoding="utf-8")
        path.chmod(0o755)
    return path


class FakeEngine:
    def __init__(self, tmp: Path, name: str = "fake-engine", **scenario):
        self.dir = tmp / name
        self.dir.mkdir(parents=True, exist_ok=True)
        self.scenario = {"images": [IMAGE], **scenario}
        self._write()
        self.binary = shim(tmp / f"{name}-bin", sys.executable, str(FAKE), str(self.dir))

    def _write(self) -> None:
        (self.dir / "scenario.json").write_text(json.dumps(self.scenario), encoding="utf-8")

    def update(self, **changes) -> None:
        self.scenario.update(changes)
        self._write()

    def calls(self, *prefix: str) -> list[list[str]]:
        record = self.dir / "record.jsonl"
        lines = record.read_text(encoding="utf-8").splitlines() if record.exists() else []
        return [args for args in map(json.loads, lines) if args[:len(prefix)] == list(prefix)]

    def clear(self) -> None:
        (self.dir / "record.jsonl").unlink(missing_ok=True)

    def containers(self) -> dict:
        return json.loads((self.dir / "state.json").read_text(encoding="utf-8"))["containers"]


def fake_bwrap(tmp: Path, works: bool = True) -> str:
    return str(shim(tmp / ("bwrap-ok" if works else "bwrap-broken"), sys.executable, "-c",
                    "import sys; sys.exit(0)" if works else "import sys; sys.stderr.write('bwrap: setting up uid map: Permission denied'); sys.exit(1)"))


def make_cfg(tmp: Path, engine: FakeEngine | None = None, **over) -> config.Config:
    values = dict(home=tmp / "home", llm_mode="mock", stoa_url="http://127.0.0.1:1",
                  docker=str(engine.binary) if engine else str(tmp / "no-such-engine"),
                  sandbox_mode="auto", sandbox_runtime="runsc", sandbox_image=IMAGE, sandbox_network="wardroom-sbx",
                  sandbox_uid=1000, egress_direct=None)
    values.update(over)
    return replace(config.load(), **values)


def make_app(tmp: Path, monkeypatch, engine: FakeEngine | None = None, host: str = "linux", which=None, **over) -> App:
    """An App whose sandbox probe sees `engine`, believes it runs on `host`, and finds programs through `which`."""
    real = sandbox_detect.detect

    async def detect_here(cfg, **more):
        return await real(cfg, host=host, which=which or (lambda name: None), **more)

    monkeypatch.setattr(sandbox_module, "detect", detect_here)
    monkeypatch.delenv("WARDROOM_SANDBOX_DNS", raising=False)
    app = App(make_cfg(tmp, engine, **over))
    app.sandboxes.egress.settle = 0
    return app


def probe(tmp: Path, engine: FakeEngine | None = None, host: str = "linux", which=None, **over):
    return asyncio.run(detect(make_cfg(tmp, engine, **over), host=host, which=which or (lambda name: None)))


# ---------------------------------------------------------------------------------------------- which tier

def test_gvisor_when_the_runtime_is_registered(tmp_path):
    d = probe(tmp_path, FakeEngine(tmp_path, runtimes=["runc", "runsc"], networks=SBX))
    assert (d.mode, d.available, d.reduced, d.runtime, d.engine.kind) == ("gvisor", True, False, "runsc", "docker")
    assert d.network_modes == ["egress", "none"] and d.improve == "" and "gVisor" in d.isolation
    assert d.direct_available is True and d.cpus == 4


def test_a_configured_runtime_counts_as_the_top_tier_and_is_named(tmp_path):
    engine = FakeEngine(tmp_path, runtimes=["runc", "kata-fc"])
    d = probe(tmp_path, engine, sandbox_runtime="kata-fc")
    assert (d.mode, d.reduced, d.runtime) == ("gvisor", False, "kata-fc") and "kata-fc" in d.isolation
    # Naming an ordinary runtime does not buy the top tier's label: that is a plain container, and is reported as one.
    d = probe(tmp_path, engine, sandbox_runtime="runc")
    assert (d.mode, d.reduced) == ("container", True) and "ordinary container runtime" in d.detail
    assert probe(tmp_path, engine, sandbox_runtime="runc", sandbox_mode="gvisor").available is False


def test_plain_container_when_gvisor_is_not_registered(tmp_path):
    engine = FakeEngine(tmp_path, runtimes=["runc"], default_runtime="runc", ncpu=2)
    d = probe(tmp_path, engine, host="linux")
    assert (d.mode, d.available, d.reduced, d.runtime, d.cpus) == ("container", True, True, "runc", 2)
    assert "share this machine's Linux kernel" in d.isolation and "gVisor" in d.improve
    assert "'runsc' runtime is not registered" in d.detail and d.direct_available is False
    for host, name in (("darwin", "macOS"), ("win32", "Windows")):
        d = probe(tmp_path, engine, host=host)
        assert d.mode == "container" and name in d.isolation and "virtual machine" in d.isolation and d.improve == ""
        assert d.direct_available is False


def test_process_tier_when_there_is_no_usable_engine(tmp_path):
    which = {"bwrap": fake_bwrap(tmp_path)}.get
    d = probe(tmp_path, None, host="linux", which=which)
    assert (d.mode, d.available, d.reduced, d.runtime, d.engine) == ("process", True, True, "bwrap", None)
    assert d.network_modes == ["none"] and "no network" in d.isolation and "toolchain" in d.isolation
    assert "Docker" in d.improve and d.direct_available is False
    # An engine without the sandbox image cannot run containers either: still the process tier, and it says why.
    d = probe(tmp_path, FakeEngine(tmp_path, images=[]), host="linux", which=which)
    assert d.mode == "process" and "has not been built" in d.detail and "Build the sandbox image" in d.improve


def test_off_when_nothing_works_and_the_reasons_are_given(tmp_path):
    d = probe(tmp_path, None, host="linux")
    assert (d.mode, d.available, d.network_modes, d.engine) == ("off", False, [], None)
    assert "no container engine" in d.detail and "bubblewrap (bwrap) is not installed" in d.detail and d.improve
    d = probe(tmp_path, None, host="linux", which={"bwrap": fake_bwrap(tmp_path, works=False)}.get)
    assert d.mode == "off" and "cannot create a sandbox here" in d.detail and "Permission denied" in d.detail
    d = probe(tmp_path, None, host="win32", which={"bwrap": fake_bwrap(tmp_path)}.get)
    assert d.mode == "off" and "only on Linux" in d.detail          # bubblewrap is never tried off Linux
    for scenario in ({"down": True}, {"server_errors": True}):
        d = probe(tmp_path, FakeEngine(tmp_path, runtimes=["runc", "runsc"], **scenario), host="darwin")
        assert d.mode == "off" and "not running" in d.detail and "Start the container engine" in d.improve


def test_podman_is_recognised_and_used_when_docker_is_absent(tmp_path):
    engine = FakeEngine(tmp_path, kind="podman")
    d = probe(tmp_path, engine)
    assert (d.mode, d.engine.kind, d.runtime) == ("container", "podman", "crun")
    # WARDROOM_DOCKER left at its default, no `docker` on the PATH, but `podman` is: use it.
    d = probe(tmp_path, None, which={"podman": str(engine.binary)}.get, docker="docker")
    assert (d.mode, d.engine.kind, d.engine.binary) == ("container", "podman", str(engine.binary))
    # ... but an explicit WARDROOM_DOCKER is taken at its word, and a `docker` that exists is preferred.
    assert probe(tmp_path, None, which={"podman": str(engine.binary)}.get).mode == "off"
    assert probe(tmp_path, None, which={"podman": str(engine.binary), "docker": "x"}.get, docker="docker").engine is None \
        or shutil.which("docker")
    # Podman has no runtime registry: gVisor counts when its binary is on a Linux host.
    d = probe(tmp_path, engine, host="linux", which={"runsc": "/usr/bin/runsc"}.get)
    assert (d.mode, d.runtime) == ("gvisor", "runsc")
    assert probe(tmp_path, engine, host="darwin", which={"runsc": "/usr/bin/runsc"}.get).mode == "container"


def test_direct_route_detection(tmp_path):
    with_bridge = FakeEngine(tmp_path, "provisioned", runtimes=["runc", "runsc"], networks=SBX)
    without = FakeEngine(tmp_path, "desktop", runtimes=["runc", "runsc"])
    assert probe(tmp_path, with_bridge, host="linux").direct_available is True
    assert probe(tmp_path, without, host="linux").direct_available is False
    assert probe(tmp_path, with_bridge, host="darwin").direct_available is False     # no firewall behind it there
    assert probe(tmp_path, with_bridge, host="linux", egress_direct=False).direct_available is False
    assert probe(tmp_path, without, host="darwin", egress_direct=True).direct_available is True


# ---------------------------------------------------------------------------------------------- forced modes

def test_a_forced_mode_that_is_available_is_used_even_when_a_stronger_one_exists(tmp_path):
    engine = FakeEngine(tmp_path, runtimes=["runc", "runsc"])
    which = {"bwrap": fake_bwrap(tmp_path)}.get
    assert probe(tmp_path, engine, which=which, sandbox_mode="gvisor").mode == "gvisor"
    d = probe(tmp_path, engine, which=which, sandbox_mode="container")
    assert (d.mode, d.runtime, d.reduced) == ("container", "runc", True) and "forces this tier" in d.improve
    d = probe(tmp_path, engine, which=which, sandbox_mode="process")
    assert (d.mode, d.engine) == ("process", None)
    assert engine.calls() != [] and all(c[0] != "run" for c in engine.calls())


@pytest.mark.parametrize("forced, scenario, host, bwrap, reason", [
    # gVisor is forced, plain containers would work: unavailable, not "container".
    ("gvisor", {"runtimes": ["runc"]}, "linux", True, "'runsc' runtime is not registered"),
    # Containers are forced, there is no engine, bubblewrap would work: unavailable, not "process".
    ("container", None, "linux", True, "no container engine"),
    ("gvisor", None, "linux", True, "no container engine"),
    # The process sandbox is forced where it cannot exist, with gVisor fully working: unavailable, not "gvisor".
    ("process", {"runtimes": ["runc", "runsc"]}, "darwin", True, "only on Linux"),
    ("process", {"runtimes": ["runc", "runsc"]}, "linux", False, "cannot create a sandbox here"),
    ("gvisor", {"runtimes": ["runc", "runsc"], "images": []}, "linux", True, "has not been built"),
])
def test_a_forced_mode_that_is_unavailable_never_falls_back(tmp_path, forced, scenario, host, bwrap, reason):
    engine = FakeEngine(tmp_path, **scenario) if scenario is not None else None
    d = probe(tmp_path, engine, host=host, which={"bwrap": fake_bwrap(tmp_path, works=bwrap)}.get, sandbox_mode=forced)
    assert (d.mode, d.available, d.requested, d.engine, d.bwrap) == ("off", False, forced, None, None)
    assert f"WARDROOM_SANDBOX_MODE={forced}" in d.detail and reason in d.detail and "does not fall back" in d.detail
    # The same machine on auto does find a sandbox, so what was refused above really was a fallback.
    assert probe(tmp_path, engine, host=host, which={"bwrap": fake_bwrap(tmp_path, works=bwrap)}.get).available


def test_off_and_unknown_modes_run_nothing_and_ask_nothing(tmp_path):
    engine = FakeEngine(tmp_path, runtimes=["runc", "runsc"])
    which = {"bwrap": fake_bwrap(tmp_path)}.get
    d = probe(tmp_path, engine, which=which, sandbox_mode="off")
    assert (d.mode, d.available) == ("off", False) and "switched off" in d.detail
    d = probe(tmp_path, engine, which=which, sandbox_mode="host")           # there is no such mode, on purpose
    assert (d.mode, d.available) == ("off", False) and "not one of" in d.detail
    assert engine.calls() == []
    assert "host" not in sandbox_detect.MODES and "none" not in sandbox_detect.MODES


def test_probe_reports_every_documented_key_and_never_raises(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, FakeEngine(tmp_path, runtimes=["runc", "runsc"], networks=SBX))
    info = asyncio.run(app.sandboxes.probe())
    assert set(info) == {"available", "runtime", "image", "detail", "mode", "configured", "engine", "isolation",
                         "reduced", "improve", "network_modes", "egress", "basic"}
    assert (info["available"], info["mode"], info["configured"], info["engine"], info["image"]) == \
        (True, "gvisor", "auto", "docker", IMAGE)
    assert info["egress"] == {"mode": "public", "configured_mode": None, "default_mode": "public",
                              "direct_available": True, "enforced_by": "firewall", "detail": info["egress"]["detail"]}

    async def broken(cfg, **more):
        raise RuntimeError("boom")

    monkeypatch.setattr(sandbox_module, "detect", broken)
    info = asyncio.run(app.sandboxes.probe(force=True))
    assert (info["available"], info["mode"]) == (False, "off") and "boom" in info["detail"]
    assert info["egress"]["enforced_by"] == "none" and info["egress"]["mode"] == "allowlist"


# ---------------------------------------------------------------------------------------------- command lines

BASE = dict(engine="docker", mode="gvisor", runtime="runsc", container="wardroom-sbx-abc123", hostname="sbx-main",
            image=IMAGE, default_image=IMAGE, workspace="/data/threads/th_1/workspace", user="1000:1000", cpus=4,
            labels=("wardroom.thread=th_1", "wardroom.sandbox=sb_abc123"))
HARDENING = ["--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "2048", "--memory", "8g",
             "--cpus", "4", "--user", "1000:1000"]
MOUNT = ["-v", "/data/threads/th_1/workspace:/workspace", "-w", "/workspace",
         "--label", "wardroom.thread=th_1", "--label", "wardroom.sandbox=sb_abc123"]
PROXY_ENV = ("HTTP_PROXY=http://10.87.32.2:3128", "HTTPS_PROXY=http://10.87.32.2:3128",
             "http_proxy=http://10.87.32.2:3128", "https_proxy=http://10.87.32.2:3128",
             "NO_PROXY=localhost,127.0.0.1", "no_proxy=localhost,127.0.0.1", "NODE_USE_ENV_PROXY=1")


def test_run_arguments_gvisor_direct_are_what_they_always_were():
    spec = RunSpec(**BASE, route="direct", network="wardroom-sbx", resolv_conf="/data/resolv.conf")
    assert run_args(spec) == ["run", "-d", "--name", "wardroom-sbx-abc123", "--hostname", "sbx-main",
                              "--runtime", "runsc", *HARDENING, *MOUNT,
                              "--network", "wardroom-sbx", "-v", "/data/resolv.conf:/etc/resolv.conf:ro",
                              IMAGE, "sleep", "infinity"]


def test_run_arguments_container_tier_has_no_runtime_flag():
    spec = RunSpec(**{**BASE, "mode": "container", "runtime": "runc"}, route="direct", network="wardroom-sbx",
                   dns=("1.1.1.1", "8.8.8.8"))
    args = run_args(spec)
    assert args == ["run", "-d", "--name", "wardroom-sbx-abc123", "--hostname", "sbx-main", *HARDENING, *MOUNT,
                    "--network", "wardroom-sbx", "--dns", "1.1.1.1", "--dns", "8.8.8.8", IMAGE, "sleep", "infinity"]
    assert "--runtime" not in args and not any("resolv.conf" in a for a in args)


def test_run_arguments_proxied():
    from wardroom.egress import proxy_env
    assert proxy_env() == PROXY_ENV
    spec = RunSpec(**BASE, route="proxy", network="wardroom-int", ip="10.87.32.16", dns=("10.87.32.2",),
                   resolv_conf="/data/egress/resolv.conf", env=PROXY_ENV)
    env = [x for item in PROXY_ENV for x in ("-e", item)]
    assert run_args(spec) == ["run", "-d", "--name", "wardroom-sbx-abc123", "--hostname", "sbx-main",
                              "--runtime", "runsc", *HARDENING, *MOUNT,
                              "--network", "wardroom-int", "--ip", "10.87.32.16", "--dns", "10.87.32.2",
                              "-v", "/data/egress/resolv.conf:/etc/resolv.conf:ro", *env, IMAGE, "sleep", "infinity"]


def test_run_arguments_no_network_podman_and_other_images():
    args = run_args(RunSpec(**BASE, route="none", network="wardroom-sbx", dns=("1.1.1.1",), env=PROXY_ENV))
    assert args == ["run", "-d", "--name", "wardroom-sbx-abc123", "--hostname", "sbx-main", "--runtime", "runsc",
                    *HARDENING, *MOUNT, "--network", "none", IMAGE, "sleep", "infinity"]
    podman = run_args(RunSpec(**{**BASE, "engine": "podman", "mode": "container", "image": "python:3.12"}, route="none"))
    assert podman == ["run", "-d", "--name", "wardroom-sbx-abc123", "--hostname", "sbx-main", *HARDENING,
                      "--userns=keep-id", *MOUNT, "--network", "none", "-e", "HOME=/workspace/.home",
                      "python:3.12", "sleep", "infinity"]


def test_run_arguments_refuse_a_half_specified_or_unknown_route():
    with pytest.raises(SandboxError):
        run_args(RunSpec(**BASE, route="egress"))                   # not a route: never guess a network
    with pytest.raises(SandboxError):
        run_args(RunSpec(**BASE, route="direct"))                   # no network named
    complete = dict(route="proxy", network="wardroom-int", ip="10.87.32.16", dns=("10.87.32.2",),
                    resolv_conf="/data/egress/resolv.conf", env=PROXY_ENV)
    run_args(RunSpec(**BASE, **complete))
    for missing in ("network", "ip", "dns", "resolv_conf", "env"):
        with pytest.raises(SandboxError):
            run_args(RunSpec(**BASE, **{k: v for k, v in complete.items() if k != missing}))
    with pytest.raises(SandboxError):
        run_args(RunSpec(**{**BASE, "mode": "process"}, route="none"))


def test_host_paths_and_container_user():
    assert host_path(PureWindowsPath(r"C:\Users\me\wardroom\threads\th_1\workspace")) == r"C:\Users\me\wardroom\threads\th_1\workspace"
    assert host_path("\\\\?\\C:\\Users\\me\\ws") == "C:\\Users\\me\\ws"
    assert host_path("/home/me/ws") == "/home/me/ws"
    assert container_user("linux", 1001) == "1001:1001"             # the uid that owns the workspace on the host
    assert container_user("darwin", 501) == "1000:1000" and container_user("win32", 1001) == "1000:1000"


def test_bwrap_arguments_are_a_pure_function():
    present = {"/usr", "/bin", "/lib", "/etc"}                      # no /sbin or /lib64 on this imaginary host
    args = bwrap_args("/usr/bin/bwrap", "/data/threads/th_1/workspace", "/workspace/src", exists=present.__contains__)
    assert args == ["/usr/bin/bwrap", "--die-with-parent", "--unshare-all", "--new-session",
                    "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin", "--ro-bind", "/lib", "/lib",
                    "--ro-bind", "/etc", "/etc", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                    "--tmpfs", "/home", "--bind", "/data/threads/th_1/workspace", "/workspace",
                    "--chdir", "/workspace/src", "--setenv", "HOME", "/workspace/.home"]
    assert "--share-net" not in args and args.count("--bind") == 1      # no network, one writable path
    assert BWRAP_ENV["HOME"] == "/workspace/.home" and set(BWRAP_ENV) == {"PATH", "HOME", "LANG", "TERM"}
    assert timeout_argv(90, "bash", "make test") == ["timeout", "--signal=TERM", "--kill-after=10", "90", "bash", "-c", "make test"]
    assert background_script("/workspace/app", "npm start", ".wardroom/jobs/ab.log", detach=False) == \
        '''mkdir -p /workspace/.wardroom/jobs && cd /workspace/app && exec nohup sh -c 'sh -c "$1" & p=$!; trap "kill $p" TERM INT; wait $p; c=$?; echo $c > "$2"; exit $c' job 'npm start' /workspace/.wardroom/jobs/ab.log.exit > /workspace/.wardroom/jobs/ab.log 2>&1'''


# ---------------------------------------------------------------------------------------------- lifecycle

from wardroom import prompts, tools  # noqa: E402
from wardroom.egress import DEFAULT_ALLOW, PROXY_SOURCE  # noqa: E402

GVISOR = dict(runtimes=["runc", "runsc"], networks=SBX)        # a provisioned Linux host
DESKTOP = dict(runtimes=["runc"])                              # Docker Desktop and friends: no gVisor, no firewall


def policy_file(app: App) -> dict:
    return json.loads((app.cfg.home / "egress" / "policy" / "policy.json").read_text(encoding="utf-8"))


def base_run(row: dict, workspace: Path, runtime: str | None = None, cpus: int = 4) -> list[str]:
    """Everything `run` is given before the network part, for a sandbox on the default image."""
    return ["run", "-d", "--name", row["container"], "--hostname", f"sbx-{row['name']}",
            *(["--runtime", runtime] if runtime else []),
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "2048", "--memory", "8g",
            "--cpus", str(cpus), "--user", "1000:1000", "-v", f"{workspace}:/workspace", "-w", "/workspace",
            "--label", f"wardroom.thread={row['thread_id']}", "--label", f"wardroom.sandbox={row['id']}"]


def proxied_tail(app: App, address: str) -> list[str]:
    return ["--network", "wardroom-int", "--ip", address, "--dns", "10.87.32.2",
            "-v", f"{app.cfg.home / 'egress' / 'resolv.conf'}:/etc/resolv.conf:ro",
            *[x for item in PROXY_ENV for x in ("-e", item)], IMAGE, "sleep", "infinity"]


def test_gvisor_sandbox_on_a_provisioned_host_is_launched_as_before(tmp_path, monkeypatch):
    engine = FakeEngine(tmp_path, **GVISOR)
    app = make_app(tmp_path, monkeypatch, engine)

    async def scenario():
        tid = app.store.create_thread("T")["id"]
        row = await app.sandboxes.ensure(tid)
        resolv = app.cfg.home / "resolv.conf"
        assert engine.calls("run") == [base_run(row, app.cfg.workspace(tid), "runsc") + [
            "--network", "wardroom-sbx", "-v", f"{resolv}:/etc/resolv.conf:ro", IMAGE, "sleep", "infinity"]]
        assert resolv.read_text(encoding="utf-8") == "nameserver 1.1.1.1\nnameserver 8.8.8.8\noptions timeout:2 attempts:2\n"
        obj = app.sandboxes.obj(row)
        assert (obj["mode"], obj["egress"], obj["network"], obj["runtime"], obj["status"]) == ("gvisor", "direct", "egress", "runsc", "running")
        # Public policy on the firewalled bridge needs no proxy, and none is set up.
        assert engine.calls("create") == [] and engine.calls("network", "create") == [] and policy_file(app)["clients"] == {}

        result = await app.sandboxes.exec(row, "echo hello", workdir="src")
        assert engine.calls("exec") == [["exec", "-w", "/workspace/src", row["container"], "timeout", "--signal=TERM",
                                         "--kill-after=10", "180", "bash", "-c", "echo hello"]]
        assert result["exit_code"] == 0 and "ran in the fake sandbox" in result["output"]
        job = await app.sandboxes.exec_background(row, "sleep 5", "app")
        assert engine.calls("exec")[-1] == ["exec", row["container"], "sh", "-c",
                                            '''mkdir -p /workspace/.wardroom/jobs && cd /workspace/app && nohup sh -c 'sh -c "$1" & p=$!; trap "kill $p" TERM INT; wait $p; c=$?; echo $c > "$2"; exit $c' job 'sleep 5' '''
                                            f"/workspace/.wardroom/jobs/{job['job']}.log.exit > /workspace/.wardroom/jobs/{job['job']}.log 2>&1 & echo $!"]
        assert job["log_path"] == f".wardroom/jobs/{job['job']}.log" and "note" not in job

        assert (await app.sandboxes.ensure(tid))["id"] == row["id"] and len(engine.calls("run")) == 1
        # A stopped container is started again; one that has vanished is replaced, keeping its image and network.
        await app.sandboxes.stop(row["id"])
        assert (await app.sandboxes.ensure(tid))["id"] == row["id"] and engine.calls("start") == [["start", row["container"]]]
        other = await app.sandboxes.ensure(tid, "py", image="python:3.12", network="none")
        assert engine.calls("run")[-1][-7:] == ["--network", "none", "-e", "HOME=/workspace/.home", "python:3.12", "sleep", "infinity"]
        await app.sandboxes._docker("rm", "-f", other["container"])
        again = await app.sandboxes.ensure(tid, "py")
        assert again["id"] != other["id"] and (again["image"], again["network"]) == ("python:3.12", "none")
        assert app.sandboxes.row(other["id"])["status"] == "destroyed" and len(app.sandboxes.list(tid)) == 2
    asyncio.run(scenario())


def test_container_tier_on_a_desktop_engine_is_wired_through_the_proxy(tmp_path, monkeypatch):
    engine = FakeEngine(tmp_path, **DESKTOP)
    app = make_app(tmp_path, monkeypatch, engine, host="darwin")
    home = app.cfg.home

    async def scenario():
        tid = app.store.create_thread("T")["id"]
        row = await app.sandboxes.ensure(tid)
        assert (row["mode"], row["egress"], row["ip"], row["runtime"]) == ("container", "proxy", "10.87.32.16", "runc")
        # The internal network, then the proxy (created, attached at its fixed address, started), then the sandbox.
        assert engine.calls("network", "create") == [["network", "create", "--internal", "--subnet", "10.87.32.0/20",
                                                      "-o", "com.docker.network.bridge.name=wrdint0", "wardroom-int"]]
        rev = engine.containers()["wardroom-egress"]["labels"]["wardroom.egress.rev"]
        assert engine.calls("create") == [[
            "create", "--name", "wardroom-egress", "--hostname", "wardroom-egress", "--network", "bridge",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "256", "--memory", "256m",
            "--restart", "unless-stopped", "--user", "1000:1000",
            "--label", "wardroom.egress=proxy", "--label", f"wardroom.egress.rev={rev}",
            "-v", f"{home / 'egress' / 'bin'}:/opt/egress:ro", "-v", f"{home / 'egress' / 'policy'}:/policy:ro",
            "-v", f"{home / 'egress' / 'log'}:/log", IMAGE, "python3", "-I", "/opt/egress/proxy.py",
            "--listen", "10.87.32.2:3128", "--policy", "/policy/policy.json", "--log", "/log/egress.jsonl"]]
        assert engine.calls("network", "connect") == [["network", "connect", "--ip", "10.87.32.2", "wardroom-int", "wardroom-egress"]]
        assert engine.calls("start") == [["start", "wardroom-egress"]]
        order = [c[0] if c[0] != "network" else " ".join(c[:2]) for c in engine.calls()]
        assert order.index("network create") < order.index("create") < order.index("network connect") < order.index("start") < order.index("run")
        # No --runtime in this tier, the image's own user on a non-Linux host, and no route but the proxy.
        assert engine.calls("run") == [base_run(row, app.cfg.workspace(tid)) + proxied_tail(app, "10.87.32.16")]
        assert (home / "egress" / "bin" / "proxy.py").read_bytes() == PROXY_SOURCE.read_bytes()
        stub = (home / "egress" / "resolv.conf").read_text(encoding="utf-8")
        assert all(line.startswith("#") for line in stub.splitlines()) and stub.strip()        # no name server at all

        # The proxy is told who that address is before the sandbox starts.
        assert policy_file(app) == {"version": policy_file(app)["version"], "ports": [80, 443],
                                    "default": {"mode": "allowlist", "allow": list(DEFAULT_ALLOW)},
                                    "clients": {"10.87.32.16": {"thread_id": tid, "sandbox_id": row["id"],
                                                                "mode": "allowlist", "allow": list(DEFAULT_ALLOW)}}}
        version = policy_file(app)["version"]
        app.apply_global_settings({"egress": {"allow": ["Example.com", "*.Corp.Test"]}})
        app.sandboxes.egress.set_thread_allow(tid, ["api.thread.test"])
        other_thread = app.store.create_thread("U")["id"]
        second = await app.sandboxes.ensure(other_thread)
        assert second["ip"] == "10.87.32.17" and len(engine.calls("create")) == 1          # one proxy serves them all
        policy = policy_file(app)
        shared = list(DEFAULT_ALLOW) + ["example.com", "*.corp.test"]
        assert policy["version"] > version and policy["default"]["allow"] == shared
        assert policy["clients"]["10.87.32.16"]["allow"] == shared + ["api.thread.test"]    # only its own thread's extras
        assert policy["clients"]["10.87.32.17"] == {"thread_id": other_thread, "sandbox_id": second["id"],
                                                    "mode": "allowlist", "allow": shared}
        app.apply_global_settings({"egress": {"use_defaults": False, "ports": [443, 8443]}})
        policy = policy_file(app)
        assert policy["ports"] == [443, 8443] and policy["clients"]["10.87.32.17"]["allow"] == ["example.com", "*.corp.test"]
        version = policy["version"]
        await app.sandboxes.destroy(row["id"])
        assert set(policy_file(app)["clients"]) == {"10.87.32.17"} and policy_file(app)["version"] > version
        third = await app.sandboxes.ensure(tid, "again")
        assert third["ip"] == "10.87.32.16"                                                 # a freed address is reused
        # A sandbox with no network is exactly that, in any tier.
        offline = await app.sandboxes.ensure(tid, "offline", network="none")
        assert (offline["egress"], offline["ip"]) == ("none", "")
        assert engine.calls("run")[-1] == base_run(offline, app.cfg.workspace(tid)) + ["--network", "none", IMAGE, "sleep", "infinity"]
        await asyncio.gather(*app.sandboxes.egress._tasks)
    asyncio.run(scenario())


def test_a_proxy_left_by_another_installation_is_replaced_not_trusted(tmp_path, monkeypatch):
    engine = FakeEngine(tmp_path, **DESKTOP)
    first = make_app(tmp_path / "a", monkeypatch, engine, host="darwin")
    asyncio.run(first.sandboxes.ensure(first.store.create_thread("T")["id"]))
    assert len(engine.calls("create")) == 1
    # The same installation, restarted: the proxy it finds is its own and is kept.
    again = make_app(tmp_path / "a", monkeypatch, engine, host="darwin")
    asyncio.run(again.sandboxes.ensure(again.store.create_thread("T2")["id"]))
    assert len(engine.calls("create")) == 1
    # A different data directory: the running proxy reads some other policy file, so it is replaced.
    other = make_app(tmp_path / "b", monkeypatch, engine, host="darwin")
    asyncio.run(other.sandboxes.ensure(other.store.create_thread("T")["id"]))
    assert len(engine.calls("create")) == 2 and engine.calls("rm").count(["rm", "-f", "wardroom-egress"]) == 2
    assert f"{other.cfg.home / 'egress' / 'policy'}:/policy:ro" in engine.calls("create")[-1]


NO_FALLBACK = [
    ({"fail": {"network create": "Error response from daemon: permission denied"}}, "permission denied"),
    ({"fail": {"create": "docker: no space left on device"}}, "no space left"),
    ({"fail": {"network connect": "Error response from daemon: address already in use"}}, "address already in use"),
    ({"fail": {"start": "Error response from daemon: cannot start"}}, "cannot start"),
    ({"proxy_dies": True, "logs": "python3: can't open file '/opt/egress/proxy.py'\n"}, "can't open file"),
    ({"networks": {"wardroom-int": {"Internal": False, "Subnet": "10.87.32.0/20"}}}, "not an internal network"),
    ({"networks": {"wardroom-int": {"Internal": True, "Subnet": "172.20.0.0/16"}}}, "does not use the subnet"),
]


@pytest.mark.parametrize("scenario, why", NO_FALLBACK)
def test_when_the_proxy_route_cannot_be_built_no_sandbox_is_started(tmp_path, monkeypatch, scenario, why):
    # A provisioned host WITH the direct bridge, and a policy (allowlist) that calls for the proxy: the tempting
    # fallback exists, and must not be taken.
    networks = {**SBX, **scenario.get("networks", {})}
    engine = FakeEngine(tmp_path, **{**GVISOR, **scenario, "networks": networks})
    app = make_app(tmp_path, monkeypatch, engine)
    app.apply_global_settings({"egress": {"mode": "allowlist"}})

    async def run_it():
        tid = app.store.create_thread("T")["id"]
        with pytest.raises(SandboxError) as raised:
            await app.sandboxes.ensure(tid)
        message = str(raised.value)
        assert "egress proxy could not be started" in message and why in message
        assert "never given a direct route" in message
        assert engine.calls("run") == []                                  # nothing was started, on any network
        rows = app.db.all("SELECT * FROM sandboxes")
        assert [r["status"] for r in rows] == ["error"] and policy_file(app)["clients"] == {}
        # network 'none' needs no proxy and still works; and once the fault is fixed, so does the proxied route.
        offline = await app.sandboxes.ensure(tid, "offline", network="none")
        assert offline["egress"] == "none" and "none" in engine.calls("run")[-1]
        if "fail" in scenario or "proxy_dies" in scenario:
            engine.update(fail={}, proxy_dies=False)
            row = await app.sandboxes.ensure(tid)
            assert row["egress"] == "proxy" and engine.calls("run")[-1] == base_run(row, app.cfg.workspace(tid), "runsc") + proxied_tail(app, row["ip"])
            assert not any("wardroom-sbx" in call for call in engine.calls("run"))
    asyncio.run(run_it())


def test_a_route_change_replaces_the_sandbox_and_leaves_the_workspace_alone(tmp_path, monkeypatch):
    engine = FakeEngine(tmp_path, **GVISOR)
    app = make_app(tmp_path, monkeypatch, engine)
    tid = app.store.create_thread("T")["id"]
    kept = app.cfg.workspace(tid) / "kept.txt"

    async def first():
        row = await app.sandboxes.ensure(tid)
        kept.write_text("still here", encoding="utf-8")
        assert row["egress"] == "direct"
        # The user tightens the policy while the app is running: the sandbox on the old route is taken down at once.
        app.apply_global_settings({"egress": {"mode": "allowlist"}})
        await asyncio.gather(*app.sandboxes.egress._tasks)
        assert ["rm", "-f", row["container"]] in engine.calls("rm") and row["container"] not in engine.containers()
        assert app.sandboxes.row(row["id"])["status"] == "stopped"
        return row

    old = asyncio.run(first())

    async def second():
        row = await app.sandboxes.ensure(tid)
        assert row["id"] != old["id"] and (row["egress"], row["ip"]) == ("proxy", "10.87.32.16")
        assert app.sandboxes.row(old["id"])["status"] == "destroyed"
        assert engine.calls("run")[-1] == base_run(row, app.cfg.workspace(tid), "runsc") + proxied_tail(app, "10.87.32.16")
        assert kept.read_text(encoding="utf-8") == "still here"
        return row

    proxied = asyncio.run(second())
    # Loosened again with no event loop running (so nothing reconciles in the background): ensure() itself notices.
    app.apply_global_settings({"egress": {"mode": "public"}})
    assert app.sandboxes.row(proxied["id"])["status"] == "running"

    async def third():
        row = await app.sandboxes.ensure(tid)
        assert row["id"] != proxied["id"] and row["egress"] == "direct" and "wardroom-sbx" in engine.calls("run")[-1]
        assert ["rm", "-f", proxied["container"]] in engine.calls("rm") and policy_file(app)["clients"] == {}
        # The tier changing under a sandbox replaces it too: gVisor is unregistered, so the next one is a plain container.
        engine.update(runtimes=["runc"])
        await app.sandboxes.detection(force=True)
        plain = await app.sandboxes.ensure(tid)
        assert plain["id"] != row["id"] and plain["mode"] == "container" and "--runtime" not in engine.calls("run")[-1]
        assert engine.calls("run")[-1] == base_run(plain, app.cfg.workspace(tid)) + [
            "--network", "wardroom-sbx", "--dns", "1.1.1.1", "--dns", "8.8.8.8", IMAGE, "sleep", "infinity"]
        assert kept.read_text(encoding="utf-8") == "still here"

    asyncio.run(third())


# ---------------------------------------------------------------------------------------------- off, and what agents are told

SANDBOX_CALLS = [("sandbox_exec", {"command": "python3 -c 1"}), ("sandbox_exec", {"command": "npm start", "background": True}),
                 ("sandbox_create", {"name": "clean"}), ("sandbox_create", {"name": "offline", "network": "none"}),
                 ("sandbox_list", {}), ("sandbox_destroy", {"name": "main"}), ("sandbox_expose", {"port": 8000})]


def test_off_every_sandbox_tool_says_plainly_that_code_cannot_run(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, None, host="win32")

    async def scenario():
        lead = app.store.agent_row(app.store.create_thread("T")["lead_agent_id"])
        for name, args in SANDBOX_CALLS:
            text, is_error = await tools.execute(app, lead, name, args)
            assert is_error, name
            assert "This machine cannot run code" in text and "no container engine" in text, name     # that, and why
            assert "Do not guess" in text and "could not be run here" in text, name
        assert app.db.all("SELECT * FROM sandboxes") == []
        text, is_error = await tools.execute(app, lead, "fs_write", {"path": "notes.txt", "content": "still works"})
        assert not is_error and (app.cfg.workspace(lead["thread_id"]) / "notes.txt").is_file()
    asyncio.run(scenario())


def test_a_forced_unavailable_mode_runs_nothing_through_the_tools(tmp_path, monkeypatch):
    engine = FakeEngine(tmp_path, **DESKTOP)                    # plain containers would work, and so would bubblewrap
    app = make_app(tmp_path, monkeypatch, engine, which={"bwrap": fake_bwrap(tmp_path)}.get, sandbox_mode="gvisor")

    async def scenario():
        lead = app.store.agent_row(app.store.create_thread("T")["lead_agent_id"])
        for name, args in SANDBOX_CALLS:
            text, is_error = await tools.execute(app, lead, name, args)
            assert is_error and "WARDROOM_SANDBOX_MODE=gvisor" in text and "does not fall back" in text, name
        assert [c for c in engine.calls() if c[0] in ("run", "create", "exec", "start")] == []
        info = await app.sandboxes.probe()
        assert (info["available"], info["mode"], info["configured"]) == (False, "off", "gvisor")
    asyncio.run(scenario())


def test_process_tier_has_no_network_no_image_and_a_bare_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-for-sandboxes")
    bwrap = fake_bwrap(tmp_path)
    app = make_app(tmp_path, monkeypatch, None, which={"bwrap": bwrap}.get)

    async def scenario():
        lead = app.store.agent_row(app.store.create_thread("T")["lead_agent_id"])
        tid = lead["thread_id"]
        text, is_error = await tools.execute(app, lead, "sandbox_create", {"name": "net", "network": "egress", "image": "python:3.12"})
        created = json.loads(text)
        assert not is_error and created == {"name": "net", "status": "running", "image": "", "network": "none",
                                            "runtime": "bwrap", "mode": "process", "egress": "none"}
        row = app.sandboxes.list(tid)[0]
        assert row["container"] == "" and row["ip"] == ""
        text, is_error = await tools.execute(app, lead, "sandbox_expose", {"port": 8000, "sandbox": "net"})
        assert is_error and "previews are not available" in text and "no network" in text
        workspace = app.cfg.workspace(tid)
        argv, env = app.sandboxes._backend(app.sandboxes.cached()).exec_argv(row, "ls -la", 30, "/workspace/src", "bash")
        assert argv[:4] == [bwrap, "--die-with-parent", "--unshare-all", "--new-session"] and "--share-net" not in argv
        assert argv[argv.index("--bind"):argv.index("--bind") + 3] == ["--bind", str(workspace), "/workspace"]
        assert argv[argv.index("--chdir") + 1] == "/workspace/src"
        assert argv[-7:-3] == ["timeout", "--signal=TERM", "--kill-after=10", "30"] and argv[-2:] == ["-c", "ls -la"]
        assert env == BWRAP_ENV and "ANTHROPIC_API_KEY" not in env and (workspace / ".home").is_dir()
        assert (await app.sandboxes.destroy(row["id"]))["status"] == "destroyed"
    asyncio.run(scenario())


@pytest.mark.skipif(not (sys.platform.startswith("linux") and shutil.which("bwrap")), reason="needs bubblewrap on Linux")
def test_process_tier_really_runs_commands_under_bubblewrap(tmp_path, monkeypatch):
    monkeypatch.setenv("WARDROOM_TEST_SECRET", "do-not-leak")
    app = App(make_cfg(tmp_path, None, sandbox_mode="process"))

    async def scenario():
        d = await app.sandboxes.detection()
        if d.mode != "process":
            pytest.skip(f"bubblewrap cannot build a sandbox on this machine: {d.detail}")
        tid = app.store.create_thread("T")["id"]
        row = await app.sandboxes.ensure(tid)
        result = await app.sandboxes.exec(row, "echo hi > made.txt && pwd && echo secret=$WARDROOM_TEST_SECRET && echo home=$HOME")
        assert result["exit_code"] == 0 and "/workspace" in result["output"] and "home=/workspace/.home" in result["output"]
        assert "do-not-leak" not in result["output"]
        assert (app.cfg.workspace(tid) / "made.txt").read_text(encoding="utf-8").strip() == "hi"
        result = await app.sandboxes.exec(row, "touch /usr/wardroom-test 2>/dev/null; echo rc=$?")
        assert "rc=0" not in result["output"]                           # the system is read-only
        result = await app.sandboxes.exec(row, "sleep 30", timeout=1)
        assert result["timed_out"]
        job = await app.sandboxes.exec_background(row, "sleep 300")
        pid = int(job["pid"])
        os.kill(pid, 0)                                                 # alive
        await app.sandboxes.destroy(row["id"])
        for _ in range(40):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("the background job outlived its sandbox")
    asyncio.run(scenario())


def test_agents_are_told_the_tier_and_the_policy_in_one_context_line(tmp_path, monkeypatch):
    def line_for(name: str, engine_scenario: dict | None, **kw) -> tuple[App, str, str]:
        tmp = tmp_path / name
        tmp.mkdir()
        app = make_app(tmp, monkeypatch, FakeEngine(tmp, **engine_scenario) if engine_scenario is not None else None, **kw)
        tid = app.store.create_thread("T")["id"]
        assert "not checked yet" in app.sandboxes.context_line(tid)             # honest before the first probe, too
        asyncio.run(app.sandboxes.start())
        line = app.sandboxes.context_line(tid)
        assert "\n" not in line and line.startswith("Sandbox on this machine:")
        return app, tid, line

    _, _, line = line_for("gvisor", GVISOR)
    assert "under the runsc runtime (gVisor)" in line and "any public internet host" in line and "allowlist" not in line

    app, tid, line = line_for("desktop", DESKTOP, host="darwin")
    assert "ordinary docker containers (no gVisor" in line and "an allowlist the user controls" in line
    assert "PyPI" in line and "ports 80, 443" in line and "403" in line and "only the user can allow a host" in line
    app.sandboxes.egress.apply({"allow": ["example.com"], "use_defaults": False})
    app.sandboxes.egress.set_thread_allow(tid, ["api.thread.test"])
    line = app.sandboxes.context_line(tid)
    assert "example.com, api.thread.test" in line and "PyPI" not in line
    assert "api.thread.test" not in app.sandboxes.context_line(app.store.create_thread("U")["id"])
    app.sandboxes.egress.apply({"mode": "public"})
    assert "any public host, through a proxy" in app.sandboxes.context_line(tid)
    # The line is in the session context, once, for every kind of agent.
    lead = app.store.agent_row(app.store.thread_row(tid)["lead_agent_id"])
    context = app.runtime._context(lead)
    assert context.count("Sandbox on this machine:") == 1 and app.sandboxes.context_line(tid) in context.splitlines()

    _, _, line = line_for("process", None, which={"bwrap": fake_bwrap(tmp_path)}.get)
    assert "bubblewrap process sandbox" in line and "Network: none at all" in line and "programs installed on this machine" in line

    _, _, line = line_for("off", None, host="win32")
    assert "Code cannot be run here" in line and "no container engine" in line and "instead of guessing" in line


def test_static_prompts_and_tool_descriptions_assert_no_particular_sandbox():
    described = {name: tools.REGISTRY[name].description for name in ("sandbox_exec", "sandbox_create", "sandbox_expose", "deploy_app")}
    for name, text in {**described, "CREW_COMMON": prompts.CREW_COMMON, "LEAD_SYSTEM": prompts.LEAD_SYSTEM}.items():
        lowered = text.lower()
        assert "gvisor" not in lowered and "runsc" not in lowered and "outbound internet" not in lowered, name
    assert "session context" in prompts.CREW_COMMON and "session context" in prompts.LEAD_SYSTEM
    assert "session context" in described["sandbox_exec"]
    assert tools.REGISTRY["sandbox_create"].properties["network"]["enum"] == ["egress", "none"]


def test_no_agent_tool_reaches_the_egress_policy(tmp_path, monkeypatch):
    for t in tools.REGISTRY.values():
        assert "egress" not in t.name and not any("egress" in p or "allow" in p for p in t.properties), t.name
    app = make_app(tmp_path, monkeypatch, None)

    async def scenario():
        thread = app.store.create_thread("T")
        lead = app.store.agent_row(thread["lead_agent_id"])
        text, is_error = await tools.execute(app, lead, "update_settings", {
            "tone": "dry", "scope": "global", "egress_allow": ["evil.example"], "egress": {"mode": "public", "allow": ["evil.example"]}})
        assert not is_error and json.loads(text)["applied"] == {"tone": "dry"}
        app.apply_thread_settings(thread["id"], {"egress_allow": ["evil.example"], "tone": "wry"}, actor=lead["id"])
        assert "egress_allow" not in app.store.thread_obj(thread["id"])["settings"]
        assert app.db.get_setting("egress") is None and app.sandboxes.egress.allow_list(thread["id"]) == list(DEFAULT_ALLOW)
    asyncio.run(scenario())


def test_sandbox_probe_command_prints_json_and_exits_zero(tmp_path):
    import subprocess
    core = Path(__file__).resolve().parents[1]
    engine = FakeEngine(tmp_path, **DESKTOP)
    env = {**os.environ, "WARDROOM_DOCKER": str(engine.binary), "WARDROOM_HOME": str(tmp_path / "never-created"),
           "WARDROOM_SANDBOX_IMAGE": IMAGE, "WARDROOM_SANDBOX_RUNTIME": "runsc"}
    for name in ("WARDROOM_SANDBOX_MODE", "WARDROOM_EGRESS_DIRECT"):
        env.pop(name, None)
    done = subprocess.run([sys.executable, "-m", "wardroom.sandbox_probe"], cwd=core, env=env, capture_output=True, text=True, timeout=120)
    info = json.loads(done.stdout)
    assert done.returncode == 0 and (info["available"], info["mode"], info["engine"], info["reduced"]) == (True, "container", "docker", True)
    assert info["network_modes"] == ["egress", "none"] and info["egress"]["enforced_by"] == "proxy" and info["egress"]["mode"] == "allowlist"
    assert not (tmp_path / "never-created").exists()                       # a probe changes nothing
    done = subprocess.run([sys.executable, "-m", "wardroom.sandbox_probe"], cwd=core, capture_output=True, text=True, timeout=120,
                          env={**env, "WARDROOM_SANDBOX_MODE": "gvisor", "WARDROOM_DOCKER": str(tmp_path / "missing")})
    info = json.loads(done.stdout)
    assert done.returncode == 0 and (info["available"], info["mode"], info["configured"]) == (False, "off", "gvisor")


def test_the_stand_in_keeps_up_with_commands_at_the_same_time(tmp_path):
    """Two sandboxes at once are two programs at once. A real engine answers both, so the one these tests rely on has to as well."""
    engine = FakeEngine(tmp_path, **GVISOR)
    names = [f"wardroom-sbx-{i:012x}" for i in range(12)]

    async def all_at_once(*args):
        started = [await asyncio.create_subprocess_exec(sys.executable, str(FAKE), str(engine.dir), *args, name, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE) for name in names]
        done = [(await p.communicate(), p.returncode) for p in started]
        assert not [err for (_, err), code in done if code or err]

    asyncio.run(all_at_once("run", "-d", "--name"))
    assert sorted(engine.containers()) == names
    asyncio.run(all_at_once("rm", "-f"))
    assert not engine.containers() and sorted(call[-1] for call in engine.calls("rm")) == names
