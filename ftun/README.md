# ftun：给跨境线路用的 FEC 纠错 + 多线路聚合隧道

适合"国内软路由 ↔ 越南 VPS"这类**丢包高、抖动大**的长距离线路。

```
国内软路由                                                         越南 VPS
LAN ─► mwr 分流 ─► wg-ftun (WireGuard 加密/三层组网)                wg-ftun ─► NAT ─► 互联网
                       │ UDP                                           ▲ UDP
                  ftun client ══ 电信 (eth1) ══╗                  ftun server
                   FEC 编码      联通 (ppp0) ══╬══ UDP 4500 ══►   FEC 解码 / 去重
                   多线路分发    移动 (eth3) ══╝                  回程同样 FEC + 多线路
```

- **WireGuard** 负责加密和三层组网，成熟可靠，ftun 不重新实现加密。
- **ftun** 是 WireGuard 下面的传输层：
  - **FEC 前向纠错**：每 k 个包额外发 m 个 Reed-Solomon 冗余包。只要一组里丢的包不超过 m 个，接收端直接还原，不用等重传，延迟稳定。数据包到达后立即转发，不额外攒包；只有冗余包需要等一组凑满，最多等 4ms。
  - **多线路**：同时使用软路由的多条宽带。
    - `balance`：按权重轮流分配到各条线路，叠加带宽。
    - `redundant`：每个包所有线路都发一份，接收端去重。单条线路断掉或大量丢包都不影响，最稳但最费流量。
  - **自动跟随**：FEC 参数和多线路模式只需要在客户端设置，服务端自动跟随，两个方向一致。
  - **每条线路实时探测**：每 500ms 测一次延迟和丢包。线路断了自动不用，恢复后自动加回。
  - **防伪造**：每个包带 HMAC-SHA256 校验，防止伪造包劫持回程路径或被利用做反射攻击。
- **BBR 与参数调优**：部署脚本在两端开启 BBR + fq，加大 UDP/TCP 缓冲区，并对 TCP 的 MSS 做钳制，避免分片。

## 实测（开发环境模拟）

两条模拟线路，每条线路每个方向随机丢包 10%，3000 个 1200 字节的包，速率 1000 个/秒，统计往返回显成功率：

| 方式 | 往返成功率 |
|---|---|
| 直连 UDP，单线，无纠错 | 80.9% |
| ftun balance，无 FEC | 79.9% |
| ftun balance + FEC 10,4 | 98.9% |
| ftun balance + FEC 10,8 | 99.9% |
| ftun redundant，无 FEC | 97.7% |
| **ftun redundant + FEC 10,3** | **100%** |

- **CPU 开销**：FEC 编码、校验、解码合计约 300 MB/s，单核 2.3GHz。
- **模拟的局限**：开发环境的内核不支持 netem，所以只模拟了丢包，没有模拟延迟。真实跨境线路的带宽和延迟请部署后实测。

## 部署

需要两台 Debian/Ubuntu，amd64 或 arm64。`release/` 里有预编译的静态二进制文件。

**1. 越南 VPS**（并在云厂商安全组放行 UDP 4500）：
```bash
git clone -b claude/kind-euler-13zvb9 https://github.com/chenwei19900524-sudo/prlminer.git
cd prlminer/ftun && sudo ./scripts/ftun-setup.sh server
```
最后会打印一行带令牌的 `client` 命令。

**2. 国内软路由**（建议先装好 `softrouter/` 里的 mwr）：
```bash
cd prlminer/ftun && sudo ./scripts/ftun-setup.sh client <令牌> --mode balance --fec 10,3
```
- **自动识别线路**：装了 mwr 时，脚本用 `mwr paths` 自动拿到每条宽带。ftun 的包始终走各自线路的网关，不受 mwr 故障切换影响。
- **手动指定线路**：`--paths "ct:dev=eth1 cu:dev=ppp0"`。

**3. 把隧道作为一条 WAN 加入 mwr**，然后执行 `mwr apply`：
```yaml
wans:
  - {name: vn, interface: wg-ftun, gateway: none, probe: 10.99.0.1}
policies:
  - {name: via-vn, src: [192.168.1.50], wan: vn}
```

