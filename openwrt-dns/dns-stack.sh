#!/bin/sh
# dns-stack — OpenWrt 一键 DNS 系统
#
#   客户端 ──► dnsmasq:53 (DHCP/本地主机名) ──► AdGuardHome (广告过滤/统计) ──► SmartDNS (国内外分流/测速/缓存) ──► 上游
#
# 子命令：install | apply | uninstall | status | test | update-lists | watchdog | failover | restore | help
# 适用：OpenWrt 21.02 / 22.03 / 23.05 / 24.10（opkg）以及 25.x（apk）。
#
# 用法示例：
#   sh dns-stack.sh install                     # 默认：full 模式，dnsmasq 在前
#   sh dns-stack.sh install --front adguard     # AdGuardHome 直接监听 53，可看到每台设备的查询
#   sh dns-stack.sh install --mode smartdns     # 小闪存设备：只装 SmartDNS（含 anti-AD 去广告）
#   sh dns-stack.sh install --proxy-dns 127.0.0.1:7874   # 国外域名交给代理插件的 DNS

VERSION=1.0.0

SELF_BIN=/usr/bin/dns-stack
BASE=/etc/dns-stack
CONF=$BASE/dns-stack.conf
CRED=$BASE/credentials
STATE=$BASE/state
USER_SMARTDNS=$BASE/smartdns-user.conf
SMARTDNS_DIR=/etc/smartdns
CHINA_SET=$SMARTDNS_DIR/domain-set/china.conf
ANTIAD_SMARTDNS=$SMARTDNS_DIR/anti-ad.conf
SMARTDNS_CUSTOM=$SMARTDNS_DIR/custom.conf
FAILOVER_FLAG=/tmp/dns-stack.failover
FAILCOUNT_FILE=/tmp/dns-stack.failcount
LOCK_DIR=/tmp/dns-stack.lock
CRONTAB=/etc/crontabs/root

# ---------------------------------------------------------------- 默认配置
# 这些值会被 /etc/dns-stack/dns-stack.conf 覆盖，再被命令行参数覆盖。
MODE=full                 # full | smartdns | adguard
FRONT=dnsmasq             # dnsmasq | adguard   （谁监听 53 端口）
SMARTDNS_PORT=6053
AGH_DNS_PORT=5553         # FRONT=adguard 时 AdGuardHome 实际监听 53，此值不用
AGH_WEB_PORT=3000
AGH_USER=admin
AGH_PASS=                 # 留空则自动生成随机密码，写入 /etc/dns-stack/credentials
DNSMASQ_ALT_PORT=54       # FRONT=adguard 时 dnsmasq 让出 53，改到此端口只管本地主机名
IPV6=1                    # 0 = 不返回 AAAA 记录
HIJACK_DNS=1              # 劫持局域网所有 53 端口查询到路由器
BLOCK_DOT=0               # 1 = 拦截局域网到外网的 853（DoT），强制设备用路由器 DNS
ADBLOCK=1
WATCHDOG=1
LUCI=1                    # 尝试安装 luci-app-smartdns
SMARTDNS_CACHE=32768
SMARTDNS_SPEED_CHECK="ping,tcp:80,tcp:443"
MIN_FREE_KB_AGH=30000     # 安装 AdGuardHome 至少需要的 overlay 剩余空间（KB）

# 国内组：明文 UDP（不依赖系统时间，开机即可用）+ DoH
CN_DNS="223.5.5.5 223.6.6.6 119.29.29.29"
CN_DOH="https://223.5.5.5/dns-query https://1.12.12.12/dns-query"
# 国外组（默认组）：DoT 写成 IP#TLS主机名，DoH 用 IP 形式避免引导解析
FOREIGN_DOT="1.1.1.1#cloudflare-dns.com 8.8.8.8#dns.google 9.9.9.9#dns.quad9.net"
FOREIGN_DOH="https://1.1.1.1/dns-query https://8.8.8.8/dns-query"
FOREIGN_PROXY_DNS=        # 例如 127.0.0.1:7874；设置后国外组只用它
# 总是走国内组的域名（cn 顶级域、NTP 校时，避免开机时钟不准导致 TLS 失败）
CN_EXTRA_DOMAINS="cn pool.ntp.org ntp.org ntp.aliyun.com ntp.tencent.com time.apple.com time.windows.com"
# 看门狗 / 自检用的域名与应急 DNS
TEST_DOMAINS="www.baidu.com www.qq.com"
FOREIGN_TEST_DOMAIN=www.google.com
FALLBACK_DNS="223.5.5.5 119.29.29.29"

# AdGuardHome 过滤规则（名称|URL，空格分隔，名称里不要有空格）
AGH_FILTERS="AdGuard_DNS_filter|https://adguardteam.github.io/HostlistsRegistry/assets/filter_1.txt anti-AD|https://anti-ad.net/easylist.txt"
ANTIAD_SMARTDNS_URL=https://anti-ad.net/anti-ad-for-smartdns.conf

# 中国域名表的镜像（%s = 文件名），依次尝试
CHINA_LIST_MIRRORS="https://raw.githubusercontent.com/felixonmars/dnsmasq-china-list/master/%s https://cdn.jsdelivr.net/gh/felixonmars/dnsmasq-china-list@master/%s https://fastly.jsdelivr.net/gh/felixonmars/dnsmasq-china-list@master/%s https://gitee.com/felixonmars/dnsmasq-china-list/raw/master/%s"
CHINA_LIST_FILES="accelerated-domains.china.conf apple.china.conf"

# ---------------------------------------------------------------- 输出
if [ -t 1 ]; then
	C_R='\033[31m'; C_G='\033[32m'; C_Y='\033[33m'; C_B='\033[36m'; C_0='\033[0m'
else
	C_R=; C_G=; C_Y=; C_B=; C_0=
fi
QUIET=0
log()  { logger -t dns-stack "$*" 2>/dev/null; }
info() { [ "$QUIET" = 1 ] || printf "${C_B}[*]${C_0} %s\n" "$*"; log "$*"; }
ok()   { [ "$QUIET" = 1 ] || printf "${C_G}[✓]${C_0} %s\n" "$*"; log "$*"; }
warn() { printf "${C_Y}[!]${C_0} %s\n" "$*" >&2; log "WARN: $*"; }
err()  { printf "${C_R}[✗]${C_0} %s\n" "$*" >&2; log "ERROR: $*"; }
die()  { err "$*"; exit 1; }

have() { command -v "$1" >/dev/null 2>&1; }

run_to() { # run_to 秒数 命令...
	local t=$1; shift
	if have timeout; then timeout "$t" "$@"; else "$@"; fi
}

# ---------------------------------------------------------------- 配置读写
load_conf() {
	[ -f "$CONF" ] && . "$CONF"
	if [ -f "$CRED" ]; then
		# 命令行给了就用命令行的
		local u p
		u=$(sed -n "s/^AGH_USER='\(.*\)'$/\1/p" "$CRED")
		p=$(sed -n "s/^AGH_PASS='\(.*\)'$/\1/p" "$CRED")
		[ -n "$u" ] && AGH_USER=$u
		[ -n "$p" ] && AGH_PASS=$p
	fi
}

