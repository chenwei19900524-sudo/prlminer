#!/usr/bin/env bash
# 在越南 VPS 上部署 Hysteria2，供手机 Hiddify 直连（不需要家里软路由）。
#
#   sudo ./phone-setup.sh install [--port 8443] [--domain vn.example.com --email you@example.com]
#   sudo ./phone-setup.sh show        # 再次显示导入链接和二维码
#   sudo ./phone-setup.sh uninstall
#
# 没有域名时使用自签名证书（链接里带 insecure=1）；有域名并已解析到本机时用 --domain 自动申请正式证书，更安全。
set -euo pipefail
DIR=/etc/hysteria
die() { echo "错误: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "请用 root 运行"

public_ip() {
  ip -4 route get 1.1.1.1 | awk '{for(i=1;i<NF;i++) if($i=="src"){print $(i+1); exit}}'
}

show() {
  [ -f $DIR/client.env ] || die "还没有安装，先执行 install"
  # shellcheck disable=SC1091
  . $DIR/client.env
  local link="hysteria2://${PASSWORD}@${HOST}:${PORT}/?sni=${SNI}${INSECURE:+&insecure=1}#VN-hy2"
  echo
  echo "Hiddify 导入链接（含密码，请勿外泄）："
  echo "$link"
  echo
  if command -v qrencode >/dev/null; then
    qrencode -t ansiutf8 "$link"
    echo "用 Hiddify 右上角 ＋ → 扫描二维码，或复制上面的链接后选“从剪贴板添加”。"
  fi
}

install() {
  local port=8443 domain="" email=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --port) port="$2"; shift 2 ;;
      --domain) domain="$2"; shift 2 ;;
      --email) email="$2"; shift 2 ;;
      *) die "未知参数 $1" ;;
    esac
  done
  if ss -Hulpn "sport = :$port" | grep -v hysteria | grep -q .; then
    die "UDP $port 已被占用，请用 --port 换一个"
  fi
  [ -z "$domain" ] || [ -n "$email" ] || die "--domain 需要同时提供 --email（用于申请证书）"

  apt-get update -q
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q curl openssl qrencode >/dev/null
  if ! command -v hysteria >/dev/null; then
    # official installer from the Hysteria project: installs /usr/local/bin/hysteria + hysteria-server.service
    bash <(curl -fsSL https://get.hy2.sh/)
  fi

  mkdir -p $DIR
  local password insecure="" sni host
  if [ -f $DIR/client.env ]; then
    password=$(sed -n 's/^PASSWORD=//p' $DIR/client.env)
  fi
  [ -n "${password:-}" ] || password=$(openssl rand -hex 16)

  if [ -n "$domain" ]; then
    sni=$domain; host=$domain
    tls_block="acme:
  domains:
    - $domain
  email: $email"
  else
    sni=www.bing.com; host=$(public_ip); insecure=1
    if [ ! -s $DIR/cert.pem ]; then
      openssl req -x509 -nodes -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -days 3650 \
        -keyout $DIR/key.pem -out $DIR/cert.pem -subj "/CN=$sni" 2>/dev/null
    fi
    tls_block="tls:
  cert: $DIR/cert.pem
  key: $DIR/key.pem"
  fi

  umask 077
  cat > $DIR/config.yaml <<EOF
listen: :$port

$tls_block

auth:
  type: password
  password: $password

# 跨境长距离线路：加大 QUIC 窗口
quic:
  initStreamReceiveWindow: 16777216
  maxStreamReceiveWindow: 16777216
  initConnReceiveWindow: 33554432
  maxConnReceiveWindow: 33554432
EOF
  # the service runs as the User= in the installer's unit (usually "hysteria"); it must be able to read the config
  local svc_user
  svc_user=$(grep -o '^User=[A-Za-z0-9_-]*' /etc/systemd/system/hysteria-server.service 2>/dev/null | tail -1 | cut -d= -f2)
  if [ -n "$svc_user" ] && id "$svc_user" >/dev/null 2>&1; then chown -R "$svc_user": $DIR; fi
  printf 'PASSWORD=%s\nHOST=%s\nPORT=%s\nSNI=%s\nINSECURE=%s\n' "$password" "$host" "$port" "$sni" "$insecure" > $DIR/client.env

  # BBR / buffers (same tuning as ftun-setup.sh)
  cat > /etc/sysctl.d/90-hy2.conf <<'EOF'
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
EOF
  sysctl -q -p /etc/sysctl.d/90-hy2.conf || true

  systemctl enable hysteria-server >/dev/null 2>&1
  systemctl restart hysteria-server
  sleep 2
  systemctl is-active --quiet hysteria-server || { journalctl -u hysteria-server -n 20 --no-pager; die "hysteria 启动失败"; }
  echo "Hysteria2 已在 UDP $port 运行。请在云厂商安全组放行 UDP $port。"
  show
}

uninstall() {
  systemctl disable --now hysteria-server 2>/dev/null || true
  rm -rf $DIR /etc/sysctl.d/90-hy2.conf
  echo "已停止并删除配置（hysteria 程序保留在 /usr/local/bin，可用官方脚本 --remove 删除）"
}

case "${1:-}" in
  install) shift; install "$@" ;;
  show) show ;;
  uninstall) uninstall ;;
  *) sed -n '2,8p' "$0"; exit 2 ;;
esac
