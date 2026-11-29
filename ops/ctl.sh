#!/usr/bin/env bash
# Control helper for a Linux install started with ops/run.sh. wardroom.ps1 uses it in WSL mode (kept in a file so
# nothing has to survive Windows -> WSL quoting); on any Linux it can also be run by hand.
#   bash ops/ctl.sh stop | logs [lines] | ps | installed | login | auth | ant-install
set -u
D="${WARDROOM_HOME:-$HOME/.local/share/wardroom}"
SERVICES='python -m (wardroom|stoa)'
running() { pgrep -u "$(id -u)" -f "$SERVICES" >/dev/null; }
in_wsl() { grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; }

# Anthropic's `ant` CLI (not Apache Ant, which shares the name). Version and URL are the ones documented at
# https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart ; override with ANT_VERSION=x.y.z.
find_ant() {
  if [ -x "$HOME/.local/bin/ant" ]; then echo "$HOME/.local/bin/ant"; return 0; fi
  local found
  found="$(command -v ant 2>/dev/null)" || return 1
  "$found" auth status >/dev/null 2>&1 || return 1
  echo "$found"
}
install_ant() {
  local version="${ANT_VERSION:-2.9.0}" arch
  case "$(uname -m)" in
    x86_64) arch=amd64 ;;
    aarch64) arch=arm64 ;;
    *) echo "unsupported architecture: $(uname -m)" >&2; return 1 ;;
  esac
  mkdir -p "$HOME/.local/bin"
  echo "Installing Anthropic's ant CLI v${version} into ~/.local/bin (user-level, no root)..." >&2
  curl -fsSL "https://github.com/anthropics/anthropic-cli/releases/download/v${version}/ant_${version}_linux_${arch}.tar.gz" \
    | tar -xz -C "$HOME/.local/bin" ant || { echo "could not download the ant CLI" >&2; return 1; }
  chmod +x "$HOME/.local/bin/ant"
}

case "${1:-}" in
  stop)
    pid="$(cat "$D/run.pid" 2>/dev/null || true)"
    [ -n "$pid" ] && kill "$pid" 2>/dev/null          # the supervisor stops its children
    for _ in $(seq 1 24); do running || break; sleep 0.25; done
    # Whatever is left (an orphan from an older run, a service that ignored TERM) is stopped directly.
    pkill -u "$(id -u)" -f 'ops/run\.sh' 2>/dev/null
    pkill -u "$(id -u)" -TERM -f "$SERVICES" 2>/dev/null
    for _ in $(seq 1 20); do running || break; sleep 0.25; done
    pkill -u "$(id -u)" -KILL -f "$SERVICES" 2>/dev/null
    rm -f "$D/run.pid"
    running && { echo "could not stop Wardroom" >&2; exit 1; }
    echo "stopped"
    ;;
  logs)
    tail -n "${2:-60}" "$D"/logs/*.log 2>/dev/null || echo "no logs yet in $D/logs"
    ;;
  ps)
    pgrep -u "$(id -u)" -af "$SERVICES|ops/run\.sh" || echo "not running"
    ss -ltn 2>/dev/null | grep -E ':7700|:7800' || true
    ;;
  installed)
    # Exit status only: is Wardroom's Python environment here? wardroom.ps1 asks this to choose between WSL and
    # native mode.
    [ -x "$D/venv/bin/python" ]
    ;;
  api-token)
    # For wardroom.ps1, which talks to this install's API from Windows.
    cat "$D/secrets/api_token" 2>/dev/null
    ;;
  ant-install)
    ANT="$(find_ant)" || { install_ant && ANT="$HOME/.local/bin/ant"; } || exit 1
    echo "$ANT: $("$ANT" --version 2>&1 | head -1)"
    ;;
  login)
    # OAuth sign-in to the Claude API, stored in this user's ~/.config/anthropic, where the service's SDK reads
    # and renews it. Runs in the caller's terminal; nothing passes through Wardroom.
    ANT="$(find_ant)" || { install_ant && ANT="$HOME/.local/bin/ant"; } || exit 1
    shift
    if [ $# -gt 0 ]; then
      "$ANT" auth login "$@"
    else
      # Callback form: open the printed URL in any browser on this computer; it returns to localhost:8765 (which,
      # under WSL, Windows forwards into the distro), so there is no code to paste.
      "$ANT" auth login --no-browser --callback-port 8765
    fi
    ;;
  auth)
    ANT="$(find_ant)" || {
      if in_wsl; then echo "The ant CLI is not installed in WSL yet. Run:  .\\wardroom.ps1 login"
      else echo "The ant CLI is not installed yet. Run:  ./wardroom login"; fi
      exit 0
    }
    "$ANT" auth status
    ;;
  *)
    echo "usage: ctl.sh stop | logs [lines] | ps | installed | login [ant auth login args] | auth | ant-install" >&2; exit 2
    ;;
esac
