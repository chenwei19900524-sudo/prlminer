#!/usr/bin/env bash
# ftun 一键部署：WireGuard（加密 + 三层组网）跑在 ftun（FEC 纠错 + 多线路）之上。
#
#   越南 VPS:   sudo ./ftun-setup.sh server [--port 4500] [--public-ip 1.2.3.4]
#               -> 最后打印一行 client 命令（含连接令牌），复制到国内软路由执行
#   国内软路由: sudo ./ftun-setup.sh client <令牌> [--mode balance|redundant] [--fec 10,3] [--paths "a:dev=eth1 b:dev=ppp0"]
#   任一端:     sudo ./ftun-setup.sh uninstall
set -euo pipefail

IFACE=wg-ftun
NET_SRV=10.99.0.1
NET_CLI=10.99.0.2
WG_PORT=51830          # server: WireGuard listens here, only reachable from localhost (auto-picks a free one)
LOCAL_PORT=51831       # client: ftun's local endpoint that WireGuard talks to (auto-picks a free one)
MTU=1380               # 1492(PPPoE) - 28(IP/UDP) - 26(ftun) - 32(WireGuard) - margin
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"

die() { echo "错误: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "请用 root 运行"

install_bin() {
  local src=""
  for c in "$HERE/../release/ftun-linux-$(dpkg --print-architecture 2>/dev/null || echo amd64)" \
           "$HERE/../release/ftun-linux-amd64" "$HERE/ftun" "$(command -v ftun || true)"; do
    [ -n "$c" ] && [ -x "$c" ] && { src="$c"; break; }
  done
  if [ -z "$src" ]; then
    command -v go >/dev/null || die "找不到 ftun 可执行文件，也没有 Go 编译器（apt install golang 或使用 release/ 里的预编译文件）"
    (cd "$HERE/.." && CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o /usr/local/bin/ftun ./cmd/ftun)
  elif [ "$src" != /usr/local/bin/ftun ]; then
    install -m 755 "$src" /usr/local/bin/ftun
  fi
  echo "已安装 $(/usr/local/bin/ftun version)"
}

udp_port_busy() { ss -Hulpn "sport = :$1" 2>/dev/null | grep -q .; }

# first free UDP port starting at $1 (an existing WireGuard on 51820 etc. is left alone)
pick_udp_port() {
  local p=$1
  while udp_port_busy "$p"; do p=$((p + 1)); [ "$p" -lt $(( $1 + 100 )) ] || die "找不到空闲 UDP 端口"; done
  echo "$p"
}

# stop a previous ftun install so re-running the script is clean
stop_previous() {
  systemctl stop "wg-quick@$IFACE" ftun-client ftun-server 2>/dev/null || true
  ip link del "$IFACE" 2>/dev/null || true
}

check_subnet() {
  local hit
  hit=$(ip -4 -br addr | awk -v ifc="$IFACE" '$1 != ifc' | grep -E ' 10\.99\.0\.[0-3]/' || true)
  [ -z "$hit" ] || die "10.99.0.0/30 已被其他接口使用: $hit"
}

tune_sysctl() {
  cat > /etc/sysctl.d/90-ftun.conf <<'EOF'
net.ipv4.ip_forward = 1
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
net.core.rmem_default = 1048576
net.core.wmem_default = 1048576
net.core.netdev_max_backlog = 16384
net.ipv4.udp_rmem_min = 16384
net.ipv4.udp_wmem_min = 16384
net.ipv4.tcp_mtu_probing = 1
EOF
  modprobe tcp_bbr 2>/dev/null || true
  sysctl -q -p /etc/sysctl.d/90-ftun.conf || echo "警告: 部分 sysctl 未生效（内核不支持 BBR?）"
}

apt_deps() {
  apt-get update -q
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q wireguard-tools nftables iproute2 >/dev/null
}

unit() { # name  description  exec  after
  cat > "/etc/systemd/system/$1.service" <<EOF
[Unit]
Description=$2
Wants=network-online.target
After=network-online.target $4

[Service]
ExecStart=$3
Restart=always
RestartSec=2
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF
}

# Network managers can strip addresses from interfaces they don't own (seen on a HiveOS rig: wg-ftun came up
# with no IPv4 address, so 10.99.0.x was routed out of eth1). Tell them to leave wg-ftun alone; wg-quick's
# PostUp also re-asserts the address.
unmanage_iface() {
  mkdir -p /etc/systemd/network
  printf '[Match]\nName=%s\n\n[Link]\nUnmanaged=yes\n' "$IFACE" > "/etc/systemd/network/00-$IFACE.network"
  if [ -d /etc/NetworkManager/conf.d ]; then
    printf '[keyfile]\nunmanaged-devices=interface-name:%s\n' "$IFACE" > "/etc/NetworkManager/conf.d/90-$IFACE.conf"
    systemctl reload NetworkManager 2>/dev/null || true
  fi
  if systemctl is-active --quiet systemd-networkd; then networkctl reload 2>/dev/null || true; fi
}

wg_dropin() { # make wg-quick follow ftun
  mkdir -p "/etc/systemd/system/wg-quick@$IFACE.service.d"
  cat > "/etc/systemd/system/wg-quick@$IFACE.service.d/ftun.conf" <<EOF
[Unit]
After=$1.service
BindsTo=$1.service
EOF
}

cmd_server() {
  local port=4500 pubip=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --port) port="$2"; shift 2 ;;
      --public-ip) pubip="$2"; shift 2 ;;
      *) die "未知参数 $1" ;;
    esac
  done
  apt_deps
  install_bin
  stop_previous
  check_subnet
  udp_port_busy "$port" && die "UDP $port 已被占用（$(ss -Hulpn "sport = :$port" | awk '{print $NF}' | head -1)），请用 --port 换一个"
  WG_PORT=$(pick_udp_port $WG_PORT)
  echo "WireGuard 使用本地端口 $WG_PORT（仅本机可访问）"
  tune_sysctl
  if [ -z "$pubip" ]; then
    pubip=$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<NF;i++) if($i=="src"){print $(i+1); exit}}')
    echo "公网 IP 自动识别为 $pubip（NAT 后的云主机请用 --public-ip 指定弹性 IP）"
  fi
  local wan_if
  wan_if=$(ip -4 route show default | awk '{for(i=1;i<NF;i++) if($i=="dev"){print $(i+1); exit}}')

  umask 077
  mkdir -p /etc/ftun
  [ -s /etc/ftun/key ] || ftun genkey > /etc/ftun/key
  local spriv spub cpriv cpub
  spriv=$(wg genkey); spub=$(echo "$spriv" | wg pubkey)
  cpriv=$(wg genkey); cpub=$(echo "$cpriv" | wg pubkey)

  cat > /etc/wireguard/$IFACE.conf <<EOF
