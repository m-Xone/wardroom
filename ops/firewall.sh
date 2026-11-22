#!/usr/bin/env bash
# Wardroom sandbox firewall (idempotent). Run as root, after dockerd is up.
#
# Sandboxes and hosted apps get outbound internet (package installs, web APIs) but must not be able
# to reach: the Wardroom/Stoa control planes on this host, the Windows host, other containers, or the LAN.
#
#   FORWARD path (container -> anywhere routed):   DOCKER-USER -> WARDROOM-EGRESS  (drop private ranges)
#   INPUT path   (container -> this host itself):  INPUT       -> WARDROOM-HOST    (drop everything new)
#
# Host -> container connections (Stoa's reverse proxy, health checks) still work: the host originates
# them, and replies are ESTABLISHED.
#
# The bridge interface and subnet of each network are read from Docker rather than written down here, so the
# rules always match the networks that actually exist, whatever they were named when they were created.
set -euo pipefail

NETWORKS=(wardroom-sbx stoa-apps)
PRIVATE=(10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10)

iptables -N WARDROOM-EGRESS 2>/dev/null || iptables -F WARDROOM-EGRESS
iptables -A WARDROOM-EGRESS -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
for dst in "${PRIVATE[@]}"; do
  iptables -A WARDROOM-EGRESS -d "$dst" -j DROP
done
iptables -A WARDROOM-EGRESS -j RETURN

iptables -N WARDROOM-HOST 2>/dev/null || iptables -F WARDROOM-HOST
iptables -A WARDROOM-HOST -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
iptables -A WARDROOM-HOST -j DROP

# DOCKER-USER exists once dockerd has started; create it defensively so this script is order-tolerant.
iptables -N DOCKER-USER 2>/dev/null || true

missing=0
for net in "${NETWORKS[@]}"; do
  subnet="$(docker network inspect "$net" -f '{{(index .IPAM.Config 0).Subnet}}' 2>/dev/null || true)"
  br="$(docker network inspect "$net" -f '{{index .Options "com.docker.network.bridge.name"}}' 2>/dev/null || true)"
  if [ -z "$br" ] || [ "$br" = "<no value>" ]; then      # a network created without an explicit bridge name
    id="$(docker network inspect "$net" -f '{{.Id}}' 2>/dev/null || true)"
    br="${id:+br-${id:0:12}}"
  fi
  if [ -z "$subnet" ] || [ -z "$br" ]; then
    echo "wardroom firewall: docker network '$net' does not exist; its containers would be UNPROTECTED" >&2
    missing=1
    continue
  fi
  iptables -C DOCKER-USER -s "$subnet" -j WARDROOM-EGRESS 2>/dev/null || iptables -I DOCKER-USER -s "$subnet" -j WARDROOM-EGRESS
  iptables -C INPUT -i "$br" -j WARDROOM-HOST 2>/dev/null || iptables -I INPUT -i "$br" -j WARDROOM-HOST
  echo "wardroom firewall applied: $net ($br, $subnet)"
done
exit "$missing"
