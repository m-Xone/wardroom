"""A throwaway Wardroom for working on the UI: scripted model, no Docker, no Stoa, its own empty data folder.

    python ops/dev-mock.py            # http://127.0.0.1:7711

Nothing here touches the real install: the data folder is created fresh under the system temp directory on every
start, and the port is not the real one. Runs on Windows, macOS or Linux with the packages in ops/requirements.txt.
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
port = os.environ.get("WARDROOM_DEV_PORT", "7711")
home = Path(tempfile.gettempdir()) / f"wardroom-dev-mock-{port}"      # one folder per port: instances can run side by side
shutil.rmtree(home, ignore_errors=True)

os.environ.update({
    "WARDROOM_HOME": str(home),
    "WARDROOM_PORT": port,
    "WARDROOM_LLM": "mock",
    "WARDROOM_MOCK_DELAY": os.environ.get("WARDROOM_MOCK_DELAY", "0.04"),     # slow enough to watch
    "WARDROOM_DOCKER": "docker-not-used-by-the-mock",
    "STOA_URL": "http://127.0.0.1:1",
})
sys.path.insert(0, str(REPO / "core"))

from wardroom import api, config  # noqa: E402
from wardroom.__main__ import serve  # noqa: E402

cfg = config.load()
app = api.create_app(cfg)
print(f"Open within two minutes:  http://127.0.0.1:{port}/#login={app.state.access.new_code()}", flush=True)
serve(app, cfg)
