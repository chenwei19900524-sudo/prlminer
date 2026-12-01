# minerops：24 小时无人值守 AI 矿机智能运维

部署在现有监控服务器上的后台服务（systemd）。它复用现有的 HiveOS API 令牌、F2Pool API、SSH 密钥和 Tailscale 网络，自动接管授权矿场里的全部矿机：

1. **巡查**：HiveOS 每 60 秒一次（令牌桶限流，遇到 429 会自动退避）；F2Pool 每 10 分钟一次；SSH 只读深度检查每 5 分钟一次，有故障的矿机改为每 2 分钟一次（nvidia-smi、Xid、矿工日志、外网/DNS、驱动）。
2. **诊断**：本地规则引擎处理常规故障，并区分单卡、整机、网络、矿池和批量故障；复杂故障交给 Codex 分析（可选）。
3. **修复**：按处理阶梯逐级执行，每一步执行后都会验证。改动前自动备份，失败后自动回滚。
4. **记录**：故障知识库记录每类故障用过的处理方法及成功率；每日报告汇总普通故障；严重或无法修复的故障立即通知。

Codex 没装、退出登录或额度用完时，巡查和规则修复照常运行，不依赖任何交互会话。

## 安装

```bash
git clone https://github.com/chenwei19900524-sudo/prlminer.git
cd prlminer/minerops
sudo ./deploy/install.sh --inject-ui /path/to/现有监控/index.html   # --inject-ui 可选：把 AI 运维小窗加入现有页面
```

安装脚本会自动完成以下步骤：

- 在常见位置查找现有监控的 `.env`（含 `HIVE_TOKEN` / `F2POOL_API_SECRET` 等），只记录文件路径，不复制密钥。
- 检测 Tailscale 地址，让面板同时监听在 Tailscale 上。
- 生成管理令牌。
- 安装 systemd 服务（开机自启、`Restart=always`、看门狗 180 秒）和每 5 分钟一次的健康检查定时器。
- 执行一次**只读检测**（`minerops discover`），以只读观察模式启动。

配置文件：`/etc/minerops/minerops.conf`（模板见 `deploy/minerops.conf.example`）。需要补填的通常只有通知通道（Telegram / Server酱 / 企业微信 / 钉钉 / 飞书 / Webhook）和 F2Pool 账户名。填好后运行 `minerops test-notify` 测试。

## 分阶段放开（自动执行）

| 阶段 | 行为 | 晋级条件 |
|---|---|---|
| observe | 只读：只巡查、诊断，只记录“计划动作”，不执行（严重过热保护除外） | 运行满 1 小时且巡查正常 |
| canary | 自动选 2 台健康的小矿机（也可在 `canary_rigs` 中指定），对每台做一次“重启矿工”验证，并检查算力和份额能否恢复 | 验证全部通过，阶段满 12 小时，且没有出现修复后算力下降 |
| stage25 / stage50 | 25% / 50% 的矿机自动修复 | 阶段满 12 小时，且没有出现修复后算力下降 |
| full | 全部矿机 | — |

任何一个阶段不达标都会停在原阶段，并通知你。也可以手动切换：`minerops mode canary --canary rig01,rig02`，或在面板上切换。

## 处理阶梯（每步都会验证：算力恢复到基准 90% 以上、故障消失、份额正常提交）

| 故障 | 类型 | 阶梯 |
|---|---|---|
| 掉卡 / 单卡无算力 | 单卡 | 重启矿工 → 重启矿机 → 屏蔽该卡（其余卡继续跑）→ 通知人工 |
| 单卡算力偏低 / Xid 13·31·43 | 单卡 | 恢复稳定超频 → 重启矿工 → 通知 |
| 温度过高 | 单卡 | 提高风扇 → 降低功耗（两次）→ 通知 |
| 持续严重过热 | 单卡 | 安全降载（最低功耗、风扇 100%）→ 停止矿工并锁定，不会自动重新启动 → 立即通知 |
| 风扇故障 | 硬件 | 降低功耗 + 立即通知 |
| 矿工崩溃 / CUDA 报错 / 整机算力低 | 整机 | 重启矿工 → 恢复超频 → 重启矿机 → 通知 |
| nvidia-smi 异常 | 驱动 | 重启矿机 → 通知 |
| Hive 离线但 SSH 可达 | 网络 | 修复 Hive 代理和 DNS 缓存 → 重启矿机 → 通知 |
| 离线且 SSH 不通 | 硬件/断电 | 立即通知 |
| 份额停止提交 | 网络 | 重启矿工 → 修复网络 → 通知；多台同时出现时按矿池故障处理，不重启 |
| 拒绝率过高 | 整机 | 恢复超频 → 降低核心频率 → 重启矿工 → 通知 |
| 批量掉线 / 矿池故障 | 全场 | 只通知；全场暂停重启类操作 |

