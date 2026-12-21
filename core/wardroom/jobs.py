"""Background jobs: commands that outlive the turn that started them (a training run, a long build, a server).

A job is a durable row. While it runs, its sandbox is not reaped for being idle; when it ends, or overruns the time
its owner expected, its owner is woken with the exit code and the end of its log. An agent can therefore start
something that takes hours, end its turn, and pay for nothing until there is something to look at.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

from .db import now, parse_ts
from .sandbox_backends import CONTAINER_MODES

if TYPE_CHECKING:
    from .app import App

POLL_SECONDS = 15
DEFAULT_KEEP_HOURS = 24
MAX_KEEP_HOURS = 24 * 7


class Jobs:
    def __init__(self, app: "App"):
        self.app = app
        self.db = app.db
        self._polling = False
        self._last = 0.0

    def add(self, agent: dict, sandbox: dict, command: str, job: dict, expect_minutes: float | None, keep_hours: float | None) -> dict:
        keep = max(1.0, min(float(keep_hours or DEFAULT_KEEP_HOURS), MAX_KEEP_HOURS))
        row = {"id": job["job"], "thread_id": agent["thread_id"], "agent_id": agent["id"], "sandbox_id": sandbox["id"],
               "command": command[:2000], "pid": str(job["pid"]), "log_path": job["log_path"], "status": "running",
               "started_at": now(), "keep_until": now(keep * 3600),
               "expect_until": now(float(expect_minutes) * 60) if expect_minutes else None}
        self.db.insert("jobs", row)
        return row

    def running(self, sandbox_id: str) -> list[dict]:
        return self.db.all("SELECT * FROM jobs WHERE sandbox_id=? AND status='running'", sandbox_id)

    def keeps_alive(self, sandbox_id: str) -> bool:
        return bool(self.db.val("SELECT COUNT(*) FROM main.jobs WHERE sandbox_id=? AND status='running' AND keep_until > ?", sandbox_id, now()))

    def awaited_by(self, agent_id: str) -> bool:
        """The agent has a job running that it said would take this long, so it is waiting, not stuck. A server it
        left running, with no expected end, does not count."""
        return bool(self.db.val("SELECT COUNT(*) FROM jobs WHERE agent_id=? AND status='running' AND expect_until > ?", agent_id, now()))

    def lost(self, sandbox_id: str, why: str) -> None:
        """The sandbox went away (stopped, destroyed, replaced) and took what was running in it."""
        for j in self.running(sandbox_id):
            self._finish(j, "lost", None, why)

    def _finish(self, j: dict, status: str, code: int | None, tail: str) -> None:
        if not self.db.run("UPDATE jobs SET status=?, exit_code=?, finished_at=? WHERE id=? AND status='running'",
                           status, code, now(), j["id"]).rowcount:
            return
        took = int((time.time() - parse_ts(j["started_at"]).timestamp()) // 60)
        what = f"finished with exit code {code}" if status == "done" else "was LOST before it finished"
        self._tell(j, f"Your background job {j['id']} {what} after {took} minutes.\n\nCommand: {j['command'][:500]}\nLog: {j['log_path']}\n\n"
                      f"{'The end of its log' if status == 'done' else 'Why'}:\n{tail or '(nothing)'}")

    def _tell(self, j: dict, body: str) -> None:
        agent = self.app.store.living_heir(j["agent_id"])
        if not agent:
            return
        # An agent whose work is over is not woken for a server it left behind.
        active = agent["role"] == "lead" or self.app.lineage.has_future(agent)
        self.app.store.push(agent["id"], "job_finished", body, sender="sandbox", data={"job_id": j["id"]}, wake=active)

    async def poll(self) -> None:
        if self._polling or time.monotonic() - self._last < POLL_SECONDS:
            return
        self._polling, self._last = True, time.monotonic()
        try:
            for j in self.db.all("SELECT * FROM jobs WHERE status='running'"):
                try:
                    await self._check(j)
                except Exception:
                    self.app.log.exception("could not check job %s", j["id"])
        finally:
            self._polling = False

    async def _check(self, j: dict) -> None:
        row = self.db.one("SELECT * FROM sandboxes WHERE id=?", j["sandbox_id"])
        if not row or row["status"] not in ("running", "creating"):
            self._finish(j, "lost", None, "its sandbox is no longer running")
            return
        state, code, tail = await self.app.sandboxes.job_state(row, j)
        if state == "unknown":
            return
        if state != "running":
            self._finish(j, state, code, tail)
        elif j["expect_until"] and j["expect_until"] <= now() and not j["overdue_told"]:
            self.db.update("jobs", j["id"], overdue_told=1)
            how = f"`kill {j['pid']}`" if self.app.sandboxes.row_mode(row) in CONTAINER_MODES else "`sandbox_destroy`, which ends all that runs in that sandbox"
            self._tell(j, f"Your background job {j['id']} is still running past the time you expected it to take. Look at its log "
                          f"({j['log_path']}) and decide whether to keep waiting, with `schedule_wakeup`, or to stop it ({how}).\n\n"
                          f"The end of its log:\n{tail or '(nothing yet)'}")