[Interface]
Address = $NET_SRV/30
ListenPort = $WG_PORT
PrivateKey = $spriv
MTU = $MTU
PostUp = sleep 1; ip -4 addr replace $NET_SRV/30 dev %i

[Peer]
PublicKey = $cpub
AllowedIPs = $NET_CLI/32
EOF

  # NAT tunnel traffic to the internet; WireGuard's own port is only reachable through ftun (localhost)
  cat > /etc/ftun/nft-server.conf <<EOF
table inet ftun
delete table inet ftun
table inet ftun {
    chain input {
        type filter hook input priority -10; policy accept;
        udp dport $WG_PORT iifname != "lo" drop
    }
    chain forward {
        type filter hook forward priority -10; policy accept;
        iifname "$IFACE" tcp flags syn tcp option maxseg size set rt mtu
        oifname "$IFACE" tcp flags syn tcp option maxseg size set rt mtu
    }
    chain postrouting {
        type nat hook postrouting priority srcnat; policy accept;
        ip saddr $NET_SRV/30 oifname "$wan_if" masquerade
    }
}
EOF
  unmanage_iface
  unit ftun-nft "ftun NAT rules" "/usr/sbin/nft -f /etc/ftun/nft-server.conf" ""
  sed -i 's/^ExecStart=/Type=oneshot\nRemainAfterExit=yes\nExecStart=/; /^Restart/d' /etc/systemd/system/ftun-nft.service
  unit ftun-server "ftun server" "/usr/local/bin/ftun server -listen 0.0.0.0:$port -key-file /etc/ftun/key -wg 127.0.0.1:$WG_PORT" "ftun-nft.service"
  wg_dropin ftun-server
  # a host firewall (ufw / iptables DROP policy) would drop traffic arriving on wg-ftun even though the
  # WireGuard handshake (which only uses localhost) succeeds — open the tunnel explicitly
  if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q '^Status: active'; then
    ufw allow "$port"/udp >/dev/null
    ufw allow in on "$IFACE" >/dev/null
    ufw route allow in on "$IFACE" out on "$wan_if" >/dev/null
    echo "已在 ufw 中放行 UDP $port 和隧道接口 $IFACE"
  elif iptables -S INPUT 2>/dev/null | grep -q '^-P INPUT DROP' || iptables -S FORWARD 2>/dev/null | grep -q '^-P FORWARD DROP'; then
    iptables -C INPUT -i "$IFACE" -j ACCEPT 2>/dev/null || iptables -I INPUT -i "$IFACE" -j ACCEPT
    iptables -C INPUT -p udp --dport "$port" -j ACCEPT 2>/dev/null || iptables -I INPUT -p udp --dport "$port" -j ACCEPT
    iptables -C FORWARD -i "$IFACE" -j ACCEPT 2>/dev/null || iptables -I FORWARD -i "$IFACE" -j ACCEPT
    iptables -C FORWARD -o "$IFACE" -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null \
      || iptables -I FORWARD -o "$IFACE" -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
    echo "警告: iptables 默认策略为 DROP，已临时放行隧道；如需重启后保留请保存规则（如 netfilter-persistent save）"
  fi
  systemctl daemon-reload
  systemctl enable ftun-nft ftun-server "wg-quick@$IFACE" >/dev/null 2>&1
  systemctl restart ftun-nft ftun-server "wg-quick@$IFACE"

  local token
  token=$(printf 'server=%s:%s\nkey=%s\nspub=%s\ncpriv=%s\n' "$pubip" "$port" "$(cat /etc/ftun/key)" "$spub" "$cpriv" | base64 -w0)
  cat <<EOF

