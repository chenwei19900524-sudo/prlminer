# dns-stack：OpenWrt 一键 DNS 系统

一个脚本，在 OpenWrt 上搭好一整套 DNS：**广告过滤、国内外分流、测速选最快 IP、加密上游、防 DNS 绕过，以及故障时自动切到应急 DNS**。

```
                 ┌──────────── 路由器 ─────────────────────────────────────────────┐
 手机/电脑 ──53──►│ dnsmasq :53 ──► AdGuardHome :5553 ──► SmartDNS :6053 ──┬──► 国内组：223.5.5.5 / 119.29.29.29 / 阿里·腾讯 DoH
 (被劫持的 53     │  DHCP、本地主机名   去广告、统计、       分流、测速、       │       （只解析中国域名表里的域名、.cn、NTP）
  也会回到这里)   │                     查询日志             缓存、过期缓存     └──► 默认组：Cloudflare / Google / Quad9 的 DoT + DoH
                 │                                                                      （或 --proxy-dns 指定的代理 DNS）
                 │ 看门狗（每 2 分钟）：链路不通 → 重启服务 → 仍不通 → dnsmasq 直连 223.5.5.5，恢复后自动切回
                 └─────────────────────────────────────────────────────────────────┘
```

| 组件 | 作用 |
|---|---|
| **dnsmasq** | OpenWrt 自带。继续负责 DHCP 和 `xxx.lan` 本地主机名，关掉自己的缓存，只做转发 |
| **AdGuardHome** | 广告/跟踪过滤（AdGuard DNS filter + anti-AD），网页面板看统计和查询日志 |
| **SmartDNS** | 用 [dnsmasq-china-list](https://github.com/felixonmars/dnsmasq-china-list)（约 11 万个域名）分流：国内域名问国内 DNS，拿到就近的 CDN；其余走加密 DNS，不会被污染。对返回的 IP 测速，选最快的；预取热门域名；过期缓存先返回，体感接近 0 ms |
| **防火墙** | 把局域网所有发往 53 端口的查询（包括设备写死的 8.8.8.8）劫持回路由器；可选拦截 853（DoT），让安卓“私人 DNS”回落到路由器 |
| **看门狗** | 每 2 分钟检查一次，DNS 挂了也不会断网 |
| **定时更新** | 每天 04:17 更新中国域名表 |

## 安装

要求 OpenWrt 21.02 及以上（opkg），或 25.x（apk）；路由器能上网。

```sh
# 在路由器上执行（SSH 登录后）
wget -O /tmp/dns-stack.sh https://raw.githubusercontent.com/chenwei19900524-sudo/prlminer/main/openwrt-dns/dns-stack.sh
sh /tmp/dns-stack.sh install
```

装完会打印 AdGuardHome 的地址、用户名和随机密码（也保存在 `/etc/dns-stack/credentials`），脚本本身装到 `/usr/bin/dns-stack`。

### 选择方案

| 命令 | 适合 |
|---|---|
| `dns-stack install` | **推荐**。完整三层，dnsmasq 在最前面，最稳 |
| `dns-stack install --front adguard` | AdGuardHome 直接监听 53，**面板里能看到每台设备各自的查询**；dnsmasq 退到 54 端口只管本地主机名 |
| `dns-stack install --mode smartdns` | 闪存小（< 30MB 剩余）的设备。只装 SmartDNS，去广告用 SmartDNS 格式的 anti-AD |
| `dns-stack install --mode adguard` | 不要分流，只要去广告。上游用阿里/腾讯 DoH |
| `dns-stack install --proxy-dns 127.0.0.1:7874` | 已经装了 OpenClash / PassWall 等代理：国外域名交给代理的 DNS 端口解析 |

剩余空间不够装 AdGuardHome 时，脚本会自动降级到 `smartdns` 模式。

其他选项：

```
--block-dot        拦截局域网 853 出站
--no-hijack        不劫持 53 端口
--no-ipv6          不返回 AAAA 记录（IPv6 线路不好时用）
--no-adblock       关闭去广告
--no-watchdog      关闭看门狗
--agh-user / --agh-pass     指定 AdGuardHome 账号（密码至少 8 位）
--reset-adguard    丢弃已有的 AdGuardHome 配置，重新初始化
--force            空间不足也强制装 AdGuardHome
```

`install` 可以重复执行，比如从默认方案换成 `--front adguard`，直接再跑一次即可。

## 日常使用

```sh
dns-stack status        # 服务状态 + 逐层解析测试（dnsmasq / AdGuardHome / SmartDNS 分别测）
dns-stack test          # 再加上去广告、上游直连、分流结果检查
dns-stack update-lists  # 立即更新中国域名表
dns-stack failover      # 手动切到应急模式（dnsmasq 直连 223.5.5.5）
dns-stack restore       # 手动恢复完整链路
dns-stack uninstall     # 卸载并恢复原来的 DNS 设置
dns-stack uninstall --purge   # 连软件包和配置一起删
```

### 改配置

配置文件在 `/etc/dns-stack/dns-stack.conf`（安装时生成）。改完执行 `dns-stack apply`。常改的项：

```sh
CN_DNS='223.5.5.5 223.6.6.6 119.29.29.29'          # 可以加上运营商 DNS，国内 CDN 更准
FOREIGN_DOT='1.1.1.1#cloudflare-dns.com 8.8.8.8#dns.google'
FOREIGN_DOH='https://1.1.1.1/dns-query'
FOREIGN_PROXY_DNS='127.0.0.1:7874'                  # 设置后国外组只用它
FALLBACK_DNS='223.5.5.5 119.29.29.29'               # 应急模式用的 DNS
AGH_FILTERS='名称|URL 名称|URL'                      # AdGuardHome 过滤规则
```

自己的 SmartDNS 规则写到 `/etc/dns-stack/smartdns-user.conf`（`apply` 不会覆盖它）：

```
address /nas.home/192.168.1.10      # 自定义解析
nameserver /example.com/china       # 强制走国内 DNS
address /ads.example.com/#          # 屏蔽
```

AdGuardHome 的规则、白名单、客户端设置直接在网页面板里改，`apply` 只会覆盖上游、缓存和限速这几项。

## 设计细节

- **开机鸡生蛋问题**：路由器刚开机时时钟不准，DoT/DoH 的证书校验会失败。所以 NTP 域名（`pool.ntp.org`、`ntp.aliyun.com` 等）固定走国内组的明文 UDP，系统时间同步后加密 DNS 才开始工作。
- **上游都写 IP**：DoT/DoH 都用 IP 形式（`https://223.5.5.5/dns-query`），不需要再先解析一次上游域名。
- **限速**：dnsmasq 在前时，AdGuardHome 看到的所有请求都来自 127.0.0.1，默认每客户端 20 qps 的限速会误伤，所以设成 0。
- **拦截方式**：dnsmasq 在前时，AdGuardHome 拦截返回 NXDOMAIN 而不是 0.0.0.0，避免 dnsmasq 的 DNS 重绑定保护刷屏日志。
- **省闪存**：AdGuardHome 的工作目录在内存里，查询日志只留 1 天、统计 7 天；SmartDNS 缓存文件放 `/tmp`；域名表只在内容变化时才写闪存。
- **安全回滚**：任何一步失败都会把 dnsmasq 和防火墙恢复原样；最后的整链验证不通过时，直接进入应急模式，保证能上网。
- **卸载是精确还原**：只恢复安装前 dnsmasq 的 `server / noresolv / cachesize / port / localuse`，只删除本脚本加的防火墙规则（名字都以 `dns_stack_` 开头），不会覆盖你之后改的其他设置。

## 常见问题

**国外网站解析失败（`dns-stack status` 里 google 一行失败）**
国内网络对 1.1.1.1 / 8.8.8.8 的 853/443 端口偶尔有干扰。可以：
1. 有代理的话用 `--proxy-dns`；
2. 或在配置里换别的 DoT/DoH，然后 `dns-stack apply`。

**和 OpenClash / PassWall 一起用**
关掉代理插件自己的“DNS 劫持/接管 dnsmasq”功能，再用 `--proxy-dns 127.0.0.1:<它的 DNS 端口>` 安装。这样去广告和国内分流由本套系统负责，国外解析交给代理。

**某个网站被误拦截**
在 AdGuardHome 面板的“查询日志”里找到它，点“放行”。

**看日志**
```sh
logread -e dns-stack     # 本脚本和看门狗的日志
logread -e smartdns
logread -e AdGuardHome
```

**安卓手机设置了“私人 DNS”之后不走路由器**
用 `--block-dot` 安装，853 被拦截后手机会自动回落到路由器 DNS。

## 文件位置

| 路径 | 内容 |
|---|---|
| `/usr/bin/dns-stack` | 脚本本体 |
| `/etc/dns-stack/dns-stack.conf` | 配置 |
| `/etc/dns-stack/credentials` | AdGuardHome 账号（权限 600） |
| `/etc/dns-stack/smartdns-user.conf` | 你的自定义 SmartDNS 规则 |
| `/etc/dns-stack/state/` | 安装前的原始设置备份、本脚本装过的软件包清单 |
| `/etc/smartdns/custom.conf` | 生成的 SmartDNS 配置 |
| `/etc/smartdns/domain-set/china.conf` | 中国域名表 |
