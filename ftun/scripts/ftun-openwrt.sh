#!/bin/sh
# 在 OpenWrt 上部署 ftun 服务端（WireGuard + ftun），用 uci 配置网络/防火墙，procd 管理服务。
#
#   sh ftun-openwrt.sh server [--port 4500] [--public-ip 1.2.3.4] [--bin /path/to/ftun]
#   sh ftun-openwrt.sh uninstall
#
# 打印出的令牌在 Ubuntu 客户端上用：sudo ./scripts/ftun-setup.sh client '令牌'
set -e

REPO_RAW="https://raw.githubusercontent.com/chenwei19900524-sudo/prlminer/claude/kind-euler-13zvb9/ftun/release"
IFACE=wgftun          # uci interface name == device name (no '-' allowed in uci section names)
NET_SRV=10.99.0.1
NET_CLI=10.99.0.2
WG_PORT=51830
MTU=1380
BIN=/usr/bin/ftun

die() { echo "错误: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "请用 root 运行"
[ -f /etc/openwrt_release ] || die "这不是 OpenWrt（Ubuntu/Debian 请用 ftun-setup.sh）"
. /etc/openwrt_release

pkg_install() {
  if command -v apk >/dev/null 2>&1; then
    apk update >/dev/null && apk add "$@"
  else
    opkg update >/dev/null && opkg install "$@"
  fi
}

goarch() {
  case "$DISTRIB_ARCH" in
    x86_64) echo amd64 ;;
    aarch64*) echo arm64 ;;
    arm_cortex-a*) echo armv7 ;;
    arm_*) echo armv5 ;;
    mipsel*) echo mipsle ;;
    mips_*|mips64*) echo mips ;;
    i386*) echo 386 ;;
    *) die "不认识的架构 $DISTRIB_ARCH，请用 --bin 指定自己编译的 ftun" ;;
  esac
}

fetch() { # url dest
  if command -v curl >/dev/null 2>&1; then curl -fL --retry 3 -o "$2" "$1"
  else wget -q -O "$2" "$1"; fi
}

install_bin() {
  src="$1"
  if [ -z "$src" ]; then
    arch=$(goarch)
    here=$(cd "$(dirname "$0")" && pwd)
    if [ -x "$here/../release/ftun-linux-$arch" ]; then
      src="$here/../release/ftun-linux-$arch"
    else
      free_kb=$(df -k /overlay 2>/dev/null | awk 'NR==2{print $4}')
      [ -z "$free_kb" ] || [ "$free_kb" -gt 9000 ] || die "闪存剩余 ${free_kb}KB 不够（需要约 9MB），可挂载 U 盘/extroot 后用 --bin 指定"
      echo "下载 ftun ($arch)..."
      fetch "$REPO_RAW/ftun-linux-$arch" /tmp/ftun.dl || die "下载失败（GitHub 不通时请在电脑上下载 release/ftun-linux-$arch 后 scp 到路由器，用 --bin 指定）"
      src=/tmp/ftun.dl
    fi
  fi
  cp "$src" "$BIN" && chmod 755 "$BIN"
  rm -f /tmp/ftun.dl
  "$BIN" version >/dev/null || die "$BIN 无法运行（架构不对?）"
  echo "已安装 $("$BIN" version)"
}

udp_busy() { netstat -lnu 2>/dev/null | awk '{print $4}' | grep -q ":$1\$"; }

