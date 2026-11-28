"""Entry point: ``python -m stoa``."""

from __future__ import annotations

import logging
import signal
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
    if hasattr(signal, "SIGBREAK"):
        # Windows has no SIGTERM to send: the launcher asks a service to stop with Ctrl+Break. Treat it like
        # Ctrl+C, which aiohttp turns into a clean shutdown, instead of dying on the spot.
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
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
