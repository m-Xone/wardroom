"""Real-engine check of the read-only sandbox that review roles work in. Not part of the pytest suite.

Run on a provisioned Linux host, as a normal user in the docker group, from the repository root:

    ~/.local/share/wardroom/venv/bin/python core/tests/host_review_sandbox.py

Reviewers, challengers, fact-checkers and the inspector may read and run the work but not change it. That is
enforced by the mount, not by a tool refusing: this script proves the mount on a real engine, under gVisor and
under the plain container tier. It uses the mock model provider, a throwaway data directory under your home
directory and the default (public) network policy, so it creates no proxy and no network. It removes the
containers it creates. Exit status: 0 all passed, 1 a check failed, 2 not run.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import config  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.sandbox import review_sandbox  # noqa: E402

from host_egress_lib import Host, Report  # noqa: E402


async def one_tier(app: App, h: Host, report: Report, label: str, expect_mode: str) -> None:
    check = report.check
    sb = app.sandboxes
    thread = app.store.create_thread(f"Review sandbox check ({label})")["id"]
    workspace = app.cfg.workspace(thread)
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "work.txt").write_text("the work under review\n", encoding="utf-8")

    main = await sb.ensure(thread, "main")
    review = await sb.ensure(thread, review_sandbox("one"))
    check(f"{label}: the review sandbox is a separate, read-only one in the {expect_mode} tier",
          (review["id"] != main["id"], sb.obj(review)["read_only"], sb.obj(main)["read_only"], sb.obj(review)["mode"])
          == (True, True, False, expect_mode),
          {"review": {k: sb.obj(review)[k] for k in ("name", "mode", "runtime", "read_only", "egress")},
           "main read_only": sb.obj(main)["read_only"]})

    r = await h.sh(review, "cat /workspace/work.txt; echo \" rc=$?\"")
    check(f"{label}: a reviewer can read the work", r.status() == 0 and r.has("the work under review"), r)

    r = await h.sh(review, "echo changed > /workspace/work.txt; echo \" rc=$?\"")
    check(f"{label}: a reviewer cannot overwrite a file in the workspace", r.status() != 0, r)
    r = await h.sh(review, "touch /workspace/new-file; echo \" rc=$?\"")
    check(f"{label}: ... nor create one", r.status() != 0 and not (workspace / "new-file").exists(), r)
    r = await h.sh(review, "rm -f /workspace/work.txt; echo \" rc=$?\"; mkdir /workspace/d; echo \" rc=$?\"")
    check(f"{label}: ... nor delete one or make a directory",
          (workspace / "work.txt").exists() and not (workspace / "d").exists(), r)
    r = await h.sh(review, "mount -o remount,rw /workspace 2>&1; echo \" rc=$?\"; touch /workspace/after-remount 2>&1; echo \" rc=$?\"")
    check(f"{label}: ... nor remount it writable", not (workspace / "after-remount").exists(), r)
    check(f"{label}: the work on the host is unchanged",
          (workspace / "work.txt").read_text(encoding="utf-8") == "the work under review\n",
          sorted(p.name for p in workspace.iterdir()))

    r = await h.sh(review, "echo notes > /scratch/notes.txt && cat /scratch/notes.txt; echo \" rc=$?\"")
    check(f"{label}: /scratch is writable", r.status() == 0 and r.has("notes"), r)
    # HOME is the image's own home for the stock image (inside the container, not the workspace) and /scratch otherwise.
    r = await h.sh(review, "case \"$HOME\" in /workspace*) echo home-in-workspace;; esac; touch \"$HOME/.probe\"; echo \" rc=$?\"; echo home=$HOME")
    check(f"{label}: the reviewer's HOME is writable and is not in the workspace",
          r.status() == 0 and not r.has("home-in-workspace"), r)
    r = await h.sh(review, "cd /scratch && cp /workspace/work.txt copy.txt && python3 -c \"print(open('copy.txt').read().strip())\"; echo \" rc=$?\"")
    check(f"{label}: a reviewer can copy the work out and run code on the copy", r.status() == 0 and r.has("the work under review"), r)

    r = await h.sh(main, "echo edited-by-the-author >> /workspace/work.txt; echo \" rc=$?\"")
    check(f"{label}: the ordinary sandbox can still write the workspace", r.status() == 0, r)
    r = await h.sh(review, "tail -1 /workspace/work.txt")
    check(f"{label}: ... and the reviewer sees that change (same workspace, not a copy)", r.has("edited-by-the-author"), r)
    r = await h.sh(main, "ls /scratch 2>&1; echo \" rc=$?\"")
    report.info(f"{label}: what the ordinary sandbox sees at /scratch (it should not see the reviewer's notes)", r)
    check(f"{label}: the reviewer's scratch is not visible from the ordinary sandbox", not r.has("notes.txt"), r)

    other = await sb.ensure(thread, review_sandbox("two"))
    r = await h.sh(other, "ls -A /scratch")
    check(f"{label}: another reviewer has a sandbox of its own, and does not see the first one's notes",
          other["id"] != review["id"] and not r.has("notes.txt"), r)

    again = await sb.ensure(thread, review_sandbox("one"))
    check(f"{label}: asking again returns the same review sandbox", again["id"] == review["id"], again["id"])


async def main() -> int:
    if not sys.platform.startswith("linux"):
        print("host_review_sandbox.py checks a provisioned Linux host; this is not one.")
        return 2
    base = replace(config.load(), llm_mode="mock", stoa_url="http://127.0.0.1:1", sandbox_mode="auto",
                   sandbox_uid=os.getuid(), egress_direct=None)
    home = Path(tempfile.mkdtemp(prefix="wardroom-review-check-", dir=str(Path.home())))
    print(f"data directory: {home}")
    app = App(replace(base, home=home))
    report = Report()
    h = Host(app, report)
    ok = False
    try:
        probe = await app.sandboxes.probe(force=True)
        print(f"== tier in force: {probe['mode']} ({probe['detail']})")
        if probe["mode"] != "gvisor":
            print("Not run: this check expects the gvisor tier to be available.")
            return 2
        print("== gvisor")
        await one_tier(app, h, report, "gvisor", "gvisor")
        print("== container tier, forced")
        app.sandboxes.cfg = replace(app.sandboxes.cfg, sandbox_mode="container")
        probe = await app.sandboxes.probe(force=True)
        if report.check("forcing the container tier gives it", probe["mode"] == "container", probe["detail"]):
            await one_tier(app, h, report, "container", "container")
        ok = not report.failures
    finally:
        for row in app.db.all("SELECT container FROM sandboxes WHERE container != ''"):       # every row here is ours
            await h.docker("rm", "-f", row["container"])
        left = (await h.docker("ps", "-a", "--filter", "name=wardroom-sbx-", "--format", "{{.Names}} {{.Labels}}")).out
        ours = [line for line in left.splitlines() if any(t["id"] in line for t in app.db.all("SELECT id FROM threads"))]
        report.check("cleanup: every container this run created is gone", not ours, ours)
        if ok and not report.failures:
            shutil.rmtree(home, ignore_errors=True)
        else:
            print(f"kept for inspection: {home}")
    print(f"\nreview sandbox check {'passed' if not report.failures else 'FAILED'} "
          f"({report.passed} passed, {len(report.failures)} failed)")
    for f in report.failures:
        print(f"  failed: {f}")
    return 0 if not report.failures else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
