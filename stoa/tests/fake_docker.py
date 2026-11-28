"""A stand-in docker executable for the CLI wrapper tests.

Usage: ``python fake_docker.py <scenario.json> <docker args...>``. Appends the docker arguments it
received to ``scenario["record"]`` (one JSON list per line) and replies as the scenario dictates:
``scenario["replies"][<subcommand>] = {"stdout": ..., "stderr": ..., "code": ...}``. A key may also be the
first few arguments joined by spaces (``"network create"``, ``"info --format"``); the longest match wins.
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    with open(sys.argv[1], encoding="utf-8") as handle:
        scenario = json.load(handle)
    args = sys.argv[2:]
    with open(scenario["record"], "a", encoding="utf-8") as handle:
        handle.write(json.dumps(args) + "\n")
    replies = scenario.get("replies", {})
    keys = (" ".join(args[:count]) for count in range(len(args), 0, -1))
    reply = next((replies[key] for key in keys if key in replies), {})
    sys.stdout.write(reply.get("stdout", ""))
    sys.stderr.write(reply.get("stderr", ""))
    return int(reply.get("code", 0))


if __name__ == "__main__":
    sys.exit(main())
