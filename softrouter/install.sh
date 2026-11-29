#!/usr/bin/env bash
# 在 Debian 12 / Ubuntu 22.04+ 上安装 mwr
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "请用 root 运行: sudo ./install.sh"; exit 1; }
cd "$(dirname "$(readlink -f "$0")")"

PREFIX=/usr/local/lib/mwr
apt-get update -q
apt-get install -y -q nftables iproute2 iputils-ping python3 python3-yaml openssh-client dnsmasq

rm -rf "$PREFIX"
mkdir -p "$PREFIX"
cp -r mwr bin "$PREFIX/"
ln -sf "$PREFIX/bin/mwr" /usr/local/bin/mwr

mkdir -p /etc/mwr/lists
if [ ! -f /etc/mwr/config.yaml ]; then
  cp config.example.yaml /etc/mwr/config.yaml
  cp -n lists/* /etc/mwr/lists/
  echo ">>> 已生成 /etc/mwr/config.yaml，请先按实际网卡修改它"
fi

cp systemd/mwr.service systemd/mwr-refresh.service systemd/mwr-refresh.timer /etc/systemd/system/
systemctl daemon-reload

if dnsmasq --version | grep -q 'no-nftset'; then
  echo "!!! 当前 dnsmasq 不支持 nftset，域名分流不可用（需要 Debian 12 / Ubuntu 23.04 及以上）"
fi

cat <<'MSG'

安装完成。接下来：
  1. 编辑 /etc/mwr/config.yaml
  2. mwr check                   # 校验配置
  3. mwr apply --dry-run         # 预览要执行的命令
  4. systemctl enable --now mwr mwr-refresh.timer
  5. mwr status
MSG
