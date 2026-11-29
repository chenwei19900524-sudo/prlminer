# mwr：多 WAN 策略分流软路由 + 多 VPS 集中管理

适用于 Debian 12 / Ubuntu 22.04+ 的 x86 软路由。只用一个 YAML 配置文件加命令行，不需要 Web 界面。

- **多 WAN 分流**：按源 IP、MAC、目标 IP/网段、IP 列表文件、域名、协议和端口，把流量指定到某条线路。
- **故障切换**：给线路配置 `probe` 探测地址后，每 20 秒检查一次。线路断了，它的流量自动切到第一条正常线路，默认线路优先；恢复后自动切回。
- **入站回程正确**：从哪条 WAN 进来的连接（端口转发、SSH 等），回包就从哪条 WAN 出去。
- **多 VPS 集中管理**：通过 SSH 并发查看状态、批量执行命令、分发文件，测量每条 WAN 到每台 VPS 的延迟。分流策略可以用 `vps:名称` 或 `vps:tag:标签` 直接引用 VPS。

## 原理

```
LAN 新连接 ─► nftables(prerouting) 按策略从上到下匹配 ─► 给连接打标记(ct mark = 线路的表号)
                                                         │
ip rule: fwmark 101 → 路由表 101 (default via 电信网关)   ◄─┘
         fwmark 102 → 路由表 102 (default dev ppp0)
         (pref 9000: main suppress_prefixlength 0 —— 内网/直连路由永远优先)
```

- 标记打在连接（conntrack）上，同一个连接的所有包都走同一条线路，不会乱序或断流。
- 域名分流靠 dnsmasq 的 `nftset=`：内网设备解析域名时，dnsmasq 把解析出的 IP 写进对应的 nft 集合。
- 每个 WAN 都有一张独立的探测路由表（`1000+表号`），探测流量始终走自己的网关。这样线路切走以后，仍能正确判断它是否已经恢复。

## 安装

```bash
cd softrouter
sudo ./install.sh
sudo nano /etc/mwr/config.yaml      # 按实际网卡修改，参考 config.example.yaml
mwr check                           # 校验配置
sudo mwr apply --dry-run            # 预览将要执行的命令
sudo systemctl enable --now mwr mwr-refresh.timer
mwr status
```

前提：LAN 网桥、DHCP 服务、PPPoE 拨号等基础网络已经用系统工具（systemd-networkd、ifupdown、pppd 等）配好。mwr 只负责多线路分流和故障切换，不接管网卡配置。

## 命令

| 命令 | 作用 |
|---|---|
| `mwr check` | 校验配置并列出 WAN 和策略 |
| `mwr render` | 打印生成的 nftables / ip rule / dnsmasq 配置，不会执行 |
| `mwr apply [-n]` | 应用配置（`-n` 只打印命令） |
| `mwr refresh` | 重新探测网关和线路健康状态并更新路由，由定时器每 20 秒调用 |
| `mwr status` | 查看线路状态、延迟和各策略的命中次数 |
| `mwr down` | 撤销所有规则，恢复系统默认路由 |
| `mwr paths` | 输出每条 WAN 的 ftun `-path` 参数（隧道多线路用，见 `../ftun`） |
| `mwr vps list` | 列出 VPS |
| `mwr vps status [all\|名称\|tag:x]` | 并发查看在线状态、负载、内存、磁盘、流量和系统版本 |
| `mwr vps exec <目标> -- <命令>` | 批量执行命令，例如 `mwr vps exec tag:jp -- apt-get -y upgrade` |
| `mwr vps push <目标> <本地> <远程>` | 批量复制文件或目录 |
| `mwr vps probe [目标]` | 测量每条 WAN 到每台 VPS 的延迟，并给出最佳线路 |
| `mwr vps ssh <名称>` | 登录某台 VPS |

目标可以组合，用逗号分隔，例如 `hk1,tag:jp`。

## VPS 免密登录

mwr 只支持 SSH 密钥登录，不会保存密码。在软路由上执行：

```bash
ssh-keygen -t ed25519            # 已有密钥可跳过
ssh-copy-id root@<VPS地址>       # 每台 VPS 执行一次
```

## 注意事项

- 目前只处理 IPv4。IPv6 流量不受影响，继续走系统默认路由。
- 分流只作用于 `lan.interfaces` 进来的转发流量。软路由本机发出的连接走系统默认路由。
- 域名分流需要 dnsmasq ≥ 2.87（Debian 12 自带 2.89），而且内网设备的 DNS 必须指向本机的 dnsmasq。
- `mwr apply` 会清零策略计数，并清空域名集合（随后自动重启 dnsmasq 重新收集）。
- 防火墙过滤规则（禁止外网访问等）请继续用你自己的 nftables 配置。mwr 只使用自己的 `inet mwr` 表，不会改动其他表。

## 测试

```bash
python3 tests/test_mwr.py                         # 单元测试，不需要 root
sudo unshare -rnm --fork tests/e2e_netns.sh       # 在隔离的网络命名空间里模拟 双ISP + 内网客户端 做端到端测试
```
