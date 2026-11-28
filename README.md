# prlminer：给 RTX 3090 用的 Pearl（PRL）挖矿软件，0 抽水

- **0 抽水**：程序里没有开发费，也不会把算力切去任何别人的地址。所有 share 都提交到你配置的钱包。代码全部开源，可以自己审查。
- **3090 专用内核**：Ampere（sm_86）int8 Tensor Core（`mma.sync.m16n8k32`）的 GEMM，jackpot（XOR/旋转 transcript + BLAKE3）直接融合在寄存器里算，结果矩阵 C 不写回显存。
- **share 一定合法**：每个 share 都先用官方的 `pearl_mining` 验证器（Pearl 官方仓库的 Rust 代码）校验通过才提交。
- **支持 Ubuntu 和 HiveOS**，支持多卡。

## 原理简述

pearlhash（Pearl 的 PoUW）的工作流程是：

1. 矿工自己选 int7 矩阵 A、B，对它们做 BLAKE3 承诺，由承诺推导出低秩噪声。
2. 计算 (A+E_A)(B+E_B)。每累加 128 的 K，就把输出小块（tile）的 XOR 折叠进一个 16 字的 transcript。
3. 对 transcript 做 keyed BLAKE3，结果 ≤ 目标值就是一个 share。

本程序的做法：

- 每轮只修改 Bᵀ 第 0 个 1KB chunk 里的 nonce，BLAKE3 树只需要增量更新 17 次压缩，噪声随之完全刷新。
- GPU 依次运行三个核：噪声生成 → 加噪 → GEMM+jackpot。
- 每个线程正好拥有一个 8×16 的 jackpot tile，它的形状就是 m16n8k32 累加器在 64×64 warp tile 里的布局。因此 XOR 不需要 shuffle，也不需要访问共享内存。

## 安装链接

- HiveOS Installation URL：`https://raw.githubusercontent.com/chenwei19900524-sudo/prlminer/main/release/prlminer-0.1.0.tar.gz`
- Ubuntu 一键安装：
  ```bash
  git clone https://github.com/chenwei19900524-sudo/prlminer.git && cd prlminer && sudo ./install.sh
  ```

## 安装（Ubuntu 20.04/22.04/24.04）

需要预先装好 NVIDIA 驱动，磁盘留出约 6GB 可用空间。

```bash
sudo ./install.sh                # 矿池挖矿
sudo ./install.sh --with-gateway # 额外安装官方 pearl-gateway，用于自建节点 solo
```

安装脚本会依次完成：
1. 安装 CUDA 编译器。只装 nvcc，不动驱动；驱动 ≥525 装 12.6，更旧的驱动装 11.8。
2. 安装 uv 和 Python 3.12。
3. 安装 Rust。
4. 拉取官方 Pearl 源码，固定在 commit `adbfbba`。
5. 编译官方 `pearl_mining`。
6. 编译 GPU 引擎。
7. 运行自检（`--selftest`）：在 GPU 上跑完整一轮，把噪声、加噪矩阵、全部 1024 个 jackpot 哈希、share 计数逐一和 CPU 参考实现对比。

装完后按下面的步骤使用：

```bash
sudo nano /etc/prlminer.conf     # 填 WALLET 和 POOL
prlminer --bench 60              # 测算力，不需要矿池
prlminer                         # 前台挖矿
sudo systemctl enable --now prlminer   # 后台运行并开机自启
journalctl -u prlminer -f              # 看日志
```

## HiveOS

1. 安装包在仓库的 release/ 目录：`https://raw.githubusercontent.com/chenwei19900524-sudo/prlminer/main/release/prlminer-0.1.0.tar.gz`。（自己改了代码的话，可以用 `hiveos/make-package.sh` 重新打包。）
2. **建议先手动安装一次**，避免首次启动安装时间太长（10–20 分钟），被 Hive 的看门狗中途重启：
   ```bash
   cd /hive/miners/custom && wget https://raw.githubusercontent.com/chenwei19900524-sudo/prlminer/main/release/prlminer-0.1.0.tar.gz && tar xzf prlminer-0.1.0.tar.gz && bash prlminer/pkg/install.sh
   ```
