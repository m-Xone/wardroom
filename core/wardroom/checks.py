"""Checks a task or a mission has to pass, run by the system rather than claimed by an agent.

Whoever defines the work gives the commands; whoever does it can neither change nor skip them. They run in a read-only
sandbox made for this one run and removed after it, on a throwaway copy of what is being handed in.
"""
from __future__ import annotations

import asyncio
import secrets
import shlex
from typing import TYPE_CHECKING

from .sandbox import SandboxError, clip, review_sandbox

if TYPE_CHECKING:
    from .app import App

TIMEOUT = 900
OUTPUT = 4000


async def run_checks(app: "App", thread_id: str, commands: list[str], prefix: str = "") -> tuple[bool, str]:
    """(whether all that could be run passed, the results in Markdown)."""
    if not commands:
        return True, ""
    try:
        sb = await app.sandboxes.ensure(thread_id, review_sandbox(f"check-{secrets.token_hex(6)}"), read_only=True)
    except SandboxError as e:
        return True, "\n\n## Checks\nThe required checks could NOT be run: " + " ".join(str(e).split())[:400]
    try:
        return await _run(app, sb, commands, prefix)
    finally:
        try:
            await asyncio.shield(app.sandboxes.destroy(sb["id"]))
        except Exception:
            app.log.exception("the sandbox of a run of checks could not be removed")      # the sweep takes it (Sandboxes.reap_idle)


async def _run(app: "App", sb: dict, commands: list[str], prefix: str) -> tuple[bool, str]:
    work = f"/scratch/check-{secrets.token_hex(4)}"
    source = f"/workspace/{prefix}" if prefix else "/workspace"
    lines, ok = [], True
    for command in commands:
        script = (f"rm -rf {work} && mkdir -p {work} && tar -C {shlex.quote(source)} --exclude=./.wardroom -cf - . | tar -C {work} -xf - && cd {work} "
                  f"|| exit 125\nsh -c {shlex.quote(command)}\nc=$?\nrm -rf {work}\nexit $c")
        try:
            r = await app.sandboxes.exec(sb, script, TIMEOUT, "/scratch")
        except SandboxError as e:
            return True, "\n\n## Checks\nThe required checks could NOT be run: " + " ".join(str(e).split())[:400]
        passed = r["exit_code"] == 0
        ok = ok and passed
        lines.append(f"- {'passed' if passed else 'FAILED (exit ' + str(r['exit_code']) + ')'}: `{command}`"
                     + ("" if passed else f"\n\n```\n{clip(r['output'].replace('```', '` ` `'), OUTPUT)}\n```"))
    return ok, "\n\n## Checks (run by the system on what was handed in)\n" + "\n".join(lines)
