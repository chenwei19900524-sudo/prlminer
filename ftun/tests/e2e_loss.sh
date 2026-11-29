#!/usr/bin/env bash
# End-to-end over two lossy emulated lines (tc netem), in throw-away namespaces.
#   unshare -rnm --fork tests/e2e_loss.sh <ftun-binary>
# router ==wan1 (delay, loss)==\
#        ==wan2 (delay, loss)== vps [ftun server -> udp echo standing in for WireGuard]
set -euo pipefail
FTUN="$(readlink -f "${1:?ftun binary}")"
HERE="$(cd "$(dirname "$0")" && pwd)"
DELAY="${DELAY:-40ms}"; LOSS="${LOSS:-10%}"; COUNT="${COUNT:-3000}"; PPS="${PPS:-1000}"; SIZE="${SIZE:-1200}"
mount -t tmpfs none /run 2>/dev/null || true; mkdir -p /run/netns
ip netns add vps; ip link set lo up; ip -n vps link set lo up
ip -n vps addr add 10.9.0.1/32 dev lo
for i in 1 2; do
  ip link add wan$i type veth peer name ext$i netns vps
  ip addr add 10.$i.0.2/24 dev wan$i; ip link set wan$i up
  ip -n vps addr add 10.$i.0.1/24 dev ext$i; ip -n vps link set ext$i up
done
# emulate loss on both directions of both lines: netem if the kernel has it, else nftables random drop
if tc qdisc add dev wan1 root netem delay $DELAY loss $LOSS limit 100000 2>/dev/null; then
  tc qdisc add dev wan2 root netem delay $DELAY loss $LOSS limit 100000
  for i in 1 2; do ip netns exec vps tc qdisc add dev ext$i root netem delay $DELAY loss $LOSS limit 100000; done
else
  DELAY="0ms (无 netem)"; L=${LOSS%\%}
  rules="table ip loss {
  chain o {
    type filter hook postrouting priority 0;
    oifname { \"wan1\", \"wan2\", \"ext1\", \"ext2\" } numgen random mod 100 < $L drop
  }
}"
  echo "$rules" | nft -f -
  echo "$rules" | ip netns exec vps nft -f -
fi
ip route add 10.9.0.1/32 via 10.1.0.1 dev wan1
ip route add 10.9.0.1/32 via 10.2.0.1 dev wan2 metric 10

KEY=e2e-test-key-0123456789
ip netns exec vps python3 "$HERE/udpbench.py" echo 10.9.0.1:7000 & P1=$!      # raw, reachable over wan1
ip netns exec vps python3 "$HERE/udpbench.py" echo 127.0.0.1:51820 & P2=$!    # behind ftun
ip netns exec vps "$FTUN" server -listen 10.9.0.1:4500 -key $KEY -wg 127.0.0.1:51820 -status 127.0.0.1:7070 2>/tmp/ftun-srv.log & P3=$!
PIDS="$P1 $P2 $P3"
trap 'kill $PIDS 2>/dev/null' EXIT
sleep 0.5

start_client() { # args...
  "$FTUN" client -server 10.9.0.1:4500 -key $KEY -listen 127.0.0.1:51821 -status 127.0.0.1:7071 \
     -path a:dev=wan1 -path b:dev=wan2 "$@" 2>>/tmp/ftun-cli.log & CP=$!
  PIDS="$PIDS $CP"; sleep 1.5
}
bench() { printf '%-42s ' "$1"; python3 "$HERE/udpbench.py" send "$2" $COUNT $PPS $SIZE; }

echo "线路: 2 条, 每条每个方向 延迟 $DELAY 丢包 $LOSS;  $COUNT 包 @ ${PPS}pps, ${SIZE}B, 往返回显"
bench "直连 UDP (单线, 无 FEC)" 10.9.0.1:7000
for args in "-mode balance -fec 0,0" "-mode balance -fec 10,4" "-mode balance -fec 10,8" "-mode redundant -fec 0,0" "-mode redundant -fec 10,3"; do
  start_client $args
  bench "ftun $args" 127.0.0.1:51821
  [ -n "${SHOW_STATUS:-}" ] && "$FTUN" status | tail -5
  kill $CP; wait $CP 2>/dev/null || true; sleep 0.3
done
echo; ip netns exec vps "$FTUN" status -addr 127.0.0.1:7070 | head -8
