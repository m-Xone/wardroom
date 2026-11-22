#!/usr/bin/env bash
# Read-only health check of a provisioned host. Run as the normal user inside WSL:  bash ops/doctor.sh
# Exits non-zero if anything Wardroom needs is missing.
set -u
DATA="${WARDROOM_HOME:-$HOME/.local/share/wardroom}"
STOA="${STOA_HOME:-$HOME/.local/share/stoa}"
fail=0
ok()   { printf '  ok    %s\n' "$*"; }
bad()  { printf '  FAIL  %s\n' "$*"; fail=1; }
check() { local what="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$what"; else bad "$what"; fi; }

echo "user: $(id -un) (uid $(id -u)), groups: $(id -Gn)"
check "docker CLI installed"            command -v docker
check "docker daemon reachable as user" docker info
check "runsc installed"                 command -v runsc
if docker info --format '{{json .Runtimes}}' 2>/dev/null | grep -q runsc; then ok "runsc registered with docker"; else bad "runsc registered with docker"; fi
check "image wardroom-sandbox:latest"     docker image inspect wardroom-sandbox:latest
check "network wardroom-sbx"              docker network inspect wardroom-sbx
check "network stoa-apps"               docker network inspect stoa-apps
if systemctl is-active wardroom-firewall.service >/dev/null 2>&1; then ok "firewall unit active"
elif systemctl is-active lyceum-firewall.service >/dev/null 2>&1; then
  ok "firewall active (still under its old unit name; '.\\wardroom.ps1 install' renames it)"
else bad "firewall unit active"; fi
check "python venv"                     test -x "$DATA/venv/bin/python"
check "python deps"                     "$DATA/venv/bin/python" -c "import anthropic, fastapi, aiohttp, uvicorn"
check "stoa token"                      test -s "$STOA/token"
[ -x "$DATA/venv/bin/python" ] && "$DATA/venv/bin/python" -c "import anthropic, fastapi, aiohttp; print('  versions: anthropic', anthropic.__version__, '| fastapi', fastapi.__version__, '| aiohttp', aiohttp.__version__)"
docker --version 2>/dev/null | sed 's/^/  /'
runsc --version 2>/dev/null | head -1 | sed 's/^/  /'
exit $fail