save_conf() {
	mkdir -p "$BASE"
	cat > "$CONF.tmp" <<EOF
# dns-stack $VERSION 配置。修改后执行：dns-stack apply
MODE='$MODE'
FRONT='$FRONT'
SMARTDNS_PORT='$SMARTDNS_PORT'
AGH_DNS_PORT='$AGH_DNS_PORT'
AGH_WEB_PORT='$AGH_WEB_PORT'
DNSMASQ_ALT_PORT='$DNSMASQ_ALT_PORT'
IPV6='$IPV6'
HIJACK_DNS='$HIJACK_DNS'
BLOCK_DOT='$BLOCK_DOT'
ADBLOCK='$ADBLOCK'
WATCHDOG='$WATCHDOG'
LUCI='$LUCI'
SMARTDNS_CACHE='$SMARTDNS_CACHE'
SMARTDNS_SPEED_CHECK='$SMARTDNS_SPEED_CHECK'
CN_DNS='$CN_DNS'
CN_DOH='$CN_DOH'
FOREIGN_DOT='$FOREIGN_DOT'
FOREIGN_DOH='$FOREIGN_DOH'
FOREIGN_PROXY_DNS='$FOREIGN_PROXY_DNS'
CN_EXTRA_DOMAINS='$CN_EXTRA_DOMAINS'
TEST_DOMAINS='$TEST_DOMAINS'
FOREIGN_TEST_DOMAIN='$FOREIGN_TEST_DOMAIN'
FALLBACK_DNS='$FALLBACK_DNS'
AGH_FILTERS='$AGH_FILTERS'
ANTIAD_SMARTDNS_URL='$ANTIAD_SMARTDNS_URL'
CHINA_LIST_MIRRORS='$CHINA_LIST_MIRRORS'
CHINA_LIST_FILES='$CHINA_LIST_FILES'
EOF
	mv "$CONF.tmp" "$CONF"
	if [ -n "$AGH_PASS" ]; then
		umask 077
		printf "AGH_USER='%s'\nAGH_PASS='%s'\n" "$AGH_USER" "$AGH_PASS" > "$CRED"
		chmod 600 "$CRED"
		umask 022
	fi
}

parse_args() {
	while [ $# -gt 0 ]; do
		case "$1" in
			--mode) MODE=$2; shift ;;
			--front) FRONT=$2; shift ;;
			--proxy-dns) FOREIGN_PROXY_DNS=$2; shift ;;
			--agh-user) AGH_USER=$2; shift ;;
			--agh-pass) AGH_PASS=$2; shift ;;
			--agh-web-port) AGH_WEB_PORT=$2; shift ;;
			--smartdns-port) SMARTDNS_PORT=$2; shift ;;
			--no-hijack) HIJACK_DNS=0 ;;
			--hijack) HIJACK_DNS=1 ;;
			--block-dot) BLOCK_DOT=1 ;;
			--no-block-dot) BLOCK_DOT=0 ;;
			--no-adblock) ADBLOCK=0 ;;
			--adblock) ADBLOCK=1 ;;
			--no-ipv6) IPV6=0 ;;
			--ipv6) IPV6=1 ;;
			--no-watchdog) WATCHDOG=0 ;;
			--no-luci) LUCI=0 ;;
			--reset-adguard) RESET_AGH=1 ;;
			--purge) PURGE=1 ;;
			--force) FORCE=1 ;;
			-q|--quiet) QUIET=1 ;;
			*) die "未知参数：$1（dns-stack help 查看用法）" ;;
		esac
		shift
	done
}

validate_conf() {
	case "$MODE" in full|smartdns|adguard) ;; *) die "MODE 只能是 full / smartdns / adguard" ;; esac
	case "$FRONT" in dnsmasq|adguard) ;; *) die "FRONT 只能是 dnsmasq / adguard" ;; esac
	[ "$MODE" = smartdns ] && [ "$FRONT" = adguard ] && die "smartdns 模式没有 AdGuardHome，不能用 --front adguard"
	case "$AGH_USER$AGH_PASS" in *\'*|*\"*|*\\*|*' '*) die "AdGuardHome 用户名/密码不能包含引号、反斜杠或空格" ;; esac
	if [ -n "$AGH_PASS" ] && [ ${#AGH_PASS} -lt 8 ]; then die "AdGuardHome 密码至少 8 位"; fi
	for p in "$SMARTDNS_PORT" "$AGH_DNS_PORT" "$AGH_WEB_PORT" "$DNSMASQ_ALT_PORT"; do
		case "$p" in ''|*[!0-9]*) die "端口必须是数字：$p" ;; esac
	done
}

uses_smartdns() { [ "$MODE" = full ] || [ "$MODE" = smartdns ]; }
uses_agh() { [ "$MODE" = full ] || [ "$MODE" = adguard ]; }

agh_dns_port_eff() { if [ "$FRONT" = adguard ]; then echo 53; else echo "$AGH_DNS_PORT"; fi; }

# dnsmasq 之后的第一跳
backend_port() {
	if uses_agh; then echo "$AGH_DNS_PORT"; else echo "$SMARTDNS_PORT"; fi
}

lan_ip() {
	local ip
	ip=$(uci -q get network.lan.ipaddr | awk '{print $1}')
	echo "${ip%%/*}"
}

lan_domain() {
	local d
	d=$(uci -q get dhcp.@dnsmasq[0].domain)
	echo "${d:-lan}"
}

# ---------------------------------------------------------------- 包管理（opkg / apk）
PM=
detect_pm() {
	if have apk && { [ -e /etc/apk/repositories ] || [ -d /etc/apk/repositories.d ]; }; then
		PM=apk
	elif have opkg; then
		PM=opkg
	else
		die "找不到 opkg 或 apk，这不像 OpenWrt"
	fi
}

pkg_update() {
	info "更新软件源（$PM）..."
	case $PM in
		opkg) opkg update >/tmp/dns-stack.pm.log 2>&1 ;;
		apk) apk update >/tmp/dns-stack.pm.log 2>&1 ;;
	esac || { tail -n 20 /tmp/dns-stack.pm.log >&2; return 1; }
}

pkg_installed() {
	case $PM in
		opkg) opkg list-installed 2>/dev/null | grep -q "^$1 " ;;
		apk) apk info -e "$1" >/dev/null 2>&1 ;;
	esac
}

pkg_install() { # 安装单个包，并记录哪些是本脚本装的（卸载 --purge 时只删这些）
	local p=$1
	pkg_installed "$p" && return 0
	info "安装 $p ..."
	case $PM in
		opkg) opkg install "$p" >/tmp/dns-stack.pm.log 2>&1 ;;
		apk) apk add "$p" >/tmp/dns-stack.pm.log 2>&1 ;;
	esac
	if pkg_installed "$p"; then
		mkdir -p "$STATE"
		grep -qx "$p" "$STATE/pkgs" 2>/dev/null || echo "$p" >> "$STATE/pkgs"
		return 0
	fi
	return 1
}

pkg_remove() {
	case $PM in
		opkg) opkg remove "$1" >/dev/null 2>&1 ;;
		apk) apk del "$1" >/dev/null 2>&1 ;;
	esac
}

free_kb() {
	local d=/overlay
	[ -d "$d" ] || d=/
	df -k "$d" 2>/dev/null | awk 'NR==2{print $4}'
}

# ---------------------------------------------------------------- 下载
fetch() { # fetch URL 输出文件
	if have curl; then
		curl -fsSL --connect-timeout 10 -m 180 --retry 2 -o "$2" "$1"
	elif have uclient-fetch; then
		uclient-fetch -q -T 30 -O "$2" "$1"
	else
		wget -q -T 30 -O "$2" "$1"
	fi
}

# ---------------------------------------------------------------- DNS 查询
# dns_q 服务器 端口 域名  → 有应答记录返回 0
dns_q() {
	local h=$1 p=$2 n=$3
	if have drill; then
		run_to 8 drill -p "$p" "$n" @"$h" 2>/dev/null | grep -qE 'ANSWER: [1-9]'
	elif have dig; then
		run_to 8 dig +time=3 +tries=1 -p "$p" @"$h" "$n" 2>/dev/null | grep -qE 'ANSWER: [1-9]'
	else
		# busybox nslookup 支持 "IP:端口" 形式的服务器
		run_to 8 nslookup "$n" "$h:$p" 2>/dev/null | grep -q '^Name:'
	fi
}

