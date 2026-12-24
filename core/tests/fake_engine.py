"""A stand-in container engine (docker or podman) for the sandbox tests.

Usage: ``python fake_engine.py <state-dir> <engine args...>``, normally through a one-line shim that
`test_sandbox_tiers.make_engine` writes (a shell script, or a ``.cmd`` file on Windows) so that it can be handed
to Wardroom as a single executable path.

``<state-dir>/scenario.json`` says what kind of machine this is:

    kind              "docker" (default) | "podman"
    down              true: the daemon is not running (`info` fails)
    server_errors     true: `info` answers, but with ServerErrors (how the docker CLI reports a dead daemon)
    runtimes          registered runtimes, default ["runc"];  default_runtime, default "runc";  ncpu, default 8
    images            image names that exist
    networks          {name: {"Internal": bool, "Subnet": "..."}} present from the start
    fail              {"run": "message", "network create": "message", ...}: that subcommand fails
    proxy_dies        true: the container named wardroom-egress stops as soon as it is started
    exec_output / exec_code     what `exec` prints and returns

Every invocation is appended to ``record.jsonl`` (one JSON list of arguments per line). Containers and networks
that the calls create are kept in ``state.json``, so that `inspect` gives answers consistent with what was done.
Calls at the same time take turns, as they do at a real engine.
"""
from __future__ import annotations

import json
import sys
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:          # Windows
    import msvcrt

VALUE_FLAGS = {"--name", "--hostname", "--runtime", "--cap-drop", "--security-opt", "--pids-limit", "--memory",
               "--cpus", "--user", "-v", "-w", "--label", "--network", "--ip", "--dns", "-e", "--restart", "--tmpfs"}


def load(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


@contextmanager
def turn(home: Path):
    """One invocation at a time. The system lets go of the lock if the program is killed."""
    with open(home / "lock", "a+b") as fh:
        if "fcntl" in globals():
            fcntl.flock(fh, fcntl.LOCK_EX)
        else:
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.01)
        try:
            yield
        finally:
            if "fcntl" not in globals():
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def parse_run(args: list[str]) -> dict:
    spec: dict = {"labels": {}, "networks": {}, "running": False, "flags": []}
    i, network, ip = 0, "bridge", ""
    while i < len(args) and args[i].startswith("-"):
        flag = args[i]
        if flag in VALUE_FLAGS:
            value = args[i + 1]
            i += 2
            if flag == "--name":
                spec["name"] = value
            elif flag == "--network":
                network = value
            elif flag == "--ip":
                ip = value
            elif flag == "--runtime":
                spec["runtime"] = value
            elif flag == "--label":
                key, _, val = value.partition("=")
                spec["labels"][key] = val
        else:
            spec["flags"].append(flag)
            i += 1
    spec["image"] = args[i] if i < len(args) else ""
    spec["networks"][network] = {"IPAddress": ip or ("" if network == "none" else "172.17.0.9")}
    return spec


