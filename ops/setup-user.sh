#!/usr/bin/env bash
# Per-user setup (no root): data directories + the Python virtualenv. Safe to re-run.
# Part of ops/provision.sh; `./wardroom install` does the same on every OS without the root-only parts.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA="${WARDROOM_HOME:-$HOME/.local/share/wardroom}"
STOA_DATA="${STOA_HOME:-$HOME/.local/share/stoa}"

# A Python that can do everything (see find-python.sh): `python3` qualifies on Debian 12 and Ubuntu 24.04; Ubuntu
# 22.04 ships 3.10, so a newer one installed beside it is looked for.
. "$REPO/ops/find-python.sh"
find_python || PY=""
if [ -z "$PY" ]; then
  echo "Wardroom needs Python 3.11 or newer (a current patch release); this system's python3 is $(python3 -V 2>&1 || echo missing)." >&2
  echo "Install a newer Python (with its venv module) beside it, then run this again:  bash ops/setup-user.sh" >&2
  exit 3
fi

mkdir -p "$DATA"/{threads,logs} "$STOA_DATA"/{apps,logs}
chmod 700 "$DATA" "$STOA_DATA"

# The venv lives on the Linux filesystem (ext4), not /mnt/c: faster, and symlinks behave.
if [ ! -x "$DATA/venv/bin/python" ]; then
  "$PY" -m venv --clear "$DATA/venv"   # --clear: what is there may be links to a Python since removed
fi
"$DATA/venv/bin/pip" install --quiet --upgrade pip
"$DATA/venv/bin/pip" install --quiet -r "$REPO/ops/requirements.txt"

# Shared secret between wardroom-core and stoa (stoa's mutating API requires it).
if [ ! -s "$STOA_DATA/token" ]; then
  (umask 077; "$PY" -c "import secrets; print(secrets.token_urlsafe(32))" > "$STOA_DATA/token")
fi

echo "user setup ok: data=$DATA stoa=$STOA_DATA"
"$DATA/venv/bin/python" -c "import anthropic, fastapi, aiohttp; print('anthropic', anthropic.__version__, '| fastapi', fastapi.__version__, '| aiohttp', aiohttp.__version__)"
