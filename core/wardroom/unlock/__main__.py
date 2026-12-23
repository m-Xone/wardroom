"""`python -m wardroom.unlock serve | check | forget-keys <user id> <reason> | set-up-again <admin> <admin> <reason>`, in core/, with Wardroom's
settings and its own."""
from __future__ import annotations

import asyncio
import logging
import os
import sys

USE = "python -m wardroom.unlock serve | check | forget-keys <user id> <reason> | set-up-again <administrator id> <administrator id> <reason>"


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not argv or argv[0] not in ("serve", "check", "forget-keys", "set-up-again") or (argv[0] == "forget-keys" and len(argv) < 3) or \
            (argv[0] == "set-up-again" and len(argv) < 4):
        print(USE, file=sys.stderr)
        return 2
    from . import from_environment
    try:
        unlock, unlock_url, web_dir = from_environment(os.environ)
    except (ValueError, RuntimeError) as e:
        logging.getLogger("wardroom").error("%s", e)
        return 5
    if argv[0] == "check":
        broken = unlock.store.broken_link()
        asyncio.run(unlock.catch_up())
        left = len(unlock.store.unrecorded())
        print(f"The chain {'breaks at entry ' + str(broken) if broken else 'holds'}. {left} entries are not confirmed by the log yet.")
        return 1 if broken or left else 0
    if argv[0] == "forget-keys":
        print(f"{asyncio.run(unlock.forget_keys(argv[1], ' '.join(argv[2:])))} security keys forgotten. They can register new ones.")
        return 0
    if argv[0] == "set-up-again":
        from .service import Refused
        try:
            done = asyncio.run(unlock.set_up_again(argv[1:3], " ".join(argv[3:])))
        except Refused as e:
            print(e, file=sys.stderr)
            return 1
        print(f"Until {done['until']} (UTC), {done['people'][0]['name']} and {done['people'][1]['name']} can each register a key that signs at once. "
              "Every administrator was told.")
        return 0
    import uvicorn

    from .web import create
    uvicorn.run(create(unlock, unlock_url, web_dir), host="127.0.0.1", port=int(os.environ.get("WARDROOM_UNLOCK_PORT", "7701")), log_level="info", access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