知识库：某类故障在某型号上的某个处理方法，如果试了 5 次以上、成功率低于 10%，以后直接跳过这一步。阶梯走完后先请 Codex 分析一次：Codex 只能从白名单动作中选择，并且仍要经过安全检查；之后再通知人工。

## 安全规则（代码层面强制执行）

- HiveOS 客户端只有四种写操作：重启矿工、停止矿工、启动矿工、重启矿机。代码里没有修改钱包、飞行表、抽水比例，也没有删除矿机或刷 BIOS 的接口。
- 每条 SSH 命令执行前都要经过黑名单检查。黑名单拦截 wallet、flight、pool、fee、nvflash、bios、tailscale up/down、sshd、authorized_keys、iptables、ip route、netplan、rm -rf、curl/wget、apt 安装等。
- 自动调参只会降低功耗或频率、提高风扇转速，并限制在各型号的安全范围内（RTX 5080 / 5060 Ti / 3090 / CMP 50HX 等，见 `gpuprofiles.py`）；唯一的例外是恢复历史稳定配置。调参前会做快照，验证时如果算力下降就自动回滚。
- 单台机器 30 分钟内最多自动重启 2 次（重启矿工、重启矿机、屏蔽显卡都计入），超过就通知人工。
- 全场同时处于重启/验证中的矿机不超过 2 台，且不超过全场的 15%；两次整机重启至少间隔 120 秒；批量故障期间禁止重启。
- 一台矿机最多屏蔽一半显卡，最后一张卡不会被屏蔽。
- 紧急停止开启后，所有自动操作立即停止，过热保护也会停；巡查和告警继续。关闭 AI 开关时，严重过热保护仍然生效（可通过 `thermal_protection_always` 配置）。

屏蔽显卡的实现：在矿机上写入 `/hive-config/minerops-exclude-gpus`，然后重启矿工。prlminer 0.1.3 起会读取这个文件并跳过对应的卡。其他矿工会把这张卡降到最低功耗和最低频率，并通知你在 Hive 中排除它。

## 面板

地址：`http://127.0.0.1:8787/`，或 Tailscale 地址的 8787 端口。查看不需要登录；所有修改操作（开关、切换阶段、紧急停止、解除屏蔽）都需要管理令牌。

面板包含：AI 运维开关、紧急停止按钮、全场健康评分、自动修复成功率、故障处理进度（阶梯中每一步的状态）、自动修复记录（修复前后的算力、温度、功耗对比）、故障显卡清单、历史故障、知识库和事件日志。

现有页面加一行 `<script src="http://<地址>:8787/embed.js"></script>`，就会出现浮动小窗（AI 开关、紧急停止、健康评分、成功率、故障显卡数）。

![incidents](docs/dashboard-incidents.png)
![actions](docs/dashboard-actions.png)
![rigs](docs/dashboard-rigs.png)

## 常用命令

```bash
minerops status                 # 概况 + 未解决故障
minerops discover               # 只读检测（随时可跑）
minerops estop on|off           # 紧急停止
minerops ai on|off              # AI 自动运维开关
minerops report [--send]        # 日报
minerops unmask <rig_key> <gpu> # 换卡后解除屏蔽
minerops release-hold <rig_key> # 检查散热后解除停机保护
journalctl -u minerops -f       # 日志；另有 /var/log/minerops/minerops.log（10MB×10 轮转）
```

数据库：`/var/lib/minerops/minerops.db`，每天自动备份到 `backups/`，保留 14 份。日报保存在 `reports/`。

## 测试

```bash
cd minerops/tests && python3 -m unittest test_engine test_http_e2e
```

一共 32 个测试，跑在模拟矿场上（HiveOS / F2Pool 的 HTTP 模拟、SSH 模拟、故障注入）。覆盖范围包括：

- 发现新矿机、建立基准
- 单卡故障逐级处理到屏蔽，其余显卡继续运行
- 30 分钟内最多重启 2 次
- 批量掉线、矿池故障时零重启
- 过热降载和停机锁定
- 紧急停止 / AI 开关 / 只读阶段 / 灰度范围的权限控制
- 并发限流
- 命令黑名单
- 回滚
- Codex 建议的执行、额度耗尽和非法动作
- 自动晋级与晋级暂停
- HiveOS 限流与分页
- Web 接口鉴权
- 真实服务进程的端到端运行
