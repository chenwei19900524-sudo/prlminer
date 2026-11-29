#!/usr/bin/env bash
# End-to-end test in throw-away network namespaces (no real network touched).
# Run as root, or unprivileged with:  unshare -rnm --fork tests/e2e_netns.sh
#
#   client(192.168.1.10/.20) --lan0-- [router: mwr] --wan1-- isp1 (10.1.0.1)  \  8.8.8.8, 203.0.113.10
#                                                   --wan2-- isp2 (10.2.0.1)  /  on both ISPs
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
MWR="$HERE/bin/mwr"
WORK="$(mktemp -d)"

# isolated /run so `ip netns` and mwr's /run/mwr don't touch the host
mount -t tmpfs none /run 2>/dev/null || true
mkdir -p /run/netns

for ns in client isp1 isp2; do ip netns add $ns; done
ip link set lo up

mkveth() { # name-in-router  peer-ns  router-ip  peer-ip
  ip link add "$1" type veth peer name ext0 netns "$2"
  ip addr add "$3" dev "$1"; ip link set "$1" up
  ip -n "$2" addr add "$4" dev ext0; ip -n "$2" link set ext0 up; ip -n "$2" link set lo up
}
mkveth lan0 client 192.168.1.1/24 192.168.1.10/24
ip -n client addr add 192.168.1.20/24 dev ext0
ip -n client route add default via 192.168.1.1
mkveth wan1 isp1 10.1.0.2/24 10.1.0.1/24
mkveth wan2 isp2 10.2.0.2/24 10.2.0.1/24
ip route add default via 10.1.0.1 dev wan1 metric 100
ip route add default via 10.2.0.1 dev wan2 metric 200   # like a second DHCP lease

for isp in isp1 isp2; do
  ip -n $isp addr add 8.8.8.8/32 dev lo
  ip -n $isp addr add 203.0.113.10/32 dev lo
  ip netns exec $isp nft -f - <<'EOF'
table ip cnt {
  chain c {
    type filter hook input priority 0;
    ip saddr 10.0.0.0/8 icmp type echo-request counter
  }
}
EOF
done

cat > "$WORK/config.yaml" <<'EOF'
lan: {interfaces: [lan0]}
wans:
  - {name: isp1, interface: wan1, gateway: auto, probe: 8.8.8.8}
  - {name: isp2, interface: wan2, gateway: auto, probe: 8.8.8.8}
default_wan: isp1
policies:
  - {name: pc20, src: [192.168.1.20], wan: isp2}
  - {name: vps, dst: ["vps:hk1"], wan: isp2}
vps:
  hosts:
    - {name: hk1, host: 203.0.113.10}
EOF

count() { ip netns exec "$1" nft list chain ip cnt c | grep -o 'packets [0-9]*' | awk '{print $2}'; }
B1=0; B2=0
reset() { B1=$(count isp1); B2=$(count isp2); }
fail=0
expect() { # description  ns-that-must-see-it
  local a b; a=$(( $(count isp1) - B1 )); b=$(( $(count isp2) - B2 ))
  local got=none; [ "$a" -gt 0 ] && got=isp1; [ "$b" -gt 0 ] && got=isp2; [ "$a" -gt 0 ] && [ "$b" -gt 0 ] && got=both
  if [ "$got" = "$2" ]; then echo "PASS  $1 -> $got"; else echo "FAIL  $1 -> $got (want $2)"; fail=1; fi
  reset
}

"$MWR" -c "$WORK/config.yaml" apply
echo

reset
ip netns exec client ping -q -c2 -W1 -I 192.168.1.10 8.8.8.8 >/dev/null; expect ".10 -> 8.8.8.8 (default)" isp1
ip netns exec client ping -q -c2 -W1 -I 192.168.1.20 8.8.8.8 >/dev/null; expect ".20 -> 8.8.8.8 (src policy)" isp2
ip netns exec client ping -q -c2 -W1 -I 192.168.1.10 203.0.113.10 >/dev/null; expect ".10 -> vps:hk1 (dst policy)" isp2

# failover: isp1's upstream dies but wan1 link stays UP and main table still points at wan1
ip -n isp1 addr del 8.8.8.8/32 dev lo
ip -n isp1 addr del 203.0.113.10/32 dev lo
ip -n isp1 addr add 8.8.4.4/32 dev lo   # something isp1 still answers, to prove we really leave via isp2
"$MWR" -c "$WORK/config.yaml" refresh
ip route show table 101 | grep -q 'dev wan2' && echo "PASS  table 101 failed over to wan2" || { echo "FAIL  table 101: $(ip route show table 101)"; fail=1; }
reset
ip netns exec client ping -q -c2 -W1 -I 192.168.1.10 8.8.8.8 >/dev/null && echo "PASS  .10 still reaches 8.8.8.8" || { echo "FAIL  .10 unreachable after failover"; fail=1; }
expect ".10 default traffic during isp1 outage" isp2
# recovery
ip -n isp1 addr add 8.8.8.8/32 dev lo
"$MWR" -c "$WORK/config.yaml" refresh
ip route show table 101 | grep -q 'via 10.1.0.1 dev wan1' && echo "PASS  table 101 restored to wan1" || { echo "FAIL  table 101 not restored"; fail=1; }
reset
ip netns exec client ping -q -c2 -W1 -I 192.168.1.10 8.8.8.8 >/dev/null; expect ".10 back on isp1 after recovery" isp1

echo
"$MWR" -c "$WORK/config.yaml" status
"$MWR" -c "$WORK/config.yaml" down
[ -z "$(ip rule | grep -E '^90[0-9]{2}:')" ] && [ -z "$(ip route show table 1101)" ] && ! nft list table inet mwr >/dev/null 2>&1 \
  && echo "PASS  down removed rules and nft table" || { echo "FAIL  down left state behind"; fail=1; }
rm -rf "$WORK"
exit $fail
