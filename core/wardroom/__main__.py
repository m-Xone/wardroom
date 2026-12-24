"""Entry point: `python -m wardroom` (run from the core/ directory, or with core/ on PYTHONPATH)."""
from __future__ import annotations

import asyncio
import logging
import sys

import uvicorn

from . import config
from .api import create_app
from .upgrade import DatabaseError
from .web import create_web


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = config.load()
    except ValueError as e:            # the settings of a shared install (shared.py), for one
        logging.getLogger("wardroom").error("%s", e)
        sys.exit(5)
    logging.getLogger("wardroom").info("home=%s llm=%s web=%s", cfg.home, cfg.llm_mode, cfg.web_dir)
    if cfg.oidc:
        logging.getLogger("wardroom").info("shared install at %s, signing in with %s%s", cfg.public_url, cfg.oidc.issuer,
                                           "" if cfg.oidc.admin_group else "; no administrators' group is set, so nobody is an administrator")
    try:
        app = create_web(cfg) if cfg.worker_url else create_app(cfg)
    except DatabaseError as e:         # says what is wrong and what to do; a traceback would only bury it
        logging.getLogger("wardroom").error("%s", e)
        sys.exit(4)
    serve(app, cfg)


def serve(app, cfg: config.Config) -> None:
    # Live-stream (SSE) connections never close on their own, so shutdown must not wait for them indefinitely.
    options = dict(host=cfg.bind, port=cfg.port, log_level="info", access_log=False, timeout_graceful_shutdown=3)
    if sys.platform != "win32":
        uvicorn.run(app, **options)
        return
    run_on_proactor(uvicorn.Server(uvicorn.Config(app, **options)))


def run_on_proactor(server: uvicorn.Server) -> None:
    """Windows: run the server on the Proactor event loop, whatever uvicorn would have picked.

    The sandbox and Stoa drivers start processes with asyncio.create_subprocess_exec, and on Windows only the
    Proactor loop can do that (the Selector loop raises NotImplementedError). Current uvicorn chooses Proactor
    for a single-process server and Selector when it reloads or runs workers; choosing here makes the service
    independent of that.
    """
    try:
        with asyncio.Runner(loop_factory=asyncio.ProactorEventLoop) as runner:
            runner.run(server.serve())
    except KeyboardInterrupt:
        pass
    if not server.started:      # the same exit code uvicorn.run uses when the server could not start
        sys.exit(3)


if __name__ == "__main__":
    main()
