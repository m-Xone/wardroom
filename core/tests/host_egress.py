"""Real-engine check of the sandbox tiers and the egress policy. Not part of the pytest suite.

Run on a provisioned Linux host (Docker Engine, runsc, the wardroom-sandbox image, the wardroom-sbx network and its
firewall), as a normal user in the docker group, from the repository root:

    ~/.local/share/wardroom/venv/bin/python core/tests/host_egress.py

It drives `Sandboxes` and the egress code directly, with the mock model provider, a throwaway data directory under
your home directory, and no listeners: it never touches ~/.local/share/wardroom or ports 7700/7800. It needs no
root. It creates sandbox containers, the `wardroom-int` network and the `wardroom-egress` proxy through the
product's own code, and removes them again (the network and the proxy only if this run created them).

It refuses to start if a `wardroom-egress` container already exists: that proxy belongs to an installation that is
using it, and this check could not run without replacing it. Each check prints PASS or FAIL with what was
observed; INFO lines are observations that are not judged. Exit status: 0 all passed, 1 a check failed, 2 not run.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.sandbox_backends import Engine  # noqa: E402

from host_egress_lib import NETWORK, PROXY, Host, Report  # noqa: E402

PYPI = "https://pypi.org/simple/pip/"
RUNTIME = "{{.HostConfig.Runtime}}"


async def main() -> int:
    if not sys.platform.startswith("linux"):
        print("host_egress.py checks a provisioned Linux host; this is not one.")
        return 2
    base = replace(config.load(), llm_mode="mock", stoa_url="http://127.0.0.1:1", sandbox_mode="auto",
                   sandbox_uid=os.getuid(), egress_direct=None)
    engine = Engine(base.docker)
    proxy_existed = (await engine.run("inspect", "--type", "container", PROXY, timeout=30))[0] == 0
    net_existed = (await engine.run("network", "inspect", NETWORK, timeout=30))[0] == 0
    if proxy_existed:
        print(f"Not run: a container named {PROXY} already exists. It is the egress proxy of an installation on this\n"
              "machine, and this check would have to replace it. Stop that Wardroom and remove the container\n"
              f"(docker rm -f {PROXY}), or run this where no proxied sandboxes are in use.")
        return 2
    home = Path(tempfile.mkdtemp(prefix="wardroom-egress-check-", dir=str(Path.home())))
    print(f"data directory: {home}")
    print(f"will remove at the end: the sandbox containers this run creates; {PROXY}; "
          + (f"NOT {NETWORK} (it already exists)" if net_existed else NETWORK))
    app = App(replace(base, home=home))
    sb, egress, report = app.sandboxes, app.sandboxes.egress, Report()
    h = Host(app, report)
    check, info = report.check, report.info
    threads: list[str] = []
    s: dict = {}

    def policy(**patch) -> None:
        app.apply_global_settings({"egress": patch})

    async def tiers() -> bool:
        p = await sb.probe(force=True)
        e = p["egress"]
        check("1 probe: gvisor tier on docker, direct bridge present, default policy public",
              (p["mode"], p["engine"], e["direct_available"], e["default_mode"]) == ("gvisor", "docker", True, "public"),
              {"mode": p["mode"], "engine": p["engine"], "runtime": p["runtime"], "detail": p["detail"], "egress": e})
        return p["mode"] in ("gvisor", "container")

    async def direct() -> None:
        s["a"] = a = app.store.create_thread("host egress A")["id"]
        threads.append(a)
        s["direct"] = row = await sb.ensure(a)
        runtime = (await h.docker("inspect", "-f", RUNTIME, row["container"])).out
        check("2.1 with the default policy the sandbox is on the direct bridge, under runsc",
              (row["egress"], row["mode"], runtime) == ("direct", "gvisor", "runsc"), f"egress={row['egress']} mode={row['mode']} runtime={runtime}")
        r = await h.fetch(row, PYPI)
        check("2.2 direct sandbox fetches " + PYPI, r.has("code=200"), r)
        found = await h.docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
        gateway = found.out if found.rc == 0 and found.out.replace(".", "").isdigit() else "172.17.0.1"
        for ip in dict.fromkeys([gateway, "10.87.0.1"]):
            for port in (7700, 22):
                got = await h.tcp(row, ip, port)
                # A dropped packet times out. "refused" would mean the host's own TCP stack answered: not dropped.
                check(f"2.3 direct sandbox cannot reach this host at {ip}:{port}", got not in ("connected", "refused"),
                      got + ("" if got == "timeout" else "  <- expected 'timeout' (dropped by the firewall)"))

    async def to_allowlist() -> None:
        old = s["direct"]
        policy(mode="allowlist")
        await h.settle()
        gone = await h.docker("inspect", "-f", "{{.State.Running}}", old["container"])
        check("3.1 tightening the policy takes the direct sandbox down at once", gone.rc != 0, gone)
        s["pa"] = row = await sb.ensure(s["a"])
        check("3.2 ensure() rebuilds it on the proxy route",
              row["id"] != old["id"] and row["egress"] == "proxy" and row["ip"].startswith("10.87.") and sb.row(old["id"])["status"] == "destroyed",
              f"egress={row['egress']} ip={row['ip']} new={row['id']} old={old['id']} old status={sb.row(old['id'])['status']}")
        net = await h.docker("network", "inspect", NETWORK, "-f", "{{.Internal}} {{(index .IPAM.Config 0).Subnet}}")
        check(f"3.3 {NETWORK} is an internal network on 10.87.32.0/20", net.out.split() == ["true", "10.87.32.0/20"], net)
        px = await h.docker("inspect", "-f", '{{.State.Running}} {{(index .NetworkSettings.Networks "wardroom-int").IPAddress}} '
                            "runtime={{.HostConfig.Runtime}} capdrop={{.HostConfig.CapDrop}} user={{.Config.User}}", PROXY)
        check(f"3.4 {PROXY} is running at its fixed address 10.87.32.2", px.out.split()[:2] == ["true", "10.87.32.2"], px)

    async def first_fetch(row: dict):
        r = await h.fetch(row, PYPI)
        for _ in range(20):                       # the proxy needs a moment to start listening the first time
            if r.has("connect=200"):
                break
            await asyncio.sleep(2)
            r = await h.fetch(row, PYPI)
        return r

    async def proxied() -> None:
        pa = s["pa"]
        r = await first_fetch(pa)
        if not check("4.1 proxied sandbox fetches " + PYPI + " (CONNECT through the proxy)", r.has("connect=200", "code=200"), r):
            await h.diagnose_proxy()
        r = await h.sh(pa, "rm -rf /tmp/pipcheck; python3 -m pip download -q --disable-pip-version-check --no-deps -d /tmp/pipcheck six; "
                           "echo \" rc=$?\"; ls /tmp/pipcheck", 240)
        check("4.2 pip downloads a package through the proxy", r.status() == 0 and "six-" in r.out, r)
        r = await h.fetch(pa, "https://example.com/")
        check("4.3 https://example.com is refused: the proxy answers CONNECT with 403", r.has("connect=403"), r)
        r = await h.page(pa, "http://example.com/")
        check("4.4 the refusal names the host and says only the user can allow it",
              r.has("code=403", "Blocked by the Wardroom egress policy", "example.com", "Only the user can allow it"), r)
        r = await h.fetch(pa, "https://pypi.org/", timeout=10, extra="--noproxy '*'")
        check("4.5 a client that ignores the proxy cannot connect", r.status() not in (0, None) and not r.has("code=200"), r)
        got = await h.tcp(pa, "1.1.1.1", 443)
        check("4.6 a raw TCP connection to 1.1.1.1:443 fails", got != "connected", got)
        r = await h.sh(pa, "getent ahosts pypi.org; echo \" rc=$?\"", 90)
        check("4.7 there is no DNS inside a proxied sandbox", r.status() not in (0, None), r)

        policy(allow=["*.example.com"])
        await h.settle()
        r = await h.fetch(pa, "https://www.example.com/")
        check("4.8 allowing '*.example.com' opens www.example.com", r.has("connect=200"), r)
        r = await h.fetch(pa, "https://example.com/")
        check("4.9 ... but not example.com itself (a wildcard covers subdomains only)", r.has("connect=403"), r)
        r = await h.fetch(pa, "https://1.1.1.1/")
        check("4.10 a public IP literal that is not listed is refused", r.has("connect=403"), r)
        policy(allow=["*.example.com", "1.1.1.1"])
        r = await h.fetch(pa, "https://1.1.1.1/")
        check("4.11 a listed public IP literal is reachable", r.has("connect=200"), r)
        try:
            egress.apply({"allow": ["10.87.0.1"]})
            refused = "accepted (it must not be)"
        except ValueError as e:
            refused = f"ValueError: {e}"
        check("4.12 the settings API refuses to list a private address", refused.startswith("ValueError"), refused)
        r = await h.page(pa, "http://169.254.169.254/latest/meta-data/")
        check("4.13 the cloud metadata address is refused", r.has("code=403", "Blocked by the Wardroom egress policy"), r)
        # Defence in depth: put private destinations on the list behind the API's back, and see the proxy refuse them
        # anyway. `localhost` is a name that resolves (in the proxy's own /etc/hosts) to a private address.
        saved = app.db.get_setting("egress")
        app.db.set_setting("egress", {**egress.settings(), "allow": egress.settings()["allow"] + ["localhost", "10.87.0.1", "169.254.169.254"]})
        egress.write_policy()
        try:
            r = await h.page(pa, "http://localhost/", extra="--noproxy '' -x http://10.87.32.2:3128")
            check("4.14 a listed NAME that resolves to a private address is still refused", r.has("code=403", "private"), r)
            r = await h.page(pa, "http://10.87.0.1/")
            check("4.15 a listed private IP literal (this host's bridge address) is still refused", r.has("code=403", "private"), r)
            r = await h.page(pa, "http://169.254.169.254/latest/meta-data/")
            check("4.16 the metadata address is refused even when listed", r.has("code=403", "private"), r)
        finally:
            app.db.set_setting("egress", saved)
            egress.write_policy()

    async def per_thread() -> None:
        s["b"] = b = app.store.create_thread("host egress B")["id"]
        threads.append(b)
        s["pb"] = pb = await sb.ensure(b)
        egress.set_thread_allow(b, ["example.org"])
        await h.settle()
        r = await h.fetch(pb, "https://example.org/")
        check("5.1 thread B's egress_allow lets B's sandbox reach example.org", pb["egress"] == "proxy" and r.has("connect=200"), r)
        r = await h.fetch(s["pa"], "https://example.org/")
        check("5.2 ... and does nothing for thread A's sandbox", r.has("connect=403"), r)

    async def log() -> None:
        await asyncio.sleep(1)
        n = egress.ingest()
        rows = app.db.all("SELECT * FROM egress_log WHERE action='deny' AND host='example.com'")
        check("6.1 egress_log holds the example.com denials with thread A's thread and sandbox ids",
              bool(rows) and all(r["thread_id"] == s["a"] and r["sandbox_id"] == s["pa"]["id"] for r in rows),
              f"ingested {n} lines; {len(rows)} rows; expected thread={s['a']} sandbox={s['pa']['id']}; last={rows[-1] if rows else None}")
        allowed = app.db.val("SELECT COUNT(*) FROM egress_log WHERE action='allow' AND host='pypi.org'")
        check("6.2 allowed requests are logged too", allowed > 0, f"{allowed} allow rows for pypi.org")
        events = [json.loads(e["data"]) for e in app.db.all("SELECT data FROM events WHERE type='egress.event'")]
        check("6.3 an egress.event was emitted for the denial", any(e.get("host") == "example.com" and e.get("action") == "deny" for e in events),
              f"{len(events)} events; hosts={sorted({str(e.get('host')) for e in events})}")
        blocked = egress.blocked(s["a"])
        check("6.4 the blocked list offers example.com, not yet allowed", any(x["host"] == "example.com" and not x["allowed"] for x in blocked),
              [(x["host"], x["count"], x["allowed"]) for x in blocked])

    async def neighbours() -> None:
        pa, pb = s["pa"], s["pb"]
        await sb.exec_background(pb, "python3 -m http.server 8099 --bind 0.0.0.0")
        await asyncio.sleep(3)
        info("7 sandbox A -> sandbox B's open port on wardroom-int (blocked only once the new ops/firewall.sh is installed)",
             f"A->B {pb['ip']}:8099 = {await h.tcp(pa, pb['ip'], 8099)}; B->itself = {await h.tcp(pb, '127.0.0.1', 8099)} (must be 'connected' for the first to mean anything)")

    async def offline() -> None:
        off = await sb.ensure(s["a"], "offline", network="none")
        r = await h.fetch(off, PYPI, timeout=8)
        out, to_proxy = await h.tcp(off, "1.1.1.1", 443), await h.tcp(off, "10.87.32.2", 3128)
        check("8 a sandbox created with network 'none' has no connectivity at all",
              off["egress"] == "none" and not r.has("code=200") and "connected" not in (out, to_proxy),
              f"egress={off['egress']} | {r} | 1.1.1.1:443 {out} | proxy {to_proxy}")

    async def back_to_public() -> None:
        pa = s["pa"]
        policy(mode="public")
        await h.settle()
        gone = await h.docker("inspect", "-f", "{{.State.Running}}", pa["container"])
        check("9.1 loosening the policy to public takes the proxied sandbox down", gone.rc != 0, gone)
        row = await sb.ensure(s["a"])
        r = await h.fetch(row, PYPI)
        check("9.2 ... and ensure() rebuilds it on the direct route", row["id"] != pa["id"] and row["egress"] == "direct" and r.has("code=200"),
              f"egress={row['egress']} | {r}")

    async def container_tier() -> None:
        sb.cfg = replace(sb.cfg, sandbox_mode="container")           # what WARDROOM_SANDBOX_MODE=container sets
        d = await sb.detection(force=True)
        check("10.1 forcing the container tier gives it (gVisor is installed but not used)", d.mode == "container",
              f"mode={d.mode} runtime={d.runtime} detail={d.detail}")
        policy(mode="allowlist")
        await h.settle()
        row = await sb.ensure(s["a"])
        runtime = (await h.docker("inspect", "-f", RUNTIME, row["container"])).out
        r = await h.sh(row, "echo ran-as-$(id -u)")
        check("10.2 a sandbox starts without runsc and runs a command", row["mode"] == "container" and runtime not in ("", "runsc") and r.has("ran-as-"),
              f"mode={row['mode']} runtime={runtime} | {r}")
        r = await first_fetch(row)
        check("10.3 container tier, allowlist: an allowed host is reachable through the proxy", row["egress"] == "proxy" and r.has("connect=200", "code=200"),
              f"egress={row['egress']} | {r}")
        r = await h.fetch(row, "https://example.com/")
        check("10.4 container tier, allowlist: a host that is not listed is refused", r.has("connect=403"), r)

    sections = [("public policy on the direct bridge", direct), ("switch to allowlist: the proxy route", to_allowlist),
                ("inside a proxied sandbox", proxied), ("per-thread allowlist", per_thread), ("decision log", log),
                ("neighbouring sandboxes", neighbours), ("network none", offline), ("switch back to public", back_to_public),
                ("container tier, forced", container_tier)]
    try:
        print("== probe")
        if await tiers():
            for title, section in sections:
                print(f"== {title}")
                try:
                    await section()
                except Exception as e:      # one broken step must not hide the results of the others
                    check(f"{title}: ran to the end", False, f"{e.__class__.__name__}: {e}")
        else:
            print("  no container tier is available here, so nothing else can be checked")
    finally:
        print("== cleanup")
        await h.cleanup(threads, proxy_existed, net_existed)
        await app.stoa.close()
        app.db.conn.close()
        if report.failures:
            print(f"  kept    {home} (policy file and proxy log, for diagnosis; delete it when done)")
        else:
            shutil.rmtree(home, ignore_errors=True)

    print()
    print(f"host egress check passed ({report.passed} checks)" if not report.failures
          else f"host egress check FAILED ({len(report.failures)} of {report.passed + len(report.failures)}): {report.failures}")
    return 1 if report.failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