# 返回 "xx msec"（仅 drill/dig 可用）
dns_q_time() {
	local h=$1 p=$2 n=$3 out
	if have drill; then
		out=$(run_to 8 drill -p "$p" "$n" @"$h" 2>/dev/null)
	elif have dig; then
		out=$(run_to 8 dig +time=3 +tries=1 -p "$p" @"$h" "$n" 2>/dev/null)
	else
		dns_q "$h" "$p" "$n" && echo ok && return 0
		return 1
	fi
	echo "$out" | grep -qE 'ANSWER: [1-9]' || return 1
	echo "$out" | sed -n 's/^;; Query time: \([0-9]*\).*/\1 ms/p'
}

dns_q_any() { # 任意一个测试域名能解析即成功
	local d
	for d in $TEST_DOMAINS; do
		dns_q "$1" "$2" "$d" && return 0
	done
	return 1
}

wait_dns() { # wait_dns 服务器 端口 秒数
	local i=0
	while [ $i -lt "$3" ]; do
		dns_q_any "$1" "$2" && return 0
		sleep 2; i=$((i + 2))
	done
	return 1
}

# ---------------------------------------------------------------- dnsmasq
DNSMASQ='dhcp.@dnsmasq[0]'

save_dnsmasq_orig() {
	mkdir -p "$STATE"
	[ -f "$STATE/dnsmasq.orig" ] && return 0
	{
		for o in noresolv cachesize port localuse; do
			echo "ORIG_$o='$(uci -q get $DNSMASQ.$o)'"
		done
		echo "ORIG_server='$(uci -q get $DNSMASQ.server)'"
	} > "$STATE/dnsmasq.orig"
}

dnsmasq_set_servers() {
	local s
	uci -q delete $DNSMASQ.server
	for s in "$@"; do uci add_list $DNSMASQ.server="$s"; done
}

dhcp_opt_dns_add() {
	local ip opt
	ip=$(lan_ip)
	[ -n "$ip" ] || return 0
	opt="6,$ip"
	uci -q get dhcp.lan.dhcp_option | tr ' ' '\n' | grep -q '^6,' && return 0
	uci add_list dhcp.lan.dhcp_option="$opt"
	echo "$opt" > "$STATE/dhcp_opt_added"
}

dhcp_opt_dns_remove() {
	[ -f "$STATE/dhcp_opt_added" ] || return 0
	uci -q del_list dhcp.lan.dhcp_option="$(cat "$STATE/dhcp_opt_added")"
	rm -f "$STATE/dhcp_opt_added"
}

# 正常模式下的 dnsmasq
apply_dnsmasq_normal() {
	uci set $DNSMASQ.noresolv='1'
	uci set $DNSMASQ.localuse='1'
	uci set $DNSMASQ.cachesize='0'          # 缓存交给 SmartDNS / AdGuardHome
	if [ "$FRONT" = adguard ]; then
		uci set $DNSMASQ.port="$DNSMASQ_ALT_PORT"
		if uses_smartdns; then
			dnsmasq_set_servers "127.0.0.1#$SMARTDNS_PORT"
		else
			dnsmasq_set_servers $FALLBACK_DNS
		fi
		dhcp_opt_dns_add
	else
		uci -q delete $DNSMASQ.port
		dnsmasq_set_servers "127.0.0.1#$(backend_port)"
		dhcp_opt_dns_remove
	fi
	uci commit dhcp
}

# 应急模式：dnsmasq 直接用公共 DNS，保证能上网
apply_dnsmasq_failover() {
	local s list=
	uci set $DNSMASQ.noresolv='1'
	uci set $DNSMASQ.localuse='1'
	uci set $DNSMASQ.cachesize='1000'
	uci -q delete $DNSMASQ.port
	for s in $FALLBACK_DNS; do list="$list $s"; done
	dnsmasq_set_servers $list
	dhcp_opt_dns_remove
	uci commit dhcp
}

restore_dnsmasq_orig() {
	[ -f "$STATE/dnsmasq.orig" ] || return 0
	local o v s
	. "$STATE/dnsmasq.orig"
	for o in noresolv cachesize port localuse; do
		eval "v=\$ORIG_$o"
		if [ -n "$v" ]; then uci set $DNSMASQ.$o="$v"; else uci -q delete $DNSMASQ.$o; fi
	done
	uci -q delete $DNSMASQ.server
	for s in $ORIG_server; do uci add_list $DNSMASQ.server="$s"; done
	dhcp_opt_dns_remove
	uci commit dhcp
}

# ---------------------------------------------------------------- 防火墙
FW_SECTIONS="dns_stack_hijack dns_stack_hijack6 dns_stack_block_dot"

remove_firewall() {
	local s
	for s in $FW_SECTIONS; do uci -q delete firewall.$s; done
	uci commit firewall
}

apply_firewall() {
	local s
	for s in $FW_SECTIONS; do uci -q delete firewall.$s; done
	if [ "$HIJACK_DNS" = 1 ]; then
		uci set firewall.dns_stack_hijack=redirect
		uci set firewall.dns_stack_hijack.name='dns-stack: DNS hijack IPv4'
		uci set firewall.dns_stack_hijack.src='lan'
		uci set firewall.dns_stack_hijack.proto='tcp udp'
		uci set firewall.dns_stack_hijack.src_dport='53'
		uci set firewall.dns_stack_hijack.dest_port='53'
		uci set firewall.dns_stack_hijack.target='DNAT'
		uci set firewall.dns_stack_hijack.family='ipv4'
		if [ "$IPV6" = 1 ] && [ -x /sbin/fw4 ]; then
			uci set firewall.dns_stack_hijack6=redirect
			uci set firewall.dns_stack_hijack6.name='dns-stack: DNS hijack IPv6'
			uci set firewall.dns_stack_hijack6.src='lan'
			uci set firewall.dns_stack_hijack6.proto='tcp udp'
			uci set firewall.dns_stack_hijack6.src_dport='53'
			uci set firewall.dns_stack_hijack6.dest_port='53'
			uci set firewall.dns_stack_hijack6.target='DNAT'
			uci set firewall.dns_stack_hijack6.family='ipv6'
		fi
	fi
	if [ "$BLOCK_DOT" = 1 ]; then
		uci set firewall.dns_stack_block_dot=rule
		uci set firewall.dns_stack_block_dot.name='dns-stack: block DoT'
		uci set firewall.dns_stack_block_dot.src='lan'
		uci set firewall.dns_stack_block_dot.dest='wan'
		uci set firewall.dns_stack_block_dot.proto='tcp udp'
		uci set firewall.dns_stack_block_dot.dest_port='853'
		uci set firewall.dns_stack_block_dot.target='REJECT'
	fi
	uci commit firewall
	/etc/init.d/firewall reload >/dev/null 2>&1
}

# ---------------------------------------------------------------- 规则列表
update_china_list() {
	local tmpd f m url got all n
	tmpd=$(mktemp -d /tmp/dns-stack.XXXXXX)
	all=$tmpd/all
	: > "$all"
	for f in $CHINA_LIST_FILES; do
		got=0
		for m in $CHINA_LIST_MIRRORS; do
			# shellcheck disable=SC2059
			url=$(printf "$m" "$f")
			if fetch "$url" "$tmpd/$f" && grep -q '^server=/' "$tmpd/$f"; then
				got=1; break
			fi
		done
		if [ $got = 1 ]; then
			sed -n 's#^server=/\([^/]*\)/.*#\1#p' "$tmpd/$f" >> "$all"
		else
			warn "下载 $f 失败（所有镜像都不可用）"
		fi
	done
	n=$(sort -u "$all" | tee "$tmpd/china" | wc -l)
	if [ "$n" -lt 10000 ]; then
		rm -rf "$tmpd"
		if [ -s "$CHINA_SET" ]; then warn "中国域名表只拿到 $n 条，保留旧表"; return 1; fi
		warn "中国域名表下载失败：国内域名会走国外 DNS（能用但 CDN 可能不是最近节点），稍后执行 dns-stack update-lists"
		mkdir -p "${CHINA_SET%/*}"; : > "$CHINA_SET"
		return 1
	fi
	mkdir -p "${CHINA_SET%/*}"
	if cmp -s "$tmpd/china" "$CHINA_SET"; then
		rm -rf "$tmpd"; ok "中国域名表无变化（$n 条）"; return 2
	fi
	mv "$tmpd/china" "$CHINA_SET"
	rm -rf "$tmpd"
	ok "中国域名表已更新：$n 条"
	return 0
}