def main() -> int:
    home = Path(sys.argv[1])
    args = sys.argv[2:]
    scenario = load(home / "scenario.json", {})
    state_path = home / "state.json"
    with turn(home):
        state = load(state_path, {"containers": {}, "networks": dict(scenario.get("networks") or {})})
        with open(home / "record.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(args) + "\n")
        out, err, code = run(args, scenario, state)
        state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.stdout.write(out)
    sys.stderr.write(err)
    return code


def run(args: list[str], scenario: dict, state: dict) -> tuple[str, str, int]:
    kind = scenario.get("kind", "docker")
    containers, networks = state["containers"], state["networks"]
    command = args[0] if args else ""
    two = " ".join(args[:2])
    if command == "--version":
        return ("podman version 5.2.0\n" if kind == "podman" else "Docker version 27.3.1, build ce12230\n"), "", 0
    if scenario.get("down"):
        return "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?\n", 1
    for key, message in (scenario.get("fail") or {}).items():
        if key in (command, two):
            return "", message + "\n", 1
    if command == "info":
        if scenario.get("server_errors"):
            return json.dumps({"ServerErrors": ["Cannot connect to the Docker daemon"], "ClientInfo": {}}) + "\n", "", 0
        default = scenario.get("default_runtime", "crun" if kind == "podman" else "runc")
        if kind == "podman":
            return json.dumps({"host": {"ociRuntime": {"name": default}, "cpus": scenario.get("ncpu", 8)}}) + "\n", "", 0
        return json.dumps({"Runtimes": {name: {"path": name} for name in scenario.get("runtimes", ["runc"])},
                           "DefaultRuntime": default, "NCPU": scenario.get("ncpu", 8),
                           "OperatingSystem": "Fake Linux"}) + "\n", "", 0
    if two == "image inspect":
        return ("sha256:feedface\n", "", 0) if args[2] in scenario.get("images", []) else ("", f"Error: No such image: {args[2]}\n", 1)
    if two == "network inspect":
        net = networks.get(args[2])
        if net is None:
            return "", f"Error response from daemon: network {args[2]} not found\n", 1
        if "--format" in args:
            return args[2] + "\n", "", 0
        if kind == "podman":
            return json.dumps([{"name": args[2], "internal": bool(net.get("Internal")), "subnets": [{"subnet": net.get("Subnet")}]}]) + "\n", "", 0
        return json.dumps([{"Name": args[2], "Internal": bool(net.get("Internal")),
                            "IPAM": {"Config": [{"Subnet": net.get("Subnet")}]}}]) + "\n", "", 0
    if two == "network create":
        name = args[-1]
        networks[name] = {"Internal": "--internal" in args,
                          "Subnet": args[args.index("--subnet") + 1] if "--subnet" in args else "172.30.0.0/16"}
        return name + "\n", "", 0
    if two == "network connect":
        ip = args[args.index("--ip") + 1] if "--ip" in args else "172.31.0.9"
        net, name = args[-2], args[-1]
        if name not in containers or net not in networks:
            return "", "Error response from daemon: no such container or network\n", 1
        containers[name]["networks"][net] = {"IPAddress": ip}
        return "", "", 0
    if command in ("create", "run"):
        spec = parse_run(args[1:])
        name = spec.get("name", "unnamed")
        if name in containers:
            return "", f"docker: Error response from daemon: Conflict. The container name \"/{name}\" is already in use.\n", 125
        for net in spec["networks"]:
            if net not in networks and net not in ("bridge", "podman", "none"):
                return "", f"docker: Error response from daemon: network {net} not found.\n", 125
        spec["running"] = command == "run"
        containers[name] = spec
        return "0123456789ab\n", "", 0
    if command == "start":
        if args[-1] not in containers:
            return "", f"Error: No such container: {args[-1]}\n", 1
        containers[args[-1]]["running"] = not (scenario.get("proxy_dies") and args[-1] == "wardroom-egress")
        return args[-1] + "\n", "", 0
    if command == "stop":
        if args[-1] in containers:
            containers[args[-1]]["running"] = False
        return "", "", 0
    if command == "rm":
        containers.pop(args[-1], None)
        return "", "", 0
    if command == "inspect":
        box = containers.get(args[-1])
        if box is None:
            return "", f"Error: No such object: {args[-1]}\n", 1
        if "-f" in args:
            return ("true\n" if box["running"] else "false\n"), "", 0
        return json.dumps([{"Name": "/" + args[-1], "State": {"Running": box["running"], "Restarting": False},
                            "Config": {"Labels": box["labels"]},
                            "NetworkSettings": {"Networks": box["networks"]}}]) + "\n", "", 0
    if command == "exec":
        return scenario.get("exec_output", "ran in the fake sandbox\n"), "", int(scenario.get("exec_code", 0))
    if command == "logs":
        return scenario.get("logs", ""), "", 0
    return "", "", 0


if __name__ == "__main__":
    sys.exit(main())
