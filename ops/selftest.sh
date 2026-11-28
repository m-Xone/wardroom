#!/usr/bin/env bash
# End-to-end check of the sandbox boundary on a host provisioned with ops/provision.sh. Run as the normal user
# on that Linux host, WSL or not:
#   bash ops/selftest.sh
# Creates two throwaway containers and a temp directory, and removes them again.
set -u
IMG=wardroom-sandbox:latest
NET=wardroom-sbx
A=wardroom-selftest-a
B=wardroom-selftest-b
WS="$(mktemp -d)"
RESOLV="$WS/.resolv.conf"
printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' > "$RESOLV"
fail=0
ok()  { printf '  ok    %s\n' "$*"; }
bad() { printf '  FAIL  %s\n' "$*"; fail=1; }
expect_ok()   { local what="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$what"; else bad "$what"; fi; }
expect_fail() { local what="$1"; shift; if "$@" >/dev/null 2>&1; then bad "$what"; else ok "$what"; fi; }
cleanup() { docker rm -f "$A" "$B" >/dev/null 2>&1; [ -n "${HOSTSRV:-}" ] && kill "$HOSTSRV" 2>/dev/null; rm -rf "$WS"; }
trap cleanup EXIT
cleanup_pre() { docker rm -f "$A" "$B" >/dev/null 2>&1; }
cleanup_pre

run() { # name
  docker run -d --name "$1" --hostname "$1" --runtime runsc --network "$NET" -v "$RESOLV:/etc/resolv.conf:ro" \
    --cap-drop ALL --security-opt no-new-privileges --pids-limit 2048 --memory 2g --cpus 2 \
    --user "$(id -u):$(id -g)" -v "$WS:/workspace" -w /workspace "$IMG" sleep infinity >/dev/null
}
x() { docker exec "$A" bash -c "$1"; }

echo "== start"
expect_ok "container A starts under runsc" run "$A"
expect_ok "container B starts under runsc" run "$B"

echo "== it really is gVisor"
if x 'dmesg 2>/dev/null | head -5' | grep -qi gvisor; then ok "kernel log is gVisor's"; else bad "kernel log is gVisor's (got: $(x 'dmesg | head -2' 2>&1 | tr '\n' ' '))"; fi
echo "  runtime: $(docker inspect -f '{{.HostConfig.Runtime}}' "$A")  uname: $(x 'uname -sr')"

echo "== unprivileged"
[ "$(x 'id -u')" = "$(id -u)" ] && ok "runs as uid $(id -u), not root" || bad "runs as uid $(id -u)"
if x 'grep -q "^CapEff:.0000000000000000" /proc/self/status'; then ok "no effective capabilities"; else bad "no effective capabilities ($(x 'grep CapEff /proc/self/status'))"; fi
expect_fail "cannot write outside workspace/home (/usr)" x 'touch /usr/local/bin/x'

echo "== toolchain"
echo "  $(x 'python3 --version; node --version; uv --version; git --version' | tr '\n' ' ')"
expect_ok "python venv is writable (uv pip install)" x 'uv pip install -q cowsay && python -c "import cowsay"'
expect_ok "npm install works"                        x 'mkdir -p /tmp/n && cd /tmp/n && npm init -y >/dev/null && npm install --no-fund --no-audit is-odd >/dev/null && node -e "require(\"is-odd\")"'

echo "== workspace"
expect_ok "sandbox can write the workspace" x 'echo hello > /workspace/from-sandbox.txt'
[ "$(cat "$WS/from-sandbox.txt" 2>/dev/null)" = hello ] && ok "host sees the file" || bad "host sees the file"
[ "$(stat -c %u "$WS/from-sandbox.txt" 2>/dev/null)" = "$(id -u)" ] && ok "file is owned by the host user" || bad "file is owned by the host user"
echo from-host > "$WS/from-host.txt"
[ "$(x 'cat /workspace/from-host.txt')" = from-host ] && ok "sandbox sees host writes" || bad "sandbox sees host writes"

echo "== network: allowed"
expect_ok "DNS resolves"            x 'getent hosts pypi.org'
expect_ok "HTTPS egress to pypi"    x 'curl -fsS -m 15 -o /dev/null https://pypi.org/simple/pip/'

echo "== network: blocked"
GW="$(docker network inspect "$NET" -f '{{(index .IPAM.Config 0).Gateway}}')"
WINHOST="$(ip route show default | awk '{print $3; exit}')"
# The default gateway is the Windows host under WSL and the LAN's router anywhere else; neither may be reachable.
if grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; then GATEWAY_IS="the Windows host"; else GATEWAY_IS="the default gateway"; fi
python3 -m http.server 7791 --bind 0.0.0.0 >/dev/null 2>&1 &
HOSTSRV=$!
sleep 1
expect_ok   "control: the host listener is up"                   curl -fsS -m 3 -o /dev/null "http://127.0.0.1:7791/"
expect_fail "sandbox cannot reach this host via the bridge ($GW)" x "curl -fsS -m 4 -o /dev/null http://$GW:7791/"
expect_fail "sandbox cannot reach $GATEWAY_IS ($WINHOST)"    x "curl -fsS -m 4 -o /dev/null http://$WINHOST:7791/"
HOSTIP="$(hostname -I | awk '{print $1}')"
expect_fail "sandbox cannot reach this host's LAN address ($HOSTIP)" x "curl -fsS -m 4 -o /dev/null http://$HOSTIP:7791/"
docker exec -d "$B" python3 -m http.server 8000 --bind 0.0.0.0
sleep 2
BIP="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$B")"
expect_fail "sandbox cannot reach a neighbouring sandbox ($BIP)" x "curl -fsS -m 4 -o /dev/null http://$BIP:8000/"
expect_ok   "host CAN reach a sandbox port (previews, Stoa proxy)" curl -fsS -m 5 -o /dev/null "http://$BIP:8000/"
expect_fail "sandbox cannot reach link-local metadata addresses"  x 'curl -fsS -m 4 -o /dev/null http://169.254.169.254/'

echo "== offline sandbox"
docker rm -f "$B" >/dev/null 2>&1
docker run -d --name "$B" --runtime runsc --network none --cap-drop ALL --security-opt no-new-privileges "$IMG" sleep infinity >/dev/null
expect_fail "network=none has no egress" docker exec "$B" curl -fsS -m 4 -o /dev/null https://pypi.org/

echo
[ "$fail" = 0 ] && echo "sandbox self-test passed" || echo "sandbox self-test FAILED"
exit $fail
