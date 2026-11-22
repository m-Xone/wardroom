#!/usr/bin/env bash
# Runs Wardroom in the foreground: wardroom-core (port 7700) and stoa (port 7800), each restarted if it exits.
# Started from Windows by wardroom.ps1; can also be run directly inside WSL:  bash ops/run.sh [--mock]
set -u
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export WARDROOM_HOME="${WARDROOM_HOME:-$HOME/.local/share/wardroom}"
export STOA_HOME="${STOA_HOME:-$HOME/.local/share/stoa}"
PY="$WARDROOM_HOME/venv/bin/python"
LOG="$WARDROOM_HOME/logs"

[ "${1:-}" = "--mock" ] && export WARDROOM_LLM=mock
[ -x "$PY" ] || { echo "Wardroom is not provisioned yet. From Windows run:  .\\wardroom.ps1 install" >&2; exit 1; }

# A freshly added 'docker' group is not visible to sessions that predate it; re-enter with the group if needed.
if command -v docker >/dev/null && ! docker info >/dev/null 2>&1 \
   && getent group docker | grep -qw "$(id -un)" && [ -z "${WARDROOM_SG:-}" ]; then
  export WARDROOM_SG=1
  exec sg docker -c "bash '$0' $*"
fi

mkdir -p "$LOG"
exec 9>"$WARDROOM_HOME/run.lock"
flock -n 9 || { echo "Wardroom is already running (see $WARDROOM_HOME/run.pid)." >&2; exit 0; }
echo $$ > "$WARDROOM_HOME/run.pid"

pids=()
supervise() {            # name, working dir, command...
  local name="$1" dir="$2"; shift 2
  (
    child=0
    trap '[ "$child" != 0 ] && kill "$child" 2>/dev/null; exit 0' TERM INT
    cd "$dir" || exit 1
    while true; do
      "$@" >> "$LOG/$name.log" 2>&1 &
      child=$!
      wait "$child"
      echo "$(date -Is) $name exited with status $?; restarting in 2s" >> "$LOG/supervisor.log"
      sleep 2
    done
  ) &
  pids+=($!)
}

cleanup() {
  for p in "${pids[@]}"; do kill "$p" 2>/dev/null; done
  rm -f "$WARDROOM_HOME/run.pid"
  exit 0
}
trap cleanup TERM INT

supervise stoa "$REPO/stoa" "$PY" -m stoa
supervise core "$REPO/core" "$PY" -m wardroom

echo "Wardroom is up:  http://localhost:${WARDROOM_PORT:-7700}   (apps: http://localhost:${STOA_PORT:-7800})"
echo "Logs: $LOG"
wait