3. 在 Flight Sheet 里按下面填写，然后应用：
   - Coin 选 PRL，Miner 选 **Custom**
   - Installation URL：`https://raw.githubusercontent.com/chenwei19900524-sudo/prlminer/main/release/prlminer-0.1.0.tar.gz`
   - Hash algorithm：`pearlhash`
   - Wallet and worker template：`%WAL%.%WORKER_NAME%`
   - Pool URL：`stratum+tcp://prl.suprnova.cc:3373`
   - Pass：`x`
   - Extra config arguments：可选，例如 `POWER_LIMIT=300 CORE_LOCK=1500,1800`。不填就沿用 Hive 面板里的超频设置。

算力、温度、风扇、接受/拒绝数都会显示在 Hive 面板上。面板单位是 kH/s，1 TH/s 等于 1e9 kH/s。

## 矿池

本程序使用 Pearl Stratum 方言（规范见 https://prl.suprnova.cc/stratum-spec.html），share 以 plain proof 形式提交，ZK 证明由矿池生成。

- **Suprnova**：协议完全按照它公开的规范实现。
- **LuckyPool**：使用同一种方言。
- **Kryptex / HeroMiners**：很可能兼容（SRBMiner 用同一套命令行连这些池），但我没有实测确认。

如果连接后日志里出现 `share rejected (23 ...)`，或者一直没有 share，请换一个池试试。

**solo 挖矿**：用 `--with-gateway` 安装，自己运行 pearld 和官方 `pearl-gateway start`，然后在配置文件里把 `GATEWAY` 设为 `uds:/tmp/pearlgw.sock`，`POOL` 留空。

## 调优（3090）

算法主要吃 Tensor Core，所以核心频率和功耗影响最大，显存频率影响很小。

1. 先用默认值跑：功耗 300W，核心锁频 1500–1800MHz。
2. 用 `prlminer --bench 60` 记录 TH/s。
3. 功耗上下各调 20W、频率上限上下各调 100MHz，比较每瓦算力。

还有几点：
- 如果出现报错或者自检失败，先把频率上限降到 1700。
- 编译时如果看到 `WARNING: GEMM kernel spills registers`，说明寄存器溢出，算力会明显偏低，请把编译日志 `native/build/ptxas.log` 反馈回来。
- 参数 `--m/--n/--k` 用来调整每轮矩阵的大小。默认 16384×16384×8192，大约占 0.5GB 显存，加噪开销约 2%。

**算力单位**：显示的 TH/s 是每秒 int8 乘加次数（MAC/s），也就是共识里难度缩放所用的工作量单位。3090 在 1.7GHz 时的理论峰值约 142 T MAC/s。

## 项目结构

```
native/engine.cu     GPU 引擎（CUDA，sm_86/sm_80）
native/core.h        协议逻辑（种子派生、BLAKE3 树、噪声、jackpot 的 CPU 参考实现）
native/layout.h      内核的 fragment/swizzle/tile 索引（内核和模拟器共用同一份）
native/pb3.h         BLAKE3 压缩函数（host+device）
prlminer/            Python 主程序：矿池/网关通信、proof 构造与官方验证、统计
hiveos/              HiveOS 自定义矿工包
native/tests/        无 GPU 也能运行的测试（make -C native test）
```

## 已做的验证与已知限制

在没有 GPU 的环境里已经验证过（`make -C native test`）：

- BLAKE3 实现与官方 BLAKE3 C 库逐字节一致，覆盖单块哈希、keyed 树和增量更新。
- 种子派生通过官方 `seed.rs` 里的共识固定向量测试（V2 和 V3 都测了）。
- 噪声、加噪矩阵、tile 分区、jackpot 哈希，与官方 Rust 参考矿工 `mine.rs` 的逐行 Python 移植结果一致。
- 按 PTX 规范实现了 `ldmatrix` 和 `mma.m16n8k32` 的 CPU 模拟器，用它把内核真实的索引代码跑完了 1024 个 tile，transcript 全部正确。共享内存访问没有 bank conflict。
- 设备代码可以通过 clang 的 NVPTX 后端编译。
- 用假矿池和假引擎跑过端到端测试：登录、切换任务、提交、接受/拒绝统计都正常。

**还没在真卡上运行过。** 首次安装时会自动运行 `--selftest`，在 GPU 上完整复核一遍。具体算力要用 `--bench` 实测。

另外要注意：Pearl 官方已经合入了 FP8（证书 V4）硬分叉的代码，但主网还没定激活高度。一旦启用，int8 挖法会失效，而 3090 没有 FP8 Tensor Core。到时需要关注官方公告。
