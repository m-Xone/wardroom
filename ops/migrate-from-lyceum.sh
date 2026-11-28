#!/usr/bin/env bash
# One-time move of an install made under the project's former name, "Lyceum". No root needed; safe to re-run.
# Run as the normal user on the Linux host (inside the distro, for WSL), with the service stopped:
#   bash ops/migrate-from-lyceum.sh
#
#   data      ~/.local/share/lyceum  ->  ~/.local/share/wardroom   (threads, workspaces, saved credentials, logs)
#   database  lyceum.db              ->  wardroom.db
#   sandboxes old containers are removed (their mounts point at the old data path); they are recreated on first
#             use. Workspaces live on the host and are untouched; only packages installed inside a sandbox are lost.
#   network   lyceum-sbx             ->  wardroom-sbx, keeping the same bridge interface and subnet so the
#             firewall rules already installed on this host keep applying without a root step.
#   image     lyceum-sandbox         ->  wardroom-sandbox
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OLD="$HOME/.local/share/lyceum"
NEW="${WARDROOM_HOME:-$HOME/.local/share/wardroom}"
say() { printf '== %s\n' "$*"; }

if pgrep -u "$(id -u)" -f 'python -m (lyceum|wardroom|stoa)' >/dev/null; then
  if grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; then
    echo "The service is still running; stop it first (.\\wardroom.ps1 stop)." >&2
  else
    echo "The service is still running; stop it first (bash ops/ctl.sh stop)." >&2
  fi
  exit 1
fi

if [ -d "$OLD" ] && [ ! -e "$NEW" ]; then
  say "data: $OLD -> $NEW"
  if [ -f "$OLD/lyceum.db" ]; then
    python3 - "$OLD/lyceum.db" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA wal_checkpoint(TRUNCATE)")          # fold the write-ahead log into the file before it moves
db.execute("UPDATE sandboxes SET status='destroyed', previews='[]' WHERE status != 'destroyed'")
db.commit()
db.close()
PY
  fi
  mv "$OLD" "$NEW"
  [ -f "$NEW/lyceum.db" ] && mv "$NEW/lyceum.db" "$NEW/wardroom.db"
  rm -f "$NEW"/lyceum.db-wal "$NEW"/lyceum.db-shm "$NEW/run.pid" "$NEW/run.lock"
  rm -rf "$NEW/venv"                                   # a virtualenv does not survive being moved
elif [ -d "$OLD" ]; then
  echo "Both $OLD and $NEW exist; leaving the data alone. Merge or remove one by hand." >&2
fi

if command -v docker >/dev/null && docker info >/dev/null 2>&1; then
  old_boxes="$(docker ps -aq --filter 'name=^lyceum-sbx-' || true)"
  if [ -n "$old_boxes" ]; then
    say "removing $(echo "$old_boxes" | wc -l) sandbox container(s) from the old install"
    # shellcheck disable=SC2086
    docker rm -f $old_boxes >/dev/null
  fi
  if docker network inspect lyceum-sbx >/dev/null 2>&1 && ! docker network inspect wardroom-sbx >/dev/null 2>&1; then
    br="$(docker network inspect lyceum-sbx -f '{{index .Options "com.docker.network.bridge.name"}}')"
    subnet="$(docker network inspect lyceum-sbx -f '{{(index .IPAM.Config 0).Subnet}}')"
    say "network: lyceum-sbx -> wardroom-sbx ($br, $subnet)"
    docker network rm lyceum-sbx >/dev/null
    docker network create --driver bridge --subnet "$subnet" -o com.docker.network.bridge.name="$br" \
      -o com.docker.network.bridge.enable_icc=false wardroom-sbx >/dev/null
  fi
  if ! docker image inspect wardroom-sandbox:latest >/dev/null 2>&1; then
    say "sandbox image: building wardroom-sandbox"
    docker build -q -t wardroom-sandbox:latest --build-arg AGENT_UID="$(id -u)" "$REPO/ops/sandbox" \
      || docker tag lyceum-sandbox:latest wardroom-sandbox:latest
  fi
  if docker image inspect lyceum-sandbox:latest >/dev/null 2>&1; then
    docker rmi lyceum-sandbox:latest >/dev/null 2>&1 || true
  fi
fi

say "python environment"
bash "$REPO/ops/setup-user.sh"
say "migration complete"