cmd_server() {
  port=4500; pubip=""; bin=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --port) port="$2"; shift 2 ;;
      --public-ip) pubip="$2"; shift 2 ;;
      --bin) bin="$2"; shift 2 ;;
      *) die "未知参数 $1" ;;
    esac
  done

  echo "安装 WireGuard..."
  pkg_install kmod-wireguard wireguard-tools >/dev/null || die "安装 kmod-wireguard / wireguard-tools 失败"
  install_bin "$bin"

  # clean previous install
  /etc/init.d/ftun stop 2>/dev/null || true
  uci -q delete network.$IFACE || true
  uci -q delete network.ftunpeer || true
  ifdown $IFACE 2>/dev/null || true

  udp_busy "$port" && die "UDP $port 已被占用，请用 --port 换一个"
  while udp_busy "$WG_PORT"; do WG_PORT=$((WG_PORT + 1)); done
  if ip -4 -o addr 2>/dev/null | grep -q ' 10\.99\.0\.[0-3]/'; then
    die "10.99.0.0/30 已被其他接口使用"
  fi

  if [ -z "$pubip" ]; then
    . /lib/functions/network.sh
    network_find_wan wan_net && network_get_ipaddr pubip "$wan_net" || true
    [ -n "$pubip" ] || die "无法识别公网 IP，请用 --public-ip 指定"
    case "$pubip" in
      10.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*)
        echo "警告: WAN 口地址 $pubip 是内网/运营商 NAT 地址。客户端必须能访问到本机："
        echo "      请在上级路由/光猫做 UDP $port 端口映射，并用 --public-ip 指定真正的公网 IP 或 DDNS 域名" ;;
    esac
  fi

  mkdir -p /etc/ftun && chmod 700 /etc/ftun
  [ -s /etc/ftun/key ] || "$BIN" genkey > /etc/ftun/key
  chmod 600 /etc/ftun/key
  spriv=$(wg genkey); spub=$(echo "$spriv" | wg pubkey)
  cpriv=$(wg genkey); cpub=$(echo "$cpriv" | wg pubkey)

  # --- network: WireGuard interface, only reachable through ftun on localhost
  uci set network.$IFACE=interface
  uci set network.$IFACE.proto=wireguard
  uci set network.$IFACE.private_key="$spriv"
  uci set network.$IFACE.listen_port="$WG_PORT"
  uci set network.$IFACE.mtu="$MTU"
  uci add_list network.$IFACE.addresses="$NET_SRV/30"
  uci set network.ftunpeer=wireguard_$IFACE
  uci set network.ftunpeer.description=ftun-client
  uci set network.ftunpeer.public_key="$cpub"
  uci add_list network.ftunpeer.allowed_ips="$NET_CLI/32"
  uci commit network

  # --- firewall: own zone, forward + NAT to wan, open ftun's UDP port on wan
  uci -q delete firewall.ftunzone || true
  uci -q delete firewall.ftunfwd || true
  uci -q delete firewall.ftunrule || true
  uci set firewall.ftunzone=zone
  uci set firewall.ftunzone.name=ftun
  uci set firewall.ftunzone.input=ACCEPT
  uci set firewall.ftunzone.output=ACCEPT
  uci set firewall.ftunzone.forward=ACCEPT
  uci add_list firewall.ftunzone.network=$IFACE
  uci set firewall.ftunfwd=forwarding
  uci set firewall.ftunfwd.src=ftun
  uci set firewall.ftunfwd.dest=wan
  uci set firewall.ftunrule=rule
  uci set firewall.ftunrule.name=Allow-ftun
  uci set firewall.ftunrule.src=wan
  uci set firewall.ftunrule.proto=udp
  uci set firewall.ftunrule.dest_port="$port"
  uci set firewall.ftunrule.target=ACCEPT
  uci commit firewall

  # --- procd service
  cat > /etc/init.d/ftun <<EOF
#!/bin/sh /etc/rc.common
START=95
STOP=10
USE_PROCD=1

start_service() {
	procd_open_instance
	procd_set_param command $BIN server -listen 0.0.0.0:$port -key-file /etc/ftun/key -wg 127.0.0.1:$WG_PORT
	procd_set_param respawn 3600 2 0
	procd_set_param stdout 1
	procd_set_param stderr 1
	procd_close_instance
}
EOF
  chmod 755 /etc/init.d/ftun

  # BBR if the kernel module is available (optional)
  if [ -e /lib/modules/"$(uname -r)"/tcp_bbr.ko ] || pkg_install kmod-tcp-bbr >/dev/null 2>&1; then
    printf 'net.core.default_qdisc=fq\nnet.ipv4.tcp_congestion_control=bbr\n' > /etc/sysctl.d/90-ftun.conf
    sysctl -q -p /etc/sysctl.d/90-ftun.conf 2>/dev/null || true
  fi

  /etc/init.d/network reload
  sleep 2
  ifup $IFACE
  /etc/init.d/firewall reload >/dev/null 2>&1
  /etc/init.d/ftun enable
  /etc/init.d/ftun restart
  sleep 2

  pgrep -f "$BIN server" >/dev/null || { logread | grep ftun | tail -5; die "ftun 没有运行起来"; }
  wg show $IFACE >/dev/null 2>&1 || die "WireGuard 接口 $IFACE 没有起来（logread | grep -i wire 查看原因）"

  token=$(printf 'server=%s:%s\nkey=%s\nspub=%s\ncpriv=%s\n' "$pubip" "$port" "$(cat /etc/ftun/key)" "$spub" "$cpriv" | "$BIN" base64)
  cat <<EOF

========================================================================
OpenWrt 服务端已启动（WireGuard 本地端口 $WG_PORT，ftun 对外 UDP $port）。
在客户端（Ubuntu）上执行（令牌含密钥，请勿外泄）：

sudo ./scripts/ftun-setup.sh client '$token'
========================================================================
状态: ftun status -addr 127.0.0.1:7070    日志: logread -e ftun
EOF
}

cmd_uninstall() {
  /etc/init.d/ftun stop 2>/dev/null || true
  /etc/init.d/ftun disable 2>/dev/null || true
  ifdown $IFACE 2>/dev/null || true
  for s in network.$IFACE network.ftunpeer firewall.ftunzone firewall.ftunfwd firewall.ftunrule; do
    uci -q delete $s || true
  done
  uci commit network; uci commit firewall
  rm -rf /etc/init.d/ftun /etc/ftun /etc/sysctl.d/90-ftun.conf
  /etc/init.d/network reload; /etc/init.d/firewall reload >/dev/null 2>&1
  echo "已卸载（$BIN 保留，可 rm $BIN 删除）"
}

case "${1:-}" in
  server) shift; cmd_server "$@" ;;
  uninstall) cmd_uninstall ;;
  *) sed -n '2,7p' "$0"; exit 2 ;;
esac
