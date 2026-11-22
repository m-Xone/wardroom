"""Entry point: ``python -m stoa``."""

from __future__ import annotations

import logging
import sys

from aiohttp import web

from .config import Config, ConfigError
from .logs import AccessLogger, setup_logging
from .server import SERVER_LIMITS, create_app


def main() -> int:
    setup_logging()
    try:
        config = Config.from_env()
        app = create_app(config)
    except (ConfigError, RuntimeError) as exc:
        logging.getLogger("stoa").error("cannot start: %s", exc)
        return 2
    web.run_app(
        app,
        host=config.bind,
        port=config.port,
        print=None,
        access_log=logging.getLogger("stoa.access"),
        access_log_class=AccessLogger,
        **SERVER_LIMITS,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
