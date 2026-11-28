"""Helpers for host_egress.py: reporting, and shorthand for driving sandboxes and the container engine."""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

from wardroom.sandbox_backends import Engine, SandboxError

PROXY, NETWORK = "wardroom-egress", "wardroom-int"
TCP_PROBE = """\
import socket, sys
s = socket.socket()
s.settimeout(float(sys.argv[3]))
try:
    s.connect((sys.argv[1], int(sys.argv[2])))
    print("connected")
except socket.timeout:
    print("timeout")
except ConnectionRefusedError:
    print("refused")
except OSError as e:
    print("error:", e)
"""


def one_line(value: object, limit: int = 700) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit] + " …"


@dataclass
class Ran:
    """A command and what came of it. Printed in full on every check, so one run is enough to diagnose a failure."""
    command: str
    rc: int
    out: str

    def __str__(self) -> str:
        return f"$ {self.command[:220]} -> exit {self.rc}: {self.out[-400:]}"

    def has(self, *needles: str) -> bool:
        return all(n in self.out for n in needles)

    def status(self) -> int | None:
        """The `rc=N` that the command itself echoed (the exit status of the program under test)."""
        found = re.findall(r"\brc=(\d+)", self.out)
        return int(found[-1]) if found else None


class Report:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.passed = 0

    def check(self, what: str, ok: bool, observed: object = "") -> bool:
        print(f"  {'PASS' if ok else 'FAIL'}  {what}   [{one_line(observed)}]", flush=True)
        if ok:
            self.passed += 1
        else:
            self.failures.append(what)
        return bool(ok)

    def info(self, what: str, observed: object = "") -> None:
        print(f"  INFO  {what}   [{one_line(observed)}]", flush=True)


class Host:
    def __init__(self, app, report: Report):
        self.app, self.report = app, report
        self.engine = Engine(app.cfg.docker)

    async def docker(self, *args: str, timeout: float = 60) -> Ran:
        rc, out, err = await self.engine.run(*args, timeout=timeout)
        return Ran("docker " + " ".join(args), rc, (out + err).strip())

    async def exists(self, *inspect: str) -> bool:
        return (await self.docker(*inspect)).rc == 0

    async def sh(self, row: dict, command: str, timeout: int = 60) -> Ran:
        """Run a shell command in a sandbox through the same code path agents use."""
        try:
            result = await self.app.sandboxes.exec(row, command, timeout)
        except SandboxError as e:
            return Ran(command, -1, f"SandboxError: {e}")
        return Ran(command, result["exit_code"], result["output"])

    async def fetch(self, row: dict, url: str, timeout: int = 30, extra: str = "") -> Ran:
        """curl a URL; the output ends with `connect=<proxy's answer to CONNECT> code=<HTTP status> rc=<curl exit>`."""
        return await self.sh(row, f"curl -sS -m {timeout} {extra} -o /dev/null -w 'connect=%{{http_connect}} code=%{{http_code}}' "
                                  f"'{url}'; echo \" rc=$?\"", timeout + 20)

    async def page(self, row: dict, url: str, timeout: int = 20, extra: str = "") -> Ran:
        """curl a URL and keep the body (how a plain-HTTP refusal's message is read)."""
        return await self.sh(row, f"curl -sS -m {timeout} {extra} -w '\\ncode=%{{http_code}}' '{url}'; echo \" rc=$?\"", timeout + 20)

    async def tcp(self, row: dict, ip: str, port: int, wait: int = 5) -> str:
        """A raw TCP connection from inside a sandbox: 'connected' | 'timeout' | 'refused' | 'error: ...'."""
        script = self.app.cfg.workspace(row["thread_id"]) / ".hostcheck" / "tcp.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(TCP_PROBE, encoding="utf-8")
        ran = await self.sh(row, f"python3 /workspace/.hostcheck/tcp.py {ip} {port} {wait}", wait + 25)
        return ran.out.strip().splitlines()[-1] if ran.out.strip() else f"no output (exit {ran.rc})"

    async def settle(self) -> None:
        """Let the reconciliation that a policy change schedules finish."""
        await asyncio.gather(*list(self.app.sandboxes.egress._tasks), return_exceptions=True)

    async def diagnose_proxy(self) -> None:
        self.report.info("policy file", self.app.sandboxes.egress.policy_path.read_text(encoding="utf-8")
                         if self.app.sandboxes.egress.policy_path.is_file() else "missing")
        for args in (("logs", "--tail", "30", PROXY), ("exec", PROXY, "cat", "/etc/resolv.conf"),
                     ("exec", PROXY, "python3", "-c", "import socket; print(socket.getaddrinfo('pypi.org', 443)[:2])")):
            self.report.info("proxy diagnostics", await self.docker(*args))
        print("        (if the proxy cannot resolve names, rerun with WARDROOM_SANDBOX_DNS=1.1.1.1,8.8.8.8 in the "
              "environment: the proxy container is then created with those resolvers)", flush=True)

    async def cleanup(self, threads: list[str], proxy_existed: bool, net_existed: bool) -> None:
        await self.settle()
        for row in self.app.db.all("SELECT container FROM sandboxes WHERE container != ''"):     # every row here is ours
            await self.docker("rm", "-f", row["container"])
        left = [(await self.docker("ps", "-a", "--filter", f"label=wardroom.thread={t}", "--format", "{{.Names}}")).out for t in threads]
        self.report.check("cleanup: every sandbox container this run created is gone", not any(x.strip() for x in left), left)
        if proxy_existed:
            print(f"  kept    {PROXY} (it existed before this run)")
        else:
            self.report.info(f"removed {PROXY} (created by this run)", await self.docker("rm", "-f", PROXY))
        if net_existed:
            print(f"  kept    {NETWORK} (it existed before this run)")
        else:
            self.report.info(f"removed {NETWORK} (created by this run)", await self.docker("network", "rm", NETWORK))
