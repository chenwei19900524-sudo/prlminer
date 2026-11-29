#!/usr/bin/env bash
# Full stack: WireGuard (userspace wireguard-go) over ftun over two lossy lines.
# 注意: 开发环境无法运行 WireGuard，此脚本尚未实际跑通过，供在真实 Linux 机器上验证用。
#   unshare -rnm --fork tests/e2e_wg.sh <ftun> <wireguard-go>
set -euo pipefail
FTUN="$(readlink -f "$1")"; WGGO="$(readlink -f "$2")"
HERE="$(cd "$(dirname "$0")" && pwd)"
L="${LOSS:-5}"
mount -t tmpfs none /run 2>/dev/null || true; mkdir -p /run/netns /var/run/wireguard
ip netns add vps; ip link set lo up; ip -n vps link set lo up
ip -n vps addr add 10.9.0.1/32 dev lo
for i in 1 2; do
  ip link add wan$i type veth peer name ext$i netns vps
  ip addr add 10.$i.0.2/24 dev wan$i; ip link set wan$i up
  ip -n vps addr add 10.$i.0.1/24 dev ext$i; ip -n vps link set ext$i up
done
ip route add 10.9.0.1/32 via 10.1.0.1 dev wan1
ip route add 10.9.0.1/32 via 10.2.0.1 dev wan2 metric 10
rules="table ip loss {
  chain o {
    type filter hook postrouting priority 0;
    oifname { \"wan1\", \"wan2\", \"ext1\", \"ext2\" } numgen random mod 100 < $L drop
  }
}"
echo "$rules" | nft -f -; echo "$rules" | ip netns exec vps nft -f -

KEY=e2e-test-key-0123456789
SPRIV=$(wg genkey); SPUB=$(echo "$SPRIV" | wg pubkey); CPRIV=$(wg genkey); CPUB=$(echo "$CPRIV" | wg pubkey)
PIDS=""
trap 'kill $PIDS 2>/dev/null; true' EXIT

# --- VPS side
ip netns exec vps env WG_PROCESS_FOREGROUND=1 "$WGGO" wg-ftun >/dev/null 2>&1 & PIDS="$PIDS $!"; sleep 0.5
ip netns exec vps wg set wg-ftun listen-port 51820 private-key <(echo "$SPRIV") peer "$CPUB" allowed-ips 10.99.0.2/32
ip -n vps addr add 10.99.0.1/30 dev wg-ftun; ip -n vps link set wg-ftun mtu 1380 up
ip netns exec vps "$FTUN" server -listen 10.9.0.1:4500 -key $KEY -wg 127.0.0.1:51820 2>/dev/null & PIDS="$PIDS $!"
ip netns exec vps python3 "$HERE/tcpbench.py" sink 0.0.0.0:9000 & PIDS="$PIDS $!"

# --- router side
env WG_PROCESS_FOREGROUND=1 "$WGGO" wg-ftun >/dev/null 2>&1 & PIDS="$PIDS $!"; sleep 0.5
wg set wg-ftun private-key <(echo "$CPRIV") peer "$SPUB" endpoint 127.0.0.1:51821 allowed-ips 10.99.0.0/30 persistent-keepalive 5
ip addr add 10.99.0.2/30 dev wg-ftun; ip link set wg-ftun mtu 1380 up

run_case() { # label  ftun-args...
  local label="$1"; shift
  "$FTUN" client -server 10.9.0.1:4500 -key $KEY -listen 127.0.0.1:51821 -path a:dev=wan1 -path b:dev=wan2 "$@" 2>/dev/null & local cp=$!
  sleep 2; ping -c 2 -W 1 10.99.0.1 >/dev/null 2>&1 || true
  local pl; pl=$(ping -q -c 300 -i 0.01 -W 1 10.99.0.1 | grep -o '[0-9.]*% packet loss')
  printf '%-36s ping %-16s TCP ' "$label" "$pl"; python3 "$HERE/tcpbench.py" send 10.99.0.1:9000 64 12
  kill $cp; wait $cp 2>/dev/null || true; sleep 0.5
}

echo "两条线路, 每条每个方向丢包 ${L}%"
printf '%-36s ping %-16s TCP ' "直连 (单线, 无隧道)" "$(ping -q -c 300 -i 0.01 -W 1 10.9.0.1 | grep -o '[0-9.]*% packet loss')"
python3 "$HERE/tcpbench.py" send 10.9.0.1:9000 64 12
run_case "WG over ftun, 无 FEC, balance" -mode balance -fec 0,0
run_case "WG over ftun, FEC 10,4, balance" -mode balance -fec 10,4
run_case "WG over ftun, FEC 10,3, redundant" -mode redundant -fec 10,3
