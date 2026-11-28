#!/usr/bin/env bash
# Wardroom host provisioning for the strongest isolation tier (idempotent). Supported: Debian 12 or newer and
# Ubuntu 22.04 or newer, on bare metal, in a VM, or in a WSL2 distro. Run as root, naming the user Wardroom runs as:
#
#   sudo bash ops/provision.sh <linux-user>
#   wsl -d Ubuntu-24.04 -u root -- bash /mnt/c/Users/<you>/Documents/wardroom/ops/provision.sh <linux-user>   (from Windows)
#
# Installs: Docker Engine, gVisor (runsc) registered as a Docker runtime, the isolated bridge networks,
# the sandbox firewall (as a systemd unit), the wardroom-sandbox image, and the per-user Python venv.
# Nothing here is needed just to run Wardroom: `./wardroom install` works without root, at a weaker tier.
set -euo pipefail

TARGET_USER="${1:-${SUDO_USER:-}}"
[ -n "$TARGET_USER" ] || { echo "usage: provision.sh <linux-user>" >&2; exit 2; }

# Only the two distributions this script knows how to set up; everything else stops here, before any change.
OS_RELEASE="${WARDROOM_OS_RELEASE:-/etc/os-release}"       # (the variable exists for tests)
OS_ID=""; OS_VERSION=""; OS_CODENAME=""; OS_NAME="a system that does not say what it is"
if [ -r "$OS_RELEASE" ]; then
  OS_ID="$(. "$OS_RELEASE" && echo "${ID:-}")"
  OS_VERSION="$(. "$OS_RELEASE" && echo "${VERSION_ID:-}")"
  OS_CODENAME="$(. "$OS_RELEASE" && echo "${VERSION_CODENAME:-}")"
  OS_NAME="$(. "$OS_RELEASE" && echo "${PRETTY_NAME:-$OS_NAME}")"
fi
OS_MAJOR="${OS_VERSION%%.*}"
case "$OS_MAJOR" in ''|*[!0-9]*) OS_MAJOR=0 ;; esac
supported=no
if [ "$OS_ID" = ubuntu ] && [ "$OS_MAJOR" -ge 22 ]; then supported=yes; fi
if [ "$OS_ID" = debian ] && [ "$OS_MAJOR" -ge 12 ]; then supported=yes; fi
if [ "$supported" != yes ] || [ -z "$OS_CODENAME" ]; then
  {
    echo "ops/provision.sh supports Debian 12 or newer and Ubuntu 22.04 or newer; this is $OS_NAME."
    echo "Nothing was changed. Wardroom still runs here without it: './wardroom install' sets it up at the"
    echo "'container' tier (with Docker or Podman installed) or the 'process' tier (with bubblewrap)."
  } >&2
  exit 4
fi

[ "$(id -u)" = 0 ] || { echo "must run as root" >&2; exit 2; }
getent passwd "$TARGET_USER" >/dev/null || { echo "no such user: $TARGET_USER" >&2; exit 2; }
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export DEBIAN_FRONTEND=noninteractive
log() { printf '\n== %s\n' "$*"; }
in_wsl() { grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; }

# Without systemd (a WSL distro where it is off, a container) everything still gets installed and started for this
# boot; what cannot be made to survive a restart is collected here and listed at the end.
HAVE_SYSTEMD=no
if [ -d /run/systemd/system ]; then HAVE_SYSTEMD=yes; fi
NOT_PERSISTENT=()
docker_service() {       # start | restart
  if [ "$HAVE_SYSTEMD" = yes ]; then systemctl "$1" docker; else service docker "$1"; fi
}
wait_for_docker() {
  for _ in $(seq 1 60); do docker info >/dev/null 2>&1 && return 0; sleep 1; done
  echo "the Docker daemon did not come up (see: journalctl -u docker, or /var/log/docker.log)" >&2; return 1
}
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
as_user() {              # run a command as the target user, with that user's HOME
  if command -v sudo >/dev/null 2>&1; then sudo -u "$TARGET_USER" -H "$@"
  else runuser -u "$TARGET_USER" -- env HOME="$TARGET_HOME" "$@"; fi
}

log "base packages"
apt-get update -qq
apt-get install -y -qq ca-certificates curl gnupg python3-venv python3-pip iptables jq git >/dev/null