## 服务端装在 OpenWrt 路由器上

```sh
# 在路由器上（SSH 登录后）
wget -O /tmp/ftun-openwrt.sh https://raw.githubusercontent.com/chenwei19900524-sudo/prlminer/claude/kind-euler-13zvb9/ftun/scripts/ftun-openwrt.sh
sh /tmp/ftun-openwrt.sh server                 # 公网 IP 自动取 WAN 口；光猫拨号/内网时加 --public-ip 公网IP或DDNS域名
```
- 自动识别架构（x86_64 / aarch64 / armv7 / armv5 / mips / mipsel / i386），下载对应的 `release/ftun-linux-*`，约 7MB，需要闪存剩余 9MB 以上。
- 用 uci 建 `wgftun` 接口、`ftun` 防火墙区域（转发并 NAT 到 wan），放行 wan 口 UDP 4500，procd 管理 `ftun` 服务（开机自启、崩溃重启）。
- 路由器下载不了 GitHub 时：在电脑上下载对应的二进制文件，scp 到路由器 `/tmp/ftun`，再执行 `sh ftun-openwrt.sh server --bin /tmp/ftun`。
- 打印的令牌在 Ubuntu 客户端上照常使用：`sudo ./scripts/ftun-setup.sh client '令牌'`。

## 手机（Hiddify）直连越南

Hiddify 不支持 ftun 协议。手机在外面用流量时，可以在越南 VPS 上另装一个 Hysteria2（基于 QUIC，适合丢包高的长距离线路），用 Hiddify 扫码导入：

```bash
sudo ./scripts/phone-setup.sh install              # 默认 UDP 8443，自签名证书
sudo ./scripts/phone-setup.sh install --domain vn.example.com --email you@example.com   # 有域名时用正式证书，更安全
sudo ./scripts/phone-setup.sh show                 # 再次显示二维码
```

在家连 Wi-Fi 时不需要这个：直接用 mwr 的 `src_mac`/`src` 策略让手机走 `vn` 线路，还能用上 FEC 和多线路。

## 参数怎么选

| 线路情况 | 建议 |
|---|---|
| 丢包 < 2%，主要想叠加带宽 | `--mode balance --fec 10,2` |
| 丢包 3–10%（跨境常见） | `--mode balance --fec 10,4` |
| 游戏、语音、远程桌面，要求稳定 | `--mode redundant --fec 10,3` |
| 带宽很贵 | `--fec 0,0`，只用多线路 |

冗余开销 = m/k，例如 10,4 多用 40% 流量；`redundant` 模式再乘以线路条数。

## 日常运维

```bash
ftun status                    # 每条线路的延迟、丢包、流量，以及 FEC 恢复了多少包
journalctl -u ftun-client -f   # 软路由端日志（VPS 端是 ftun-server）
sudo ./scripts/ftun-setup.sh uninstall
```

状态接口：客户端 `http://127.0.0.1:7071`，服务端 `http://127.0.0.1:7070`，返回 JSON。

## 已知限制

- **TCP 拥塞控制**：BBR 只作用于两端机器自己收发的 TCP 连接。内网设备经隧道 NAT 出去的 TCP，拥塞控制仍由内网设备决定；FEC 的作用是让它几乎看不到丢包。
- **多线路叠加的上限**：`balance` 模式下，如果各线路延迟差距很大，包到达顺序会被打乱，WireGuard 会照常接收，但内网 TCP 的速度会受影响。线路延迟接近时效果最好；某条线路明显差时，可以降低它的 `weight`。
- **IPv6**：只支持 IPv4 承载（隧道内部能跑什么取决于 WireGuard 配置，默认 IPv4）。
- **测试覆盖**：WireGuard 叠加 ftun 的完整链路测试（`tests/e2e_wg.sh`）在开发环境无法运行，请在真实机器上验证。

## 测试

```bash
go test ./...                                                     # 单元测试 + FEC 丢包恢复测试
go test ./internal/fec -bench Pipeline                           # 性能
sudo unshare -rnm --fork tests/e2e_loss.sh release/ftun-linux-amd64   # 双线丢包模拟（不需要 WireGuard）
```
