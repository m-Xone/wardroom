from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from stoa.docker import Docker, DockerError, DockerUnavailable, RunSpec, build_script, run_args

FAKE = Path(__file__).with_name("fake_docker.py")

SPEC = RunSpec(
    app="trip-planner", release=3, release_dir=Path("/srv/stoa/apps/trip-planner/releases/3"),
    data_dir=Path("/srv/stoa/apps/trip-planner/data"), port=3000, start="node server.js", install="npm ci",
    env={"NODE_ENV": "production", "GREETING": "hello world; $(id) `id` 'q' \"dq\""},
    image="wardroom-sandbox:latest", runtime="runsc", network="stoa-apps", resolv_conf=Path("/srv/stoa/resolv.conf"),
)  # fmt: skip

INSTALL_SCRIPT = (
    "(\nset -e\nnpm ci\n)\n"
    '[ "$?" -eq 0 ] || { echo "stoa: install command failed" >&2; exit 70; }\n'
    "node server.js"
)

EXPECTED_RUN = [
    "run", "-d",
    "--name", "stoa-app-trip-planner",
    "--runtime", "runsc",
    "--network", "stoa-apps",
    "--cap-drop", "ALL",
    "--security-opt", "no-new-privileges",
    "--pids-limit", "512",
    "--memory", "2g",
    "--cpus", "2",
    "--restart", "unless-stopped",
    "--label", "stoa.app=trip-planner",
    "--label", "stoa.release=3",
    "-v", f"{Path('/srv/stoa/apps/trip-planner/releases/3')}:/app",
    "-v", f"{Path('/srv/stoa/apps/trip-planner/data')}:/data",
    "-w", "/app",
    "-e", "PORT=3000",
    "-e", "STOA_APP=trip-planner",
    "-e", "STOA_DATA_DIR=/data",
    "-v", f"{Path('/srv/stoa/resolv.conf')}:/etc/resolv.conf:ro",
    "-e", "NODE_ENV=production",
    "-e", "GREETING=hello world; $(id) `id` 'q' \"dq\"",
    "wardroom-sandbox:latest", "sh", "-c", INSTALL_SCRIPT,
]  # fmt: skip


def fake(tmp_path: Path, replies: dict[str, dict[str, Any]] | None = None) -> tuple[Docker, Path]:
    record = tmp_path / "record.jsonl"
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"record": str(record), "replies": replies or {}}), encoding="utf-8")
    return Docker([sys.executable, str(FAKE), str(scenario)]), record


def recorded(record: Path) -> list[list[str]]:
    return [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]


def test_run_args_are_exact() -> None:
    assert run_args(SPEC) == EXPECTED_RUN


def test_script_without_install_is_just_the_start_command() -> None:
    assert build_script(None, "python -m http.server $PORT") == "python -m http.server $PORT"
    assert build_script("", "x") == "x"


async def test_run_passes_argv_verbatim_without_a_shell(tmp_path: Path) -> None:
    docker, record = fake(tmp_path, {"run": {"stdout": "0123abcd\n"}})
    assert await docker.run(SPEC) == "0123abcd"
    assert recorded(record) == [EXPECTED_RUN]  # quotes, $(...) and newlines arrive untouched


async def test_inspect_parses_state_and_skips_missing_containers(tmp_path: Path) -> None:
    document = [{
        "Name": "/stoa-app-demo", "RestartCount": 2,
        "State": {"Status": "running", "Running": True, "Restarting": False, "ExitCode": 0, "StartedAt": "2026-11-15T10:00:00Z"},
        "Config": {"Labels": {"stoa.app": "demo", "stoa.release": "4"}},
        "NetworkSettings": {"Networks": {"stoa-apps": {"IPAddress": "10.87.16.2"}, "none": {"IPAddress": ""}}},
    }]  # fmt: skip
    reply = {"stdout": json.dumps(document), "stderr": "Error response from daemon: No such container: stoa-app-gone\n", "code": 1}
    docker, record = fake(tmp_path, {"inspect": reply})
    infos = await docker.inspect("stoa-app-demo", "stoa-app-gone")
    assert recorded(record) == [["inspect", "--type", "container", "stoa-app-demo", "stoa-app-gone"]]
    assert set(infos) == {"stoa-app-demo"}
    info = infos["stoa-app-demo"]
    assert (info.status, info.running, info.restarting, info.restart_count) == ("running", True, False, 2)
    assert info.ips == {"stoa-apps": "10.87.16.2"}
    assert info.labels["stoa.release"] == "4"
    assert await docker.inspect() == {}


async def test_remove_stop_logs_and_list(tmp_path: Path) -> None:
    replies = {
        "rm": {"stderr": "Error response from daemon: No such container: stoa-app-demo\n", "code": 1},
        "logs": {"stdout": "line one\n", "stderr": "line two\n"},
        "ps": {"stdout": "stoa-app-a\nstoa-app-b\n"},
    }
    docker, record = fake(tmp_path, replies)
    await docker.remove("stoa-app-demo")  # missing container: not an error
    await docker.stop("stoa-app-demo")
    logs = await docker.logs("stoa-app-demo", 50)
    assert "line one" in logs and "line two" in logs  # stdout and stderr are merged
    assert await docker.list_names("label=stoa.app") == ["stoa-app-a", "stoa-app-b"]
    assert recorded(record) == [
        ["rm", "-f", "stoa-app-demo"],
        ["stop", "-t", "10", "stoa-app-demo"],
        ["logs", "--tail", "50", "stoa-app-demo"],
        ["ps", "-a", "--filter", "label=stoa.app", "--format", "{{.Names}}"],
    ]


async def test_info_reports_runtimes(tmp_path: Path) -> None:
    docker, record = fake(tmp_path, {"info": {"stdout": '{"runc":{"path":"runc"},"runsc":{"path":"/usr/bin/runsc"}}\n'}})
    info = await docker.info()
    assert info.available and info.runtimes == {"runc", "runsc"}
    assert recorded(record) == [["info", "--format", "{{json .Runtimes}}"]]


async def test_daemon_down_and_missing_binary_mean_unavailable(tmp_path: Path) -> None:
    down = {"stderr": "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?\n", "code": 1}
    docker, _ = fake(tmp_path, {"info": down, "inspect": down, "run": down})
    assert (await docker.info()).available is False
    with pytest.raises(DockerUnavailable):
        await docker.inspect("stoa-app-demo")
    with pytest.raises(DockerUnavailable):
        await docker.run(SPEC)
    missing = Docker([str(tmp_path / "no-such-docker-binary")])
    assert (await missing.info()).available is False
    with pytest.raises(DockerUnavailable):
        await missing.remove("stoa-app-demo")


async def test_other_failures_raise_with_the_cli_message(tmp_path: Path) -> None:
    docker, _ = fake(tmp_path, {"run": {"stderr": "docker: Error response from daemon: unknown or invalid runtime name: runsc.\n", "code": 125}})
    with pytest.raises(DockerError, match="invalid runtime name") as raised:
        await docker.run(SPEC)
    assert not isinstance(raised.value, DockerUnavailable)