log "docker engine"
if ! command -v docker >/dev/null; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL "https://download.docker.com/linux/$OS_ID/gpg" -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/$OS_ID ${OS_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -qq
  apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin >/dev/null
fi
docker --version

log "gVisor (runsc)"
if ! command -v runsc >/dev/null; then
  curl -fsSL https://gvisor.dev/archive.key | gpg --dearmor --yes -o /usr/share/keyrings/gvisor-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" \
    > /etc/apt/sources.list.d/gvisor.list
  apt-get update -qq
  apt-get install -y -qq runsc >/dev/null
fi
runsc --version | head -1
# Register runsc as a Docker runtime (writes /etc/docker/daemon.json). Docker is only restarted when that
# actually changed something: a restart stops every running sandbox and hosted app, so a re-run must not do it.
if [ "$HAVE_SYSTEMD" = yes ]; then
  systemctl enable docker >/dev/null 2>&1 || true
else
  NOT_PERSISTENT+=("the Docker daemon will not start by itself after a restart; start it as root with:  service docker start")
fi
if ! grep -q '"runsc"' /etc/docker/daemon.json 2>/dev/null; then
  runsc install
  docker_service restart
elif [ "$HAVE_SYSTEMD" = yes ] && ! systemctl is-active --quiet docker; then
  systemctl start docker
elif [ "$HAVE_SYSTEMD" = no ] && ! docker info >/dev/null 2>&1; then
  docker_service start
fi
wait_for_docker
usermod -aG docker "$TARGET_USER"

# An install made under the project's former name (Lyceum): move its data, network and image across first.
if docker network inspect lyceum-sbx >/dev/null 2>&1 || [ -d "$TARGET_HOME/.local/share/lyceum" ]; then
  log "migrating an existing Lyceum install"
  as_user bash "$REPO/ops/migrate-from-lyceum.sh"
fi

log "isolated networks"
ensure_net() { # name bridge subnet
  docker network inspect "$1" >/dev/null 2>&1 || docker network create --driver bridge --subnet "$3" \
    -o com.docker.network.bridge.name="$2" -o com.docker.network.bridge.enable_icc=false "$1" >/dev/null
  echo "network $1 ($2, $3)"
}
ensure_net wardroom-sbx wrdsbx0 10.87.0.0/20
ensure_net stoa-apps  stoa0   10.87.16.0/20

log "sandbox firewall"
if [ -f /etc/systemd/system/lyceum-firewall.service ]; then      # the firewall unit of the former name: retire it
  systemctl disable --now lyceum-firewall.service >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/lyceum-firewall.service /usr/local/sbin/lyceum-firewall
  for chain in LYCEUM-EGRESS LYCEUM-HOST; do
    iptables -S | grep -- "-j $chain\$" | sed 's/^-A/-D/' | while read -r rule; do
      # shellcheck disable=SC2086
      iptables $rule || true
    done
    iptables -F "$chain" 2>/dev/null || true
    iptables -X "$chain" 2>/dev/null || true
  done
fi
install -m 0755 "$REPO/ops/firewall.sh" /usr/local/sbin/wardroom-firewall
if [ "$HAVE_SYSTEMD" = yes ]; then
  cat > /etc/systemd/system/wardroom-firewall.service <<'UNIT'
[Unit]
Description=Wardroom sandbox firewall (egress-only containers)
After=docker.service
Requires=docker.service
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/wardroom-firewall

[Install]
WantedBy=docker.service
UNIT
  systemctl daemon-reload
  systemctl enable wardroom-firewall.service >/dev/null 2>&1 || true
  systemctl restart wardroom-firewall.service
else
  /usr/local/sbin/wardroom-firewall        # applied now; there is no unit to re-apply it
  NOT_PERSISTENT+=("the sandbox firewall is applied now but not after a restart; once Docker is running, re-apply it as root with:  /usr/local/sbin/wardroom-firewall")
fi

log "sandbox image"
docker build -q -t wardroom-sandbox:latest --build-arg AGENT_UID="$(id -u "$TARGET_USER")" "$REPO/ops/sandbox"

log "user setup"
USER_SETUP=done
as_user bash "$REPO/ops/setup-user.sh" || {
  status=$?
  [ "$status" = 3 ] || exit "$status"      # 3: no usable Python (see setup-user.sh); anything else is a real failure
  USER_SETUP=skipped
}

log "smoke test: gVisor sandbox"
RESOLV="$(mktemp)"; printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' > "$RESOLV"; chmod 644 "$RESOLV"
# (a real resolv.conf is mounted because Docker's embedded DNS is unreachable from gVisor on user-defined networks)
docker run --rm --runtime=runsc --network wardroom-sbx --cap-drop ALL --security-opt no-new-privileges \
  -v "$RESOLV:/etc/resolv.conf:ro" wardroom-sandbox:latest \
  sh -c 'echo "kernel: $(dmesg 2>/dev/null | head -1)"; python3 --version; node --version; uv --version;
         curl -sS -m 15 -o /dev/null -w "egress pypi: %{http_code}\n" https://pypi.org/simple/pip/ || echo "egress pypi: FAILED"'

rm -f "$RESOLV"
echo
if [ "${#NOT_PERSISTENT[@]}" -gt 0 ]; then
  echo "systemd is not running on this system, so this much will NOT survive a restart:"
  for item in "${NOT_PERSISTENT[@]}"; do echo "  - $item"; done
  if in_wsl; then
    echo "  To make it permanent under WSL, turn systemd on: put 'systemd=true' under '[boot]' in /etc/wsl.conf,"
    echo "  run 'wsl --shutdown' from Windows, and run this script again."
  fi
  echo
fi
if [ "$USER_SETUP" = skipped ]; then
  echo "provisioning is complete EXCEPT the Python environment: this system's Python is too old (see above)."
  echo "Install Python 3.11 or newer, then, as $TARGET_USER, run:  ./wardroom install"
  exit 3
fi
echo "provisioning complete. Verify any time with:  bash ops/doctor.sh  and  bash ops/selftest.sh"
if ! in_wsl; then
  echo "$TARGET_USER was added to the docker group: log out and back in before starting Wardroom with ./wardroom start"
fi
