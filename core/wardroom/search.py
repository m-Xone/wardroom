"""Searching files with a regular expression that an agent wrote.

Some patterns take practically forever on some lines, and Python's `re` lets nothing else in the process run meanwhile.
So the search is a program of its own, which is ended when it takes too long.
"""
from __future__ import annotations

import asyncio
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path

if __package__:
    from .procenv import child_env
    from .safefs import Tree
    from .stoa_client import SKIP_DIRS

SECONDS, LIMIT, MAX_FILE, MAX_LINE = 15, 200, 2_000_000, 240


def find(tree: "Tree", under: str, shown: str, pattern: str, glob: str | None, skip: set[str]) -> list[str]:
    rx, wanted, out = re.compile(pattern), fnmatch.translate(glob) if glob else "", []
    try:
        for rel, st in tree.files(skip, under):
            if st.st_size > MAX_FILE or (wanted and not re.match(wanted, rel.rsplit("/", 1)[-1])):
                continue
            try:
                data, _ = tree.read(f"{under}/{rel}" if under else rel, MAX_FILE)
            except OSError:
                continue
            if b"\x00" in data[:8192]:
                continue
            for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
                if rx.search(line):
                    out.append(f"{shown}/{rel}:{n}: {line.strip()[:MAX_LINE]}" if shown else f"{rel}:{n}: {line.strip()[:MAX_LINE]}")
                    if len(out) >= LIMIT:
                        return out
    except OSError:
        pass
    return out


async def search(tree: "Tree", under: str, shown: str, pattern: str, glob: str | None) -> list[str]:
    """At most LIMIT lines, as `file:line: text`. TimeoutError when it took too long."""
    asked = json.dumps({"root": str(tree.root), "under": under, "shown": shown, "pattern": pattern, "glob": glob, "skip": sorted(SKIP_DIRS)})

    def run() -> list[str]:
        try:
            done = subprocess.run([sys.executable, "-I", __file__], input=asked.encode(), capture_output=True, timeout=SECONDS, env=child_env())
        except subprocess.TimeoutExpired:
            raise TimeoutError from None
        if done.returncode:
            raise RuntimeError("the search program failed")
        return json.loads(done.stdout)
    return await asyncio.to_thread(run)


if __name__ == "__main__":
    import importlib.util
    spec = importlib.util.spec_from_file_location("safefs", Path(__file__).with_name("safefs.py"))
    safefs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(safefs)
    a = json.loads(sys.stdin.buffer.read())
    sys.stdout.buffer.write(json.dumps(find(safefs.Tree(Path(a["root"])), a["under"], a["shown"], a["pattern"], a["glob"], set(a["skip"]))).encode())
