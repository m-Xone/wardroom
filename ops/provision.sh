#!/usr/bin/env bash
# Wardroom host provisioning (idempotent). Run as root inside the WSL distro, e.g. from Windows:
#
#   wsl -d Ubuntu-24.04 -u root -- bash /mnt/c/Users/<you>/Documents/wardroom/ops/provision.sh <linux-user>
#
# Installs: Docker Engine, gVisor (runsc) registered as a Docker runtime, the isolated bridge networks,
# the sandbox firewall (as a systemd unit), the wardroom-sandbox image, and the per-user Python venv.
set -euo pipefail

TARGET_USER="${1:-${SUDO_USER:-}}"
[ -n "$TARGET_USER" ] || { echo "usage: provision.sh <linux-user>" >&2; exit 2; }
[ "$(id -u)" = 0 ] || { echo "must run as root" >&2; exit 2; }
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export DEBIAN_FRONTEND=noninteractive
log() { printf '\n== %s\n' "$*"; }

log "base packages"
apt-get update -qq
apt-get install -y -qq ca-certificates curl gnupg python3-venv python3-pip iptables jq git >/dev/null

log "docker engine"
if ! command -v docker >/dev/null; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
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
systemctl enable docker >/dev/null 2>&1 || true
if ! grep -q '"runsc"' /etc/docker/daemon.json 2>/dev/null; then
  runsc install
  systemctl restart docker
elif ! systemctl is-active --quiet docker; then
  systemctl start docker
fi
usermod -aG docker "$TARGET_USER"

# An install made under the project's former name (Lyceum): move its data, network and image across first.
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
if docker network inspect lyceum-sbx >/dev/null 2>&1 || [ -d "$TARGET_HOME/.local/share/lyceum" ]; then
  log "migrating an existing Lyceum install"
  sudo -u "$TARGET_USER" -H bash "$REPO/ops/migrate-from-lyceum.sh"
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

log "sandbox image"
docker build -q -t wardroom-sandbox:latest --build-arg AGENT_UID="$(id -u "$TARGET_USER")" "$REPO/ops/sandbox"

log "user setup"
sudo -u "$TARGET_USER" -H bash "$REPO/ops/setup-user.sh"

log "smoke test: gVisor sandbox"
RESOLV="$(mktemp)"; printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' > "$RESOLV"; chmod 644 "$RESOLV"
# (a real resolv.conf is mounted because Docker's embedded DNS is unreachable from gVisor on user-defined networks)
docker run --rm --runtime=runsc --network wardroom-sbx --cap-drop ALL --security-opt no-new-privileges \
  -v "$RESOLV:/etc/resolv.conf:ro" wardroom-sandbox:latest \
  sh -c 'echo "kernel: $(dmesg 2>/dev/null | head -1)"; python3 --version; node --version; uv --version;
         curl -sS -m 15 -o /dev/null -w "egress pypi: %{http_code}\n" https://pypi.org/simple/pip/ || echo "egress pypi: FAILED"'

rm -f "$RESOLV"
echo
echo "provisioning complete. Verify any time with:  bash ops/doctor.sh  and  bash ops/selftest.sh"