update_antiad_smartdns() {
	local tmp n
	tmp=$(mktemp /tmp/dns-stack.XXXXXX)
	if fetch "$ANTIAD_SMARTDNS_URL" "$tmp"; then
		n=$(grep -c '^address /' "$tmp")
		if [ "$n" -gt 1000 ]; then
			if cmp -s "$tmp" "$ANTIAD_SMARTDNS"; then rm -f "$tmp"; return 2; fi
			mv "$tmp" "$ANTIAD_SMARTDNS"
			ok "anti-AD（SmartDNS 格式）已更新：$n 条"
			return 0
		fi
	fi
	rm -f "$tmp"
	warn "anti-AD 下载失败，保留旧规则"
	[ -f "$ANTIAD_SMARTDNS" ] || : > "$ANTIAD_SMARTDNS"
	return 1
}

cmd_update_lists() {
	local changed=0
	uses_smartdns || { info "当前模式不使用 SmartDNS，无需更新域名表（AdGuardHome 规则由它自己每 24 小时更新）"; return 0; }
	update_china_list; [ $? = 0 ] && changed=1
	if [ "$MODE" = smartdns ] && [ "$ADBLOCK" = 1 ]; then
		update_antiad_smartdns; [ $? = 0 ] && changed=1
	fi
	if [ $changed = 1 ] && [ -f "$STATE/installed" ]; then
		info "重启 SmartDNS 以加载新规则"
		/etc/init.d/smartdns restart >/dev/null 2>&1
	fi
	return 0
}

