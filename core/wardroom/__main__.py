"""Entry point: `python -m wardroom` (run from the core/ directory, or with core/ on PYTHONPATH)."""
from __future__ import annotations

import logging

import uvicorn

from . import config
from .api import create_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load()
    logging.getLogger("wardroom").info("home=%s llm=%s web=%s", cfg.home, cfg.llm_mode, cfg.web_dir)
    # Live-stream (SSE) connections never close on their own, so shutdown must not wait for them indefinitely.
    uvicorn.run(create_app(cfg), host=cfg.bind, port=cfg.port, log_level="info", access_log=False,
                timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
