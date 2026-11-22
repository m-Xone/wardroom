"""Host integration check: real Docker + gVisor + a running Stoa. Not part of the pytest suite.

Run inside WSL on a provisioned host while Wardroom is running (so Stoa is up):

    ~/.local/share/wardroom/venv/bin/python core/tests/host_integration.py

It drives the same tool handlers agents use, against a throwaway database and workspace, and cleans up the
sandbox containers and the hosted app it creates.
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config, tools  # noqa: E402
from wardroom.app import App  # noqa: E402

APP_NAME = "wardroom-selftest-app"
failures: list[str] = []


def check(what: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {what}" + (f"   [{detail[:160]}]" if detail and not ok else ""))
    if not ok:
        failures.append(what)


def fetch(url: str) -> tuple[int, str]:
    """GET a *.localhost URL via loopback with the right Host header (no reliance on the resolver)."""
    host = url.split("//", 1)[1].split("/", 1)[0]
    port = host.rsplit(":", 1)[1]
    path = "/" + url.split("//", 1)[1].split("/", 1)[1] if "/" in url.split("//", 1)[1] else "/"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Host": host})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return 0, str(e)


async def main() -> int:
    app = App(replace(config.load(), home=Path(tempfile.mkdtemp(prefix="wardroom-it-")), llm_mode="mock"))
    thread = app.store.create_thread("Host integration")
    lead = app.store.agent_row(thread["lead_agent_id"])
    ws = app.cfg.workspace(thread["id"])

    async def tool(tool_name: str, /, **args) -> tuple[str, bool]:
        return await tools.execute(app, lead, tool_name, args)

    try:
        print("== prerequisites")
        probe = await app.sandboxes.probe(force=True)
        check("sandbox runtime available", probe["available"], probe["detail"])
        health = await app.stoa.health()
        check("stoa reachable with docker + runsc", bool(health and health.get("docker") and health.get("runtime") == "runsc"), str(health))
        if failures:
            return 1

        print("== sandbox through the agent tools")
        out, err = await tool("sandbox_exec", command="uname -sr && id -u && echo PATH_OK=$(command -v uv)")
        check("sandbox_exec runs under gVisor as an unprivileged user", not err and "gvisor" in out.lower() and "\n1000" in out, out)
        out, err = await tool("fs_write", path="proj/hello.py", content="import requests, cowsay\nprint('deps ok', requests.__version__)\n")
        out, err = await tool("sandbox_exec", command="uv pip install -q cowsay && python proj/hello.py", timeout_seconds=180)
        check("pip install from the internet, then run a workspace file", not err and "deps ok" in out, out)
        out, err = await tool("sandbox_exec", command="echo made-in-sandbox > proj/out.txt && node -e \"console.log('node', process.version)\"")
        check("node runs; sandbox writes the shared workspace", not err and "node v" in out and (ws / "proj" / "out.txt").read_text().strip() == "made-in-sandbox", out)
        out, err = await tool("fs_read", path="proj/out.txt")
        check("fs_read sees the sandbox's file", not err and "made-in-sandbox" in out, out)
        out, err = await tool("sandbox_exec", command="sleep 31.5 & sleep 31.5", timeout_seconds=2)
        check("a runaway command is killed at its timeout", not err and "timed out" in out, out)
        # (the container's own init is `sleep infinity`, so match the exact runaway; [.] keeps pgrep from matching itself)
        out, err = await tool("sandbox_exec", command="pgrep -f 'sleep 31[.]5' | wc -l")
        check("...and killed inside the container too", not err and out.strip().endswith("\n0"), out)
        out, err = await tool("sandbox_exec", command="curl -s -m 4 -o /dev/null -w '%{http_code}' http://10.87.0.1:7700/api/health; echo; curl -s -m 4 -o /dev/null -w '%{http_code}' http://10.87.0.1:7800/api/health; echo")
        check("the sandbox cannot reach the Wardroom or Stoa control planes", not err and "200" not in out, out)

        print("== a second, offline sandbox")
        out, err = await tool("sandbox_create", name="offline", network="none")
        check("sandbox_create (network none)", not err and '"none"' in out, out)
        out, err = await tool("sandbox_exec", sandbox="offline", command="curl -s -m 4 https://pypi.org >/dev/null; echo rc=$?")
        check("offline sandbox has no network", not err and "rc=0" not in out, out)
        out, err = await tool("sandbox_exec", sandbox="offline", command="cat /workspace/proj/out.txt")
        check("but shares the thread workspace", not err and "made-in-sandbox" in out, out)

        print("== preview of a server running in a sandbox")
        await tool("fs_write", path="site/index.html", content="<h1>preview works</h1>")
        out, err = await tool("sandbox_exec", command="python3 -m http.server 8123 --bind 0.0.0.0", workdir="site", background=True)
        check("background job starts", not err and "log_path" in out, out)
        out, err = await tool("sandbox_expose", port=8123)
        url = json.loads(out)["url"] if not err else ""
        check("sandbox_expose returns a preview URL", bool(url), out)
        body = (0, "")
        for _ in range(20):
            body = fetch(url)
            if body[0] == 200:
                break
            await asyncio.sleep(0.5)
        check(f"preview URL serves the sandbox's server ({url})", body[0] == 200 and "preview works" in body[1], str(body)[:200])

        print("== deploy a service app to Stoa")
        await tool("fs_write", path="svc/app.py", content=(
            "import os, pathlib\nfrom flask import Flask\napp = Flask(__name__)\n"
            "data = pathlib.Path(os.environ['STOA_DATA_DIR']) / 'hits'\n"
            "@app.get('/')\ndef index():\n"
            "    n = int(data.read_text()) + 1 if data.exists() else 1\n    data.write_text(str(n))\n"
            "    return f'service app v{os.environ.get(\"APP_VERSION\", \"?\")} hits={n}'\n"
            "app.run(host='0.0.0.0', port=int(os.environ['PORT']))\n"))
        await tool("fs_write", path="svc/requirements.txt", content="flask\n")
        out, err = await tool("deploy_app", name=APP_NAME, source_dir="svc", kind="service", start="python app.py",
                              install="uv pip install -q -r requirements.txt", port=8000, env={"APP_VERSION": "1"},
                              description="host integration test")
        check("deploy_app (service: install from the internet, then start)", not err and '"running"' in out, out)
        app_url = json.loads(out)["url"] if not err else f"http://{APP_NAME}.localhost:7800/"
        r = fetch(app_url)
        check(f"the app answers at {app_url}", r[0] == 200 and "service app v1 hits=1" in r[1], str(r)[:200])
        out, err = await tool("app_status", name=APP_NAME)
        check("app_status shows running with logs", not err and '"running"' in out and "Running on" in out, out[:300])
        info = await app.sandboxes._docker("inspect", "-f", "{{.HostConfig.Runtime}} {{.HostConfig.CapDrop}} {{.Config.User}}", f"stoa-app-{APP_NAME}")
        check("the app container runs under runsc with all caps dropped", info[0] == 0 and "runsc" in info[1] and "ALL" in info[1], info[1] + info[2])
        out, err = await tool("deploy_app", name=APP_NAME, source_dir="svc", kind="service", start="python app.py",
                              install="uv pip install -q -r requirements.txt", port=8000, env={"APP_VERSION": "2"})
        r = fetch(app_url)
        check("redeploy publishes release 2; /data persisted across releases", not err and "v2 hits=2" in r[1], out + str(r)[:120])
        await tool("fs_write", path="svc/app.py", content="raise SystemExit('boom: broken release')\n")
        out, err = await tool("deploy_app", name=APP_NAME, source_dir="svc", kind="service", start="python app.py", port=8000,
                              env={"APP_VERSION": "3"})
        check("a broken release is reported as a failed deploy", err and "failed" in out.lower(), out)
        r = (0, "")
        for _ in range(40):
            r = fetch(app_url)
            if r[0] == 200:
                break
            await asyncio.sleep(0.5)
        check("...and Stoa rolled back to the working release automatically", r[0] == 200 and "v2" in r[1], str(r)[:200])
    finally:
        print("== cleanup")
        try:
            await app.stoa.delete(APP_NAME)
        except Exception as e:  # noqa: BLE001
            print("  (app delete:", e, ")")
        await app.sandboxes.destroy_thread(thread["id"])
        left = await app.sandboxes._docker("ps", "-a", "--filter", f"label=wardroom.thread={thread['id']}", "--format", "{{.Names}}")
        check("sandbox containers removed", left[1].strip() == "", left[1])
        gone = fetch(f"http://{APP_NAME}.localhost:7800/")
        check("hosted app removed", gone[0] == 404, str(gone)[:80])
        await app.stoa.close()

    print()
    print("host integration passed" if not failures else f"host integration FAILED: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
