#!/usr/bin/env bash
# Wardroom sandbox firewall (idempotent). Run as root, after dockerd is up.
#
# Sandboxes and hosted apps get outbound internet (package installs, web APIs) but must not be able
# to reach: the Wardroom/Stoa control planes on this host, the Windows host, other containers, or the LAN.
#
#   FORWARD path (container -> anywhere routed):   DOCKER-USER -> WARDROOM-EGRESS  (drop private ranges)
#   INPUT path   (container -> this host itself):  INPUT       -> WARDROOM-HOST    (drop everything new)
#   FORWARD path (container -> container on the proxied sandboxes' bridge):
#                                                  DOCKER-USER -> WARDROOM-INT     (to or from the proxy only)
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
# An address for documentation, where nobody is. Being refused there shows a container that the rules above are in force for it:
# Stoa tries that before it starts apps on a shared install (stoa/stoa/walls.py).
iptables -A WARDROOM-EGRESS -d 192.0.2.87 -p tcp --dport 87 -j REJECT --reject-with tcp-reset
iptables -A WARDROOM-EGRESS -j RETURN

iptables -N WARDROOM-HOST 2>/dev/null || iptables -F WARDROOM-HOST
iptables -A WARDROOM-HOST -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
iptables -A WARDROOM-HOST -j DROP

# DOCKER-USER exists once dockerd has started; create it defensively so this script is order-tolerant.
iptables -N DOCKER-USER 2>/dev/null || true

# The networks have to be there before their rules. Whoever sets this up by hand gets them here, as ops/provision.sh makes them:
# with containers that cannot reach each other, and a range of their own.
make_net() { # name bridge subnet
  docker network inspect "$1" >/dev/null 2>&1 || docker network create --driver bridge --subnet "$3" \
    -o com.docker.network.bridge.name="$2" -o com.docker.network.bridge.enable_icc=false "$1" >/dev/null || true
}
make_net wardroom-sbx wrdsbx0 10.87.0.0/20
make_net stoa-apps  stoa0   10.87.16.0/20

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

# ---- wardroom-int: the internal network of sandboxes that go through the egress proxy ----------------------
#
# A sandbox under an egress allowlist is not on wardroom-sbx. It is on the internal network wardroom-int
# (10.87.32.0/20), whose only other member is the proxy container wardroom-egress at 10.87.32.2. Docker gives an
# internal network no route to the outside, so the proxy is the only way out. What remains to be closed here is
# what stays on the bridge:
#
#   sandbox <-> sandbox   Traffic between two containers on one bridge is switched, not routed. It reaches
#                         iptables only when br_netfilter is loaded and net.bridge.bridge-nf-call-iptables is 1
#                         (Docker turns both on for a network with inter-container traffic disabled, as
#                         wardroom-sbx has; this script makes sure). It then passes FORWARD with the bridge as
#                         both its input and its output interface, and DOCKER-USER is the first chain FORWARD
#                         consults. WARDROOM-INT accepts a packet only if the proxy is its source or its
#                         destination and drops the rest, so sandboxes cannot talk to each other.
#   sandbox -> this host  Through the bridge's own address: the same INPUT rule as the other bridges
#                         (WARDROOM-HOST: replies to connections the host opened, nothing else).
#
# wardroom-core creates the network on demand, as an ordinary user, possibly long after this script ran. A rule
# that names an interface does not need the interface to exist, so when the network is not there yet the rules
# are installed for the bridge name core will give it (wrdint0) and are already in force when the first proxied
# sandbox starts. If the network does exist, its real bridge name is read from Docker, as above.
#
# No WARDROOM-EGRESS rule is added for this subnet on purpose: that chain drops private destinations, and the
# proxy's address is one.
INT_NET=wardroom-int
INT_BRIDGE=wrdint0
INT_PROXY=10.87.32.2

int_br="$(docker network inspect "$INT_NET" -f '{{index .Options "com.docker.network.bridge.name"}}' 2>/dev/null || true)"
if [ -z "$int_br" ] || [ "$int_br" = "<no value>" ]; then
  int_id="$(docker network inspect "$INT_NET" -f '{{.Id}}' 2>/dev/null || true)"
  int_br="${int_id:+br-${int_id:0:12}}"
fi
int_br="${int_br:-$INT_BRIDGE}"

modprobe br_netfilter 2>/dev/null || true
if ! sysctl -q -w net.bridge.bridge-nf-call-iptables=1 2>/dev/null; then
  echo "wardroom firewall: could not set net.bridge.bridge-nf-call-iptables=1; sandboxes on $INT_NET may be able to reach each other" >&2
fi

iptables -N WARDROOM-INT 2>/dev/null || iptables -F WARDROOM-INT
iptables -A WARDROOM-INT -s "$INT_PROXY" -j ACCEPT
iptables -A WARDROOM-INT -d "$INT_PROXY" -j ACCEPT
iptables -A WARDROOM-INT -j DROP
iptables -C DOCKER-USER -i "$int_br" -o "$int_br" -j WARDROOM-INT 2>/dev/null || iptables -I DOCKER-USER -i "$int_br" -o "$int_br" -j WARDROOM-INT
iptables -C INPUT -i "$int_br" -j WARDROOM-HOST 2>/dev/null || iptables -I INPUT -i "$int_br" -j WARDROOM-HOST
echo "wardroom firewall applied: $INT_NET ($int_br; sandboxes reach only the proxy at $INT_PROXY)"

exit "$missing"