# ---------------------------------------------------------------- SmartDNS
gen_smartdns_custom() {
	local s ip host d
	mkdir -p "$SMARTDNS_DIR"
	[ -f "$USER_SMARTDNS" ] || cat > "$USER_SMARTDNS" <<'EOF'
# 在这里写你自己的 SmartDNS 规则，dns-stack apply 不会覆盖本文件。例如：
# address /nas.home/192.168.1.10          # 自定义解析
# nameserver /example.com/china            # 强制走国内组
# address /ads.example.com/#               # 屏蔽域名
EOF
	{
		echo "# 由 dns-stack $VERSION 生成，请勿手改。自定义规则写到 $USER_SMARTDNS"
		[ -f /etc/ssl/certs/ca-certificates.crt ] && echo "ca-file /etc/ssl/certs/ca-certificates.crt"
		echo "speed-check-mode $SMARTDNS_SPEED_CHECK"
		echo "prefetch-domain yes"
		echo "serve-expired yes"
		echo "serve-expired-ttl 259200"
		echo "serve-expired-reply-ttl 3"
		echo "cache-persist yes"
		echo "cache-file /tmp/smartdns.cache"
		echo "log-level warn"
		[ "$IPV6" = 1 ] || echo "force-AAAA-SOA yes"
		echo
		echo "# ---- 国内组：只用于中国域名"
		for s in $CN_DNS; do echo "server $s -group china -exclude-default-group"; done
		for s in $CN_DOH; do echo "server-https $s -group china -exclude-default-group"; done
		echo
		echo "# ---- 默认组：其余所有域名"
		if [ -n "$FOREIGN_PROXY_DNS" ]; then
			for s in $FOREIGN_PROXY_DNS; do echo "server $s"; done
		else
			for s in $FOREIGN_DOT; do
				ip=${s%%#*}; host=${s#*#}
				if [ "$host" = "$s" ]; then echo "server-tls $ip"; else echo "server-tls $ip -host-name $host"; fi
			done
			for s in $FOREIGN_DOH; do echo "server-https $s"; done
		fi
		echo
		echo "# ---- 分流规则"
		echo "domain-set -name china -file $CHINA_SET"
		echo "nameserver /domain-set:china/china"
		for d in $CN_EXTRA_DOMAINS; do echo "nameserver /$d/china"; done
		if [ "$MODE" = smartdns ] && [ "$ADBLOCK" = 1 ]; then
			echo
			echo "# ---- 去广告（anti-AD）"
			echo "conf-file $ANTIAD_SMARTDNS"
		fi
		echo
		echo "conf-file $USER_SMARTDNS"
	} > "$SMARTDNS_CUSTOM.tmp"
	mv "$SMARTDNS_CUSTOM.tmp" "$SMARTDNS_CUSTOM"
}

setup_smartdns() {
	local S='smartdns.@smartdns[0]'
	info "配置 SmartDNS（端口 $SMARTDNS_PORT）"
	[ -f /etc/config/smartdns ] || : > /etc/config/smartdns
	if [ ! -f "$STATE/smartdns.config.orig" ]; then
		cp /etc/config/smartdns "$STATE/smartdns.config.orig"
		[ -f "$SMARTDNS_CUSTOM" ] && cp "$SMARTDNS_CUSTOM" "$STATE/smartdns.custom.orig"
	fi
	uci -q get $S >/dev/null || uci add smartdns smartdns >/dev/null
	uci set $S.enabled='1'
	uci set $S.server_name='dns-stack'
	uci set $S.port="$SMARTDNS_PORT"
	uci set $S.tcp_server='1'
	uci set $S.ipv6_server='1'
	uci set $S.dualstack_ip_selection='1'
	uci set $S.prefetch_domain='1'
	uci set $S.serve_expired='1'
	uci set $S.cache_size="$SMARTDNS_CACHE"
	uci set $S.speed_check_mode="$SMARTDNS_SPEED_CHECK"
	uci set $S.auto_set_dnsmasq='0'       # 不让 SmartDNS 自己改 dnsmasq，由本脚本统一管理
	uci set $S.seconddns_enabled='0'
	uci set $S.coredump='0'
	if [ "$IPV6" = 1 ]; then uci set $S.force_aaaa_soa='0'; else uci set $S.force_aaaa_soa='1'; fi
	# 上游全部写在 custom.conf 里，清掉 UCI 里的 server 段避免重复
	while uci -q delete smartdns.@server[0]; do :; done
	uci commit smartdns

	[ -f "$CHINA_SET" ] || { mkdir -p "${CHINA_SET%/*}"; : > "$CHINA_SET"; }
	[ "$MODE" = smartdns ] && [ "$ADBLOCK" = 1 ] && [ ! -f "$ANTIAD_SMARTDNS" ] && : > "$ANTIAD_SMARTDNS"
	gen_smartdns_custom

	grep -q 'custom.conf' /etc/init.d/smartdns 2>/dev/null || \
		warn "这个版本的 smartdns 启动脚本好像不读取 $SMARTDNS_CUSTOM，分流规则可能不生效（dns-stack status 检查）"

	/etc/init.d/smartdns enable
	/etc/init.d/smartdns restart >/dev/null 2>&1
	if wait_dns 127.0.0.1 "$SMARTDNS_PORT" 20; then
		ok "SmartDNS 工作正常"
	else
		err "SmartDNS 在 $SMARTDNS_PORT 端口无应答，日志：logread -e smartdns"
		return 1
	fi
}

# ---------------------------------------------------------------- AdGuardHome
agh_section() {
	uci -q show adguardhome 2>/dev/null | sed -n 's/^adguardhome\.\([^.=]*\)=adguardhome$/\1/p' | head -n1
}

agh_conf_path() {
	local sec p
	sec=$(agh_section)
	[ -n "$sec" ] && p=$(uci -q get adguardhome.$sec.config_file)
	if [ -z "$p" ]; then
		for p in /etc/adguardhome/adguardhome.yaml /etc/adguardhome.yaml; do [ -f "$p" ] && break; done
	fi
	echo "$p"
}

agh_url() { echo "http://127.0.0.1:$AGH_WEB_PORT$1"; }

agh_api() { # agh_api 方法 路径 [JSON]
	if [ -n "$3" ]; then
		curl -fsS -m 60 -X "$1" -u "$AGH_USER:$AGH_PASS" -H 'Content-Type: application/json' --data "$3" "$(agh_url "$2")" >/dev/null 2>/tmp/dns-stack.agh.err
	else
		curl -fsS -m 60 -X "$1" -u "$AGH_USER:$AGH_PASS" "$(agh_url "$2")" >/dev/null 2>/tmp/dns-stack.agh.err
	fi
}

agh_wait() { # agh_wait 路径 秒数 [auth]
	local i=0
	while [ $i -lt "$2" ]; do
		if [ -n "$3" ]; then agh_api GET "$1" && return 0
		else curl -fsS -m 5 "$(agh_url "$1")" >/dev/null 2>&1 && return 0; fi
		sleep 2; i=$((i + 2))
	done
	return 1
}

json_arr() { # json_arr a b c → ["a","b","c"]
	local out= x
	for x in "$@"; do out="$out${out:+,}\"$x\""; done
	echo "[$out]"
}

# 修改已有 AdGuardHome 配置中的 DNS 监听地址/端口（API 改不了这两项）
agh_patch_yaml() {
	local cfg=$1 bind=$2 port=$3 wp
	awk -v bind="$bind" -v port="$port" '
		/^[^ #]/ { insec = ($0 ~ /^dns:/) ; inbind = 0 }
		insec && /^  bind_hosts:/ { print; print "    - " bind; inbind = 1; next }
		insec && inbind && /^    - / { next }
		insec && /^  [a-z_]+:/ { inbind = 0 }
		insec && /^  port: [0-9]+/ { print "  port: " port; next }
		{ print }
	' "$cfg" > "$cfg.tmp" && mv "$cfg.tmp" "$cfg"
	# 读出实际网页端口
	wp=$(sed -n '/^http:/,/^[^ ]/ s/^  address: .*:\([0-9][0-9]*\)$/\1/p' "$cfg" | head -n1)
	[ -z "$wp" ] && wp=$(sed -n 's/^bind_port: *\([0-9][0-9]*\).*/\1/p' "$cfg" | head -n1)
	[ -n "$wp" ] && AGH_WEB_PORT=$wp
}

setup_adguard() {
	local sec cfg bind port json ups= fb lp f name url cache opt
	if [ "$FRONT" = dnsmasq ]; then bind=127.0.0.1; else bind=0.0.0.0; fi
	port=$(agh_dns_port_eff)
	info "配置 AdGuardHome（DNS $bind:$port，网页 :$AGH_WEB_PORT）"

	sec=$(agh_section)
	[ -n "$sec" ] && uci set adguardhome.$sec.enabled='1' && uci commit adguardhome
	cfg=$(agh_conf_path)
	[ -n "$cfg" ] || cfg=/etc/adguardhome.yaml

	if [ "$RESET_AGH" = 1 ] && [ -f "$cfg" ]; then
		mv "$cfg" "$cfg.bak.$(date +%Y%m%d%H%M%S)"
		warn "旧的 AdGuardHome 配置已备份为 $cfg.bak.*"
	fi
	[ -n "$AGH_PASS" ] || AGH_PASS=$(tr -dc 'A-Za-z0-9' </dev/urandom 2>/dev/null | head -c 16)

	/etc/init.d/adguardhome enable
	if [ ! -f "$cfg" ]; then
		mkdir -p "${cfg%/*}"
		/etc/init.d/adguardhome restart >/dev/null 2>&1
		agh_wait /control/install/get_addresses 40 || { err "AdGuardHome 初始化向导没有启动（logread -e AdGuardHome）"; return 1; }
		json="{\"web\":{\"ip\":\"0.0.0.0\",\"port\":$AGH_WEB_PORT},\"dns\":{\"ip\":\"$bind\",\"port\":$port},\"username\":\"$AGH_USER\",\"password\":\"$AGH_PASS\"}"
		if ! curl -fsS -m 30 -X POST -H 'Content-Type: application/json' --data "$json" \
			"$(agh_url /control/install/configure)" >/dev/null 2>/tmp/dns-stack.agh.err; then
			err "AdGuardHome 初始化失败：$(cat /tmp/dns-stack.agh.err)"
			return 1
		fi
		sleep 3
	else
		/etc/init.d/adguardhome stop >/dev/null 2>&1
		agh_patch_yaml "$cfg" "$bind" "$port"
		/etc/init.d/adguardhome start >/dev/null 2>&1
	fi
	save_conf   # 保存凭据和实际网页端口
	if ! agh_wait /control/status 40 auth; then
		err "无法登录 AdGuardHome API（端口 $AGH_WEB_PORT）。已有配置时请用 --agh-user/--agh-pass 给出账号，或加 --reset-adguard 重建"
		return 1
	fi

	# 上游
	if uses_smartdns; then
		ups="\"127.0.0.1:$SMARTDNS_PORT\""
	else
		for f in $CN_DOH; do ups="$ups${ups:+,}\"$f\""; done
	fi
	[ "$FRONT" = adguard ] && ups="$ups,\"[/$(lan_domain)/]127.0.0.1:$DNSMASQ_ALT_PORT\""
	json="{\"upstream_dns\":[$ups],\"bootstrap_dns\":$(json_arr $CN_DNS),\"upstream_mode\":\"parallel\",\"ratelimit\":0}"
	agh_api POST /control/dns_config "$json" || { err "设置 AdGuardHome 上游失败：$(cat /tmp/dns-stack.agh.err)"; return 1; }

	# 以下为可选项，旧版本不认识也不影响
	fb=$(json_arr $FALLBACK_DNS)
	agh_api POST /control/dns_config "{\"fallback_dns\":$fb}" || true
	if uses_smartdns; then cache='"cache_size":1048576,"cache_optimistic":false'
	else cache='"cache_size":4194304,"cache_optimistic":true'; fi
	agh_api POST /control/dns_config "{\"cache_enabled\":true,$cache}" || agh_api POST /control/dns_config "{$cache}" || true
	# dnsmasq 在前时用 NXDOMAIN 拦截，避免 dnsmasq 的 rebind 保护对 0.0.0.0 刷日志
	[ "$FRONT" = dnsmasq ] && { agh_api POST /control/dns_config '{"blocking_mode":"nxdomain"}' || true; }
	if [ "$FRONT" = adguard ]; then
		lp="\"127.0.0.1:$DNSMASQ_ALT_PORT\""
		agh_api POST /control/dns_config "{\"local_ptr_upstreams\":[$lp],\"use_private_ptr_resolvers\":true,\"resolve_clients\":true}" || true
	fi
	if [ "$IPV6" = 1 ]; then opt=false; else opt=true; fi
	agh_api POST /control/dns_config "{\"aaaa_disabled\":$opt}" || true

	# 过滤规则
	if [ "$ADBLOCK" = 1 ]; then
		for f in $AGH_FILTERS; do
			name=${f%%|*}; url=${f#*|}
			agh_api POST /control/filtering/add_url "{\"name\":\"$name\",\"url\":\"$url\",\"whitelist\":false}" || true
		done
		agh_api POST /control/filtering/config '{"enabled":true,"interval":24}' || true
		agh_api POST /control/filtering/refresh '{"whitelist":false}' || true
	else
		agh_api POST /control/filtering/config '{"enabled":false,"interval":24}' || true
	fi
	# 工作目录在内存里：查询日志只留 1 天，统计 7 天
	agh_api PUT /control/querylog/config/update '{"enabled":true,"interval":86400000,"anonymize_client_ip":false,"ignored":[]}' \
		|| agh_api POST /control/querylog_config '{"enabled":true,"interval":1,"anonymize_client_ip":false}' || true
	agh_api PUT /control/stats/config/update '{"enabled":true,"interval":604800000,"ignored":[]}' \
		|| agh_api POST /control/stats_config '{"interval":7}' || true

	if wait_dns 127.0.0.1 "$port" 20; then
		ok "AdGuardHome 工作正常"
	else
		err "AdGuardHome 在 $port 端口无应答"
		return 1
	fi
}

# ---------------------------------------------------------------- 定时任务
cron_apply() {
	touch "$CRONTAB"
	sed -i '/dns-stack/d' "$CRONTAB"
	if uses_smartdns; then
		echo "17 4 * * * $SELF_BIN update-lists -q >/dev/null 2>&1 # dns-stack" >> "$CRONTAB"
	fi
	if [ "$WATCHDOG" = 1 ]; then
		echo "*/2 * * * * $SELF_BIN watchdog >/dev/null 2>&1 # dns-stack" >> "$CRONTAB"
	fi
	/etc/init.d/cron enable >/dev/null 2>&1
	/etc/init.d/cron restart >/dev/null 2>&1
}

cron_remove() {
	[ -f "$CRONTAB" ] && sed -i '/dns-stack/d' "$CRONTAB"
	/etc/init.d/cron restart >/dev/null 2>&1
}

# ---------------------------------------------------------------- 冲突检测
check_conflicts() {
	local p
	for p in openclash passwall passwall2 shadowsocksr mosdns chinadns-ng dnsproxy https-dns-proxy stubby unbound; do
		if [ -x /etc/init.d/$p ] && /etc/init.d/$p enabled 2>/dev/null; then
			warn "检测到已启用的 $p，它可能也在接管 DNS。建议：国外解析用 --proxy-dns 指向它的 DNS 端口，并关闭它的 DNS 劫持"
		fi
	done
	if [ -x /etc/init.d/adguardhome ] && [ "$MODE" = smartdns ] && /etc/init.d/adguardhome enabled 2>/dev/null; then
		warn "AdGuardHome 已启用但当前模式不用它，安装后会停用"
	fi
}

# ---------------------------------------------------------------- 回滚 / 应急
rollback() {
	warn "回滚 dnsmasq 和防火墙设置..."
	restore_dnsmasq_orig
	remove_firewall
	/etc/init.d/firewall reload >/dev/null 2>&1
	if [ "$FRONT" = adguard ] && [ -x /etc/init.d/adguardhome ]; then /etc/init.d/adguardhome stop >/dev/null 2>&1; fi
	/etc/init.d/dnsmasq restart >/dev/null 2>&1
}

enter_failover() {
	warn "进入应急模式：dnsmasq 直接使用 $FALLBACK_DNS"
	if [ "$FRONT" = adguard ] && [ -x /etc/init.d/adguardhome ]; then /etc/init.d/adguardhome stop >/dev/null 2>&1; fi
	apply_dnsmasq_failover
	/etc/init.d/dnsmasq restart >/dev/null 2>&1
	date +%s > "$FAILOVER_FLAG"
}

leave_failover() {
	info "退出应急模式，恢复完整 DNS 链路"
	apply_dnsmasq_normal
	/etc/init.d/dnsmasq restart >/dev/null 2>&1
	uses_smartdns && /etc/init.d/smartdns restart >/dev/null 2>&1
	uses_agh && /etc/init.d/adguardhome restart >/dev/null 2>&1
	if wait_dns 127.0.0.1 53 30; then
		rm -f "$FAILOVER_FLAG" "$FAILCOUNT_FILE"
		ok "已恢复正常模式"
		return 0
	fi
	warn "恢复失败，仍保持应急模式"
	enter_failover
	return 1
}

# ---------------------------------------------------------------- 子命令
install_self() {
	local src=$0
	case "$src" in */*) ;; *) src=$(command -v "$src" 2>/dev/null) ;; esac
	if [ -f "$src" ] && [ "$src" != "$SELF_BIN" ] && grep -q '^# dns-stack — OpenWrt' "$src" 2>/dev/null; then
		cp "$src" "$SELF_BIN" && chmod 755 "$SELF_BIN"
	fi
}

cmd_install() {
	local free
	[ "$(id -u)" = 0 ] || die "请用 root 运行"
	[ -f /etc/openwrt_release ] || die "只支持 OpenWrt"
	validate_conf
	detect_pm
	mkdir -p "$BASE" "$STATE"
	. /etc/openwrt_release
	info "dns-stack $VERSION 安装：$DISTRIB_DESCRIPTION，$PM，模式 $MODE，前端 $FRONT"
	check_conflicts
	install_self

	pkg_update || die "更新软件源失败，请检查路由器能否上网"
	pkg_install ca-bundle || pkg_install ca-certificates || warn "ca-bundle 安装失败，DoT/DoH 证书校验可能出错"
	pkg_install curl || die "curl 安装失败"
	pkg_install drill || pkg_install bind-dig || true   # 可选：带端口和耗时的查询工具

	if uses_agh; then
		free=$(free_kb)
		if ! pkg_installed adguardhome && [ -n "$free" ] && [ "$free" -lt "$MIN_FREE_KB_AGH" ] && [ "$FORCE" != 1 ]; then
			if [ "$MODE" = full ] && [ "$FRONT" = dnsmasq ]; then
				warn "overlay 剩余 ${free}KB，不够装 AdGuardHome（需要约 ${MIN_FREE_KB_AGH}KB），改用 smartdns 模式（--force 可强装）"
				MODE=smartdns
			else
				die "overlay 剩余 ${free}KB，不够装 AdGuardHome（--force 可强装，或改用 --mode smartdns）"
			fi
		fi
	fi
	if uses_agh && ! pkg_install adguardhome; then
		tail -n 5 /tmp/dns-stack.pm.log >&2
		if [ "$MODE" = full ] && [ "$FRONT" = dnsmasq ]; then
			warn "adguardhome 安装失败，改用 smartdns 模式"; MODE=smartdns
		else
			die "adguardhome 安装失败"
		fi
	fi
	if uses_smartdns; then
		pkg_install smartdns || { tail -n 5 /tmp/dns-stack.pm.log >&2; die "smartdns 安装失败（软件源里可能没有这个架构的包）"; }
		if [ "$LUCI" = 1 ] && pkg_installed luci-base; then
			pkg_install luci-app-smartdns && { pkg_install luci-i18n-smartdns-zh-cn || true; } || true
		fi
	fi

	save_dnsmasq_orig
	cp /etc/config/firewall "$STATE/firewall.orig" 2>/dev/null
	[ -f "$STATE/firewall.orig.keep" ] || cp /etc/config/firewall "$STATE/firewall.orig.keep" 2>/dev/null
	save_conf

	if uses_smartdns; then
		info "下载规则列表..."
		cmd_update_lists
		setup_smartdns || { rollback; die "SmartDNS 配置失败，已回滚"; }
	elif [ -x /etc/init.d/smartdns ]; then
		/etc/init.d/smartdns stop >/dev/null 2>&1; /etc/init.d/smartdns disable >/dev/null 2>&1
	fi

	if uses_agh; then
		if [ "$FRONT" = adguard ]; then
			apply_dnsmasq_normal          # dnsmasq 先让出 53
			/etc/init.d/dnsmasq restart >/dev/null 2>&1
		fi
		setup_adguard || { rollback; die "AdGuardHome 配置失败，已回滚"; }
	elif [ -x /etc/init.d/adguardhome ]; then
		/etc/init.d/adguardhome stop >/dev/null 2>&1; /etc/init.d/adguardhome disable >/dev/null 2>&1
	fi

	if [ "$FRONT" = dnsmasq ]; then
		apply_dnsmasq_normal
		/etc/init.d/dnsmasq restart >/dev/null 2>&1
	fi
	apply_firewall
	rm -f "$FAILOVER_FLAG" "$FAILCOUNT_FILE"
	touch "$STATE/installed"
	cron_apply
	save_conf

	info "验证整条链路..."
	if wait_dns 127.0.0.1 53 30; then
		ok "国内域名解析正常"
	else
		err "通过 53 端口解析失败，切换到应急模式保证能上网。排查：dns-stack status"
		enter_failover
		exit 1
	fi
	if dns_q 127.0.0.1 53 "$FOREIGN_TEST_DOMAIN"; then
		ok "国外域名解析正常"
	else
		warn "$FOREIGN_TEST_DOMAIN 解析失败：国外 DoT/DoH 可能被干扰，可用 --proxy-dns 指向代理插件的 DNS"
	fi
	print_summary
}

print_summary() {
	local ip
	ip=$(lan_ip)
	echo
	printf "${C_G}==== 安装完成 ====${C_0}\n"
	case "$MODE-$FRONT" in
		full-dnsmasq)  echo "链路：客户端 → dnsmasq:53 → AdGuardHome:$AGH_DNS_PORT → SmartDNS:$SMARTDNS_PORT → 上游" ;;
		full-adguard)  echo "链路：客户端 → AdGuardHome:53 → SmartDNS:$SMARTDNS_PORT → 上游（本地主机名 → dnsmasq:$DNSMASQ_ALT_PORT）" ;;
		smartdns-*)    echo "链路：客户端 → dnsmasq:53 → SmartDNS:$SMARTDNS_PORT → 上游" ;;
		adguard-dnsmasq) echo "链路：客户端 → dnsmasq:53 → AdGuardHome:$AGH_DNS_PORT → 国内 DoH" ;;
		adguard-adguard) echo "链路：客户端 → AdGuardHome:53 → 国内 DoH（本地主机名 → dnsmasq:$DNSMASQ_ALT_PORT）" ;;
	esac
	if uses_agh; then
		echo "AdGuardHome：http://$ip:$AGH_WEB_PORT  用户名 $AGH_USER  密码 $AGH_PASS"
		echo "            （凭据保存在 $CRED）"
	fi
	[ "$HIJACK_DNS" = 1 ] && echo "已劫持局域网 53 端口查询到路由器"
	[ "$BLOCK_DOT" = 1 ] && echo "已拦截局域网 853（DoT）出站"
	[ "$WATCHDOG" = 1 ] && echo "看门狗每 2 分钟检查一次，故障时自动切到 $FALLBACK_DNS"
	echo "常用命令：dns-stack status | dns-stack test | dns-stack update-lists | dns-stack uninstall"
}

cmd_apply() {
	[ -f "$STATE/installed" ] || die "还没有安装，先执行 dns-stack install"
	validate_conf
	detect_pm
	if uses_agh && ! pkg_installed adguardhome; then die "当前模式需要 adguardhome，请重新执行 dns-stack install"; fi
	if uses_smartdns && ! pkg_installed smartdns; then die "当前模式需要 smartdns，请重新执行 dns-stack install"; fi
	save_conf
	if uses_smartdns; then setup_smartdns || { rollback; die "SmartDNS 配置失败，已回滚"; }; fi
	if uses_agh; then
		[ "$FRONT" = adguard ] && { apply_dnsmasq_normal; /etc/init.d/dnsmasq restart >/dev/null 2>&1; }
		setup_adguard || { rollback; die "AdGuardHome 配置失败，已回滚"; }
	fi
	[ "$FRONT" = dnsmasq ] && { apply_dnsmasq_normal; /etc/init.d/dnsmasq restart >/dev/null 2>&1; }
	apply_firewall
	cron_apply
	rm -f "$FAILOVER_FLAG" "$FAILCOUNT_FILE"
	if wait_dns 127.0.0.1 53 30; then ok "配置已应用"; else enter_failover; die "应用后解析失败，已进入应急模式"; fi
}

cmd_uninstall() {
	local p
	[ "$(id -u)" = 0 ] || die "请用 root 运行"
	detect_pm
	info "卸载 dns-stack ..."
	cron_remove
	remove_firewall
	/etc/init.d/firewall reload >/dev/null 2>&1
	if [ -x /etc/init.d/adguardhome ]; then /etc/init.d/adguardhome stop >/dev/null 2>&1; /etc/init.d/adguardhome disable >/dev/null 2>&1; fi
	if [ -x /etc/init.d/smartdns ]; then /etc/init.d/smartdns stop >/dev/null 2>&1; /etc/init.d/smartdns disable >/dev/null 2>&1; fi
	restore_dnsmasq_orig
	/etc/init.d/dnsmasq restart >/dev/null 2>&1
	[ -f "$STATE/smartdns.config.orig" ] && cp "$STATE/smartdns.config.orig" /etc/config/smartdns
	if [ -f "$STATE/smartdns.custom.orig" ]; then cp "$STATE/smartdns.custom.orig" "$SMARTDNS_CUSTOM"
	else rm -f "$SMARTDNS_CUSTOM"; fi
	rm -f "$FAILOVER_FLAG" "$FAILCOUNT_FILE" "$STATE/installed"
	if [ "$PURGE" = 1 ]; then
		if [ -f "$STATE/pkgs" ]; then
			# 倒序删除，先删依赖方
			for p in $(sed '1!G;h;$!d' "$STATE/pkgs"); do
				case "$p" in curl|ca-bundle|ca-certificates) continue ;; esac
				info "删除 $p"; pkg_remove "$p"
			done
		fi
		rm -rf "$BASE" "$CHINA_SET" "$ANTIAD_SMARTDNS" "$SELF_BIN"
		ok "已彻底卸载（AdGuardHome 的旧配置文件如需清理请手动删除）"
	else
		ok "已卸载并恢复原 DNS 设置（软件包和 $BASE 保留，加 --purge 一并删除）"
	fi
}

svc_state() {
	if [ ! -x /etc/init.d/$1 ]; then echo "未安装"
	elif /etc/init.d/$1 running >/dev/null 2>&1; then echo "运行中"
	elif pgrep -f "$2" >/dev/null 2>&1; then echo "运行中"
	else echo "已停止"; fi
}

show_q() { # show_q 标签 服务器 端口 域名
	local r
	if r=$(dns_q_time "$2" "$3" "$4"); then
		printf "  %-34s ${C_G}OK${C_0} %s\n" "$1 $4" "$r"
	else
		printf "  %-34s ${C_R}失败${C_0}\n" "$1 $4"
	fi
}

cmd_status() {
	local d
	echo "dns-stack $VERSION  模式=$MODE  前端=$FRONT  IPv6=$IPV6  劫持=$HIJACK_DNS  拦截DoT=$BLOCK_DOT"
	[ -f "$STATE/installed" ] || echo "（尚未安装）"
	if [ -f "$FAILOVER_FLAG" ]; then
		printf "${C_Y}当前处于应急模式（%s 起），dnsmasq 直连 %s${C_0}\n" "$(date -d @"$(cat $FAILOVER_FLAG)" 2>/dev/null || cat $FAILOVER_FLAG)" "$FALLBACK_DNS"
	fi
	echo "服务："
	echo "  dnsmasq      $(svc_state dnsmasq dnsmasq)"
	uses_smartdns && echo "  smartdns     $(svc_state smartdns smartdns)"
	uses_agh && echo "  AdGuardHome  $(svc_state adguardhome AdGuardHome)"
	echo "dnsmasq 上游：$(uci -q get $DNSMASQ.server)  端口：$(uci -q get $DNSMASQ.port || echo 53)"
	if have netstat; then
		echo "监听端口："
		netstat -lnup 2>/dev/null | awk 'NR>2 && /dnsmasq|smartdns|AdGuard/ {printf "  %-24s %s\n", $4, $NF}' | sort -u
	fi
	[ -s "$CHINA_SET" ] && echo "中国域名表：$(wc -l < "$CHINA_SET") 条（$(date -r "$CHINA_SET" '+%F %T' 2>/dev/null)）"
	echo "解析测试："
	for d in $TEST_DOMAINS $FOREIGN_TEST_DOMAIN; do show_q "路由器 :53" 127.0.0.1 53 "$d"; done
	if uses_agh && [ "$FRONT" = dnsmasq ]; then show_q "AdGuardHome :$AGH_DNS_PORT" 127.0.0.1 "$AGH_DNS_PORT" "$FOREIGN_TEST_DOMAIN"; fi
	if uses_smartdns; then
		show_q "SmartDNS :$SMARTDNS_PORT" 127.0.0.1 "$SMARTDNS_PORT" "${TEST_DOMAINS%% *}"
		show_q "SmartDNS :$SMARTDNS_PORT" 127.0.0.1 "$SMARTDNS_PORT" "$FOREIGN_TEST_DOMAIN"
	fi
	if [ "$FRONT" = adguard ]; then show_q "dnsmasq :$DNSMASQ_ALT_PORT" 127.0.0.1 "$DNSMASQ_ALT_PORT" "${TEST_DOMAINS%% *}"; fi
	uses_agh && echo "AdGuardHome 网页：http://$(lan_ip):$AGH_WEB_PORT"
	return 0
}

cmd_test() {
	local d s
	echo "== 各层解析 =="
	cmd_status | sed -n '/^解析测试/,$p'
	if uses_agh && [ "$ADBLOCK" = 1 ]; then
		echo "== 去广告 =="
		for d in doubleclick.net ad.doubleclick.net; do
			if dns_q 127.0.0.1 53 "$d"; then printf "  %-30s ${C_Y}未拦截${C_0}\n" "$d"; else printf "  %-30s ${C_G}已拦截${C_0}\n" "$d"; fi
		done
	fi
	echo "== 国内上游直连 =="
	for s in $CN_DNS; do show_q "$s" "$s" 53 "${TEST_DOMAINS%% *}"; done
	echo "== 分流检查（国内域名应返回国内 IP）=="
	if have drill; then
		drill -p 53 "${TEST_DOMAINS%% *}" @127.0.0.1 2>/dev/null | awk '/IN[ \t]+A[ \t]/ {print "  " $1 " -> " $NF}' | head -n 3
	else
		nslookup "${TEST_DOMAINS%% *}" 127.0.0.1 2>/dev/null | sed -n 's/^Address: /  -> /p' | head -n 3
	fi
}

cmd_watchdog() {
	local n
	[ -f "$STATE/installed" ] || exit 0
	[ "$WATCHDOG" = 1 ] || exit 0
	mkdir "$LOCK_DIR" 2>/dev/null || {
		# 锁超过 10 分钟视为残留
		[ -n "$(find "$LOCK_DIR" -maxdepth 0 -mmin +10 2>/dev/null)" ] && rmdir "$LOCK_DIR"
		exit 0
	}
	trap 'rmdir "$LOCK_DIR" 2>/dev/null' EXIT INT TERM
	QUIET=1

	if [ -f "$FAILOVER_FLAG" ]; then
		# 应急模式：后端恢复且应急已持续 5 分钟以上才尝试切回，避免来回抖动
		[ -n "$(find "$FAILOVER_FLAG" -mmin +5 2>/dev/null)" ] || exit 0
		if uses_smartdns && ! dns_q_any 127.0.0.1 "$SMARTDNS_PORT"; then
			/etc/init.d/smartdns restart >/dev/null 2>&1
			date +%s > "$FAILOVER_FLAG"
			exit 0
		fi
		if uses_agh && [ "$FRONT" = dnsmasq ] && ! dns_q_any 127.0.0.1 "$AGH_DNS_PORT"; then
			/etc/init.d/adguardhome restart >/dev/null 2>&1
			date +%s > "$FAILOVER_FLAG"
			exit 0
		fi
		leave_failover
		exit 0
	fi

	if dns_q_any 127.0.0.1 53; then
		rm -f "$FAILCOUNT_FILE"
		exit 0
	fi
	n=$(( $(cat "$FAILCOUNT_FILE" 2>/dev/null || echo 0) + 1 ))
	echo $n > "$FAILCOUNT_FILE"
	log "watchdog: 第 $n 次解析失败"
	# 外网本身不通就不折腾
	local s up=0
	for s in $FALLBACK_DNS; do dns_q_any "$s" 53 && { up=1; break; }; done
	[ $up = 1 ] || { log "watchdog: 应急 DNS 也不通，可能是外网断了，暂不处理"; exit 0; }

	if [ $n -eq 2 ]; then
		warn "watchdog: 重启 DNS 服务"
		uses_smartdns && /etc/init.d/smartdns restart >/dev/null 2>&1
		uses_agh && /etc/init.d/adguardhome restart >/dev/null 2>&1
		/etc/init.d/dnsmasq restart >/dev/null 2>&1
	elif [ $n -ge 3 ]; then
		enter_failover
		rm -f "$FAILCOUNT_FILE"
	fi
}

usage() {
	cat <<EOF
dns-stack $VERSION — OpenWrt 一键 DNS 系统（dnsmasq + AdGuardHome + SmartDNS）

用法：dns-stack <命令> [选项]

命令：
  install        安装并配置（可重复执行，会保留已有设置）
  apply          修改 $CONF 后重新生成配置
  status         查看各服务状态并逐层测试解析
  test           更完整的测试（去广告、上游直连、分流）
  update-lists   更新中国域名表 / anti-AD（每天 04:17 自动执行）
  watchdog       健康检查（每 2 分钟自动执行）
  failover       手动切到应急模式（dnsmasq 直连公共 DNS）
  restore        手动退出应急模式
  uninstall      卸载并恢复原 DNS 设置（--purge 连软件包一起删）

install / apply 选项：
  --mode full|smartdns|adguard   默认 full（AdGuardHome + SmartDNS）
  --front dnsmasq|adguard        谁监听 53。adguard 可在面板里看到每台设备，默认 dnsmasq
  --proxy-dns IP:端口            国外域名交给代理插件的 DNS（如 OpenClash 127.0.0.1:7874）
  --agh-user 名字 --agh-pass 密码   AdGuardHome 账号（默认 admin + 随机密码）
  --agh-web-port 端口            AdGuardHome 网页端口，默认 3000
  --smartdns-port 端口           默认 6053
  --no-hijack                    不劫持局域网 53 端口
  --block-dot                    拦截局域网 853 出站（让手机“私人 DNS”回落到路由器）
  --no-adblock  --no-ipv6  --no-watchdog  --no-luci
  --reset-adguard                丢弃已有 AdGuardHome 配置重新初始化
  --force                        空间不足也强制安装 AdGuardHome
EOF
}

# ---------------------------------------------------------------- 入口
main() {
	local cmd=${1:-help}
	[ $# -gt 0 ] && shift
	load_conf
	case "$cmd" in
		install)      parse_args "$@"; cmd_install ;;
		apply)        parse_args "$@"; cmd_apply ;;
		uninstall)    parse_args "$@"; cmd_uninstall ;;
		status)       cmd_status ;;
		test)         cmd_test ;;
		update-lists) parse_args "$@"; cmd_update_lists ;;
		watchdog)     cmd_watchdog ;;
		failover)     [ -f "$STATE/installed" ] || die "还没有安装"; enter_failover ;;
		restore)      [ -f "$STATE/installed" ] || die "还没有安装"; leave_failover ;;
		version|-v|--version) echo "$VERSION" ;;
		help|-h|--help) usage ;;
		*) usage; exit 1 ;;
	esac
}

main "$@"
