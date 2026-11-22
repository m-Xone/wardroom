#!/usr/bin/env bash
# Per-user setup (no root): data directories + the Python virtualenv. Safe to re-run.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA="${WARDROOM_HOME:-$HOME/.local/share/wardroom}"
STOA_DATA="${STOA_HOME:-$HOME/.local/share/stoa}"

mkdir -p "$DATA"/{threads,logs} "$STOA_DATA"/{apps,logs}
chmod 700 "$DATA" "$STOA_DATA"

# The venv lives on the Linux filesystem (ext4), not /mnt/c: faster, and symlinks behave.
if [ ! -x "$DATA/venv/bin/python" ]; then
  python3 -m venv "$DATA/venv"
fi
"$DATA/venv/bin/pip" install --quiet --upgrade pip
"$DATA/venv/bin/pip" install --quiet -r "$REPO/ops/requirements.txt"

# Shared secret between wardroom-core and stoa (stoa's mutating API requires it).
if [ ! -s "$STOA_DATA/token" ]; then
  (umask 077; python3 -c "import secrets; print(secrets.token_urlsafe(32))" > "$STOA_DATA/token")
fi

echo "user setup ok: data=$DATA stoa=$STOA_DATA"
"$DATA/venv/bin/python" -c "import anthropic, fastapi, aiohttp; print('anthropic', anthropic.__version__, '| fastapi', fastapi.__version__, '| aiohttp', aiohttp.__version__)"