========================================================================
服务端已启动。请确认云厂商安全组放行 UDP $port。
在国内软路由上执行（令牌含密钥，请勿外泄）：

sudo ./ftun-setup.sh client $token
========================================================================
EOF
}

cmd_client() {
  local token="${1:-}"; [ -n "$token" ] || die "缺少令牌（在服务端执行 server 后获得）"; shift
  local mode=balance fec=10,3 paths=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --mode) mode="$2"; shift 2 ;;
      --fec) fec="$2"; shift 2 ;;
      --paths) paths="$2"; shift 2 ;;
      *) die "未知参数 $1" ;;
    esac
  done
  local kv server key spub cpriv
  kv=$(echo "$token" | base64 -d 2>/dev/null) || die "令牌格式错误"
  server=$(echo "$kv" | sed -n 's/^server=//p'); key=$(echo "$kv" | sed -n 's/^key=//p')
  spub=$(echo "$kv" | sed -n 's/^spub=//p'); cpriv=$(echo "$kv" | sed -n 's/^cpriv=//p')
  [ -n "$server" ] && [ -n "$key" ] && [ -n "$spub" ] && [ -n "$cpriv" ] || die "令牌不完整"

  apt_deps
  install_bin
  stop_previous
  check_subnet
  LOCAL_PORT=$(pick_udp_port $LOCAL_PORT)
  tune_sysctl

  if [ -z "$paths" ] && command -v mwr >/dev/null; then
    paths=$(mwr paths --exclude "$IFACE" 2>/dev/null | tr '\n' ' ' || true)
    [ -n "$paths" ] && echo "从 mwr 读取到线路: $paths"
  fi
  local path_args=""
  for p in $paths; do path_args="$path_args -path $p"; done

  umask 077
  mkdir -p /etc/ftun
  printf '%s\n' "$key" > /etc/ftun/key
  cat > /etc/wireguard/$IFACE.conf <<EOF
[Interface]
Address = $NET_CLI/30
PrivateKey = $cpriv
MTU = $MTU
PostUp = sleep 1; ip -4 addr replace $NET_CLI/30 dev %i
# 不让 wg-quick 改路由：由 mwr 把它当作一条 WAN 按策略分流
Table = off

[Peer]
PublicKey = $spub
Endpoint = 127.0.0.1:$LOCAL_PORT
AllowedIPs = 0.0.0.0/0
PersistentKeepalive = 15
EOF
  unmanage_iface
  unit ftun-client "ftun client" \
    "/usr/local/bin/ftun client -server $server -key-file /etc/ftun/key -listen 127.0.0.1:$LOCAL_PORT -mode $mode -fec $fec$path_args" \
    "mwr.service"
  wg_dropin ftun-client
  systemctl daemon-reload
  systemctl enable ftun-client "wg-quick@$IFACE" >/dev/null 2>&1
  systemctl restart ftun-client "wg-quick@$IFACE"
  sleep 3
  if ! ip -4 -br addr show "$IFACE" | grep -q "$NET_CLI"; then
    echo "警告: $IFACE 上没有 $NET_CLI 地址（被其他网络管理程序清除?），正在补上"
    ip -4 addr replace $NET_CLI/30 dev "$IFACE"
  fi
  if ping -c 8 -W 2 $NET_SRV >/dev/null 2>&1; then
    echo "隧道已连通：ping $NET_SRV 成功"
  else
    echo "警告: 暂时 ping 不通 $NET_SRV，用 'ftun status' 和 'journalctl -u ftun-client' 排查"
  fi
  cat <<EOF

把隧道作为一条 WAN 加入 /etc/mwr/config.yaml，然后 mwr apply：

wans:
  - name: vn
    interface: $IFACE
    gateway: none
    probe: $NET_SRV
policies:
  - name: via-vn            # 例：这台设备全部走越南
    src: [192.168.1.50]
    wan: vn

查看状态: ftun status
EOF
}

cmd_uninstall() {
  systemctl disable --now "wg-quick@$IFACE" ftun-client ftun-server ftun-nft 2>/dev/null || true
  nft delete table inet ftun 2>/dev/null || true
  rm -rf "/etc/systemd/system/wg-quick@$IFACE.service.d" /etc/systemd/system/ftun-{client,server,nft}.service
  rm -f "/etc/wireguard/$IFACE.conf" /etc/sysctl.d/90-ftun.conf \
        "/etc/systemd/network/00-$IFACE.network" "/etc/NetworkManager/conf.d/90-$IFACE.conf"
  rm -rf /etc/ftun
  systemctl daemon-reload
  echo "已卸载（/usr/local/bin/ftun 保留）"
}

case "${1:-}" in
  server) shift; cmd_server "$@" ;;
  client) shift; cmd_client "$@" ;;
  uninstall) cmd_uninstall ;;
  *) sed -n '2,8p' "$0"; exit 2 ;;
esac
