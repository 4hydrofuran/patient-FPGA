# KV260 Qwen3-1.7B W4A8 融合核上板交接文档

**交接日期**：2026-12-14（北京时间）  
**适用对象**：接手 AMD Kria KV260 板端部署、链接、集成与验收的新成员  
**参考基线**：
- 原 4B 30 天计划：[KV260_QWEN3_4B_30DAY_PLAN_20261205.md](https://github.com/4hydrofuran/patient-FPGA/blob/plan/qwen3-4b-kv260-20261205/docs/KV260_QWEN3_4B_30DAY_PLAN_20261205.md)
- 前任 A 侧 4B 实测与工程交接：[KV260融合核上板与实测总结_20261213_1515_Fang.md](https://github.com/4hydrofuran/patient-FPGA/blob/codex/qwen3-4b-a-delivery-20261207/delivery_08_qwen3_4b_mlp_20261213_1515_Fang/KV260%E8%9E%8D%E5%90%88%E6%A0%B8%E4%B8%8A%E6%9D%BF%E4%B8%8E%E5%AE%9E%E6%B5%8B%E6%80%BB%E7%BB%93_20261213_1515_Fang.md)
- 1.7B W4A8 假量化最终定案：[KV260_QWEN3_1P7B_W4A8_FAKEQUANT_SUMMARY_20261213.md](https://github.com/4hydrofuran/patient-FPGA/blob/qwen3-1p7b/w4a8-fakequant-20261213/docs/KV260_QWEN3_1P7B_W4A8_FAKEQUANT_SUMMARY_20261213.md)

---

## 1. 一句话交接总览：我们现在在哪，你要做什么？

前期团队已经在 KV260 上打通了 **Qwen3-4B** 融合核全流程（Vitis 链接、XRT 驱动、`llama.cpp` 替换、网页问诊、断网冷启动），但 4B 实测结果为 **`944.5s vs CPU 849.1s = 0.899×`**（未能跑赢 CPU），核心瓶颈在于旧核每拍只有 `32 MAC/cycle` 且 `T=8` token 串行处理。

为了真正实现 **同板真实推理加速比 `> 1.0×`** 并彻底消除 4 GB 内存压力，我们已经完成了三件前置工作：
1. **模型升级为更贴合 FPGA 带宽的微调版 `Qwen3-1.7B`**（28 层，`2048 → 6144 → 2048`，`Q4_K_M` 仅 `1.03 GiB`）；
2. **硬件核升级为 256 MAC/cycle 并行融合核 `w4a8_mlp_1p7b.xo`**（8 个 token 共享每拍解码的 32 个 W4，组内消费从 `1,559 拍` 骤降至 `191 拍`，提速 **~8.16×**，SwiGLU 与量化均达 `II=1` 流水）；
3. **完成 792 轮全量 W4A8 假量化验证并打包上传全套同源云端资产**，锁定最终卸载方案为 **24/28 层上 FPGA（跳过 `L1, L2, L3, L27`）**，FPGA 权重总占用仅 **`459.0 MiB`**，KV260 默认 **`800 MiB` CMA** 直接够用。

**你的核心交付目标**：
- 在 KV260（4 GB DDR4）上完成 **Qwen3-1.7B + 256-MAC 融合核（24/28 层卸载）** 的链接、上板验证、`llama.cpp` 移植、同板公平 A/B 测速（**目标端到端加速比 `> 1.0×`**）、网页问诊联调以及 **4 场 12 轮断网冷启动稳定性压测**。
- **沿用原计划明确不做项**：本轮**不接入语音模块**（ASR/TTS/WM8960），**不重写非 XRT 裸机驱动**，全程复用 XRT + `v++` + Fang 已打通的 A 侧集成框架。

### 为什么从 4B 切换到 1.7B？（关键指标对比）

| 对比维度 | 旧路线：Qwen3-4B（2026-12-13 实测） | 新路线：Qwen3-1.7B（本轮上板目标） |
|---|---|---|
| 模型结构 | 36 层，`2560 → 7680 → 2560` | 28 层，`2048 → 6144 → 2048`（均整除 128 & 32，零填充） |
| 同源 `Q4_K_M` GGUF | `2.05 GiB` | **`1.03 GiB`**（内存压力减半） |
| 卸载策略与权重占用 | 32/36 层 ≈ `956 MiB`（需临时改 `cma=1300M`） | **24/28 层（跳过 `L1,L2,L3,L27`）= `459.0 MiB`**（默认 `800 MiB` CMA 直装） |
| 融合核并行度 | 32 MAC/cycle（T=8 串行，`1,559 拍/组`） | **256 MAC/cycle**（8 token × 32 lane，`191 拍/组`，**~8.16×**） |
| SwiGLU / 量化流水 | 无流水（38 拍/次、32 拍/次） | **II=1 流水**（67 拍/32 项、6,177 拍/行） |
| FPGA 资源预估（150 MHz） | BRAM 33.7%、DSP 4.2%、LUT 14.4% | BRAM **38.2%**、URAM **18.8%**、DSP **26.6%**、LUT **30.2%**、FF **11.1%** |
| 实测/目标加速比 | 200 MHz 实测 `0.899×`（未达标） | 目标：150 MHz 稳跑并实现 **`> 1.0×`**（余力再冲高主频） |

---

## 2. 开发环境要求

### 2.1 PC / Linux 宿主机（用于 `v++` 硬件链接与 AArch64 交叉编译）

| 环境项 | 推荐版本 / 规格 | 用途与说明 |
|---|---|---|
| 操作系统 | **Ubuntu 22.04 / 24.04**（原生 Linux 或 Windows WSL2） | 运行 `v++ --link` 与 A53 交叉编译；**不要在 Windows 原生直接做 `v++ --link`** |
| AMD 工具链 | **Vitis / Vivado 2026.1** + 有效 License | 与 `w4a8_mlp_1p7b.xo` 综合版本一致，用于生成 `.xclbin`、`.bit.bin`、`.dtbo` |
| 宿主机硬件 | 建议内存 `>= 32 GB`、空闲磁盘 `>= 60 GB` | Vivado 布局布线吃内存，WSL2 请在 `.wslconfig` 放开内存上限 |
| 硬件平台包 | **`kv260_base.xpfm`**（低 2 GiB HP0 窗口，自带 150/200/300 MHz） | 向 Fang / 项目负责人获取既有平台目录，直接沿用 |
| 交叉编译工具链 | `aarch64-linux-gnu-g++`、CMake `>= 3.22`、Ninja | 编译 KV260 板端 `llama-server` 与 XRT 主机动态库 |
| Python 环境 | Python `>= 3.10`，安装 `numpy`、`huggingface_hub` | 拉取 HF 权重包、校验 SHA-256、恢复 Fang 快照 |

### 2.2 KV260 开发板端（板卡当前状态与检查清单）

Fang 已于 2026-12-13 完成板卡清理，接手后请先确认以下状态：
- **操作系统与驱动**：Kria Ubuntu + **XRT 运行时** + **`dfx-mgr`（`xmutil`）** 正常在线。
- **内存与 CMA**：4 GB DDR4，**保持默认启动配置 `CMA = 800 MiB` 即可**（1.7B 仅需 `459.0 MiB` 连续内存，**不再需要** 4B 时期的临时 `cma=1300M` 修改）。
- **磁盘空间**：根分区已从 `18 MiB` 恢复至 **`13.8 GiB` 可用**；1.7B 全套板端运行资产（GGUF `1.03 GiB` + 24 层权重 `459 MiB` + 固件与服务程序 `< 100 MiB`）总计约 `1.6 GiB`，空间非常充裕。
- **物理连接与调试通道**：
  1. **以太网 / SSH**：用于日常拷贝模型、调试与网页访问；
  2. **USB 串口（UART）**：**必配！** 阶段 4 断网冷启动压测时 `eth0` 会拔线，串口是观察 CMA、OOM、温度与会话进度的唯一通道。

### 2.3 需向原成员线下领取的私有本地资料
出于安全与隐私考虑，以下内容未上传公开 GitHub，请直接向 Fang / 项目负责人领取：
1. **Hugging Face 组织权限**：加入 `JetsonPatient` 组织并配置只读/读写 Token；
2. **板端运维脚本与凭据**：`stage_model.py`、`board_admin.py` 及 KV260 登录账号密码/SSH Key；
3. **固定基线工作区**：原 `llama.cpp` 固定版本源码目录与 `kv260_base.xpfm` 平台目录；
4. **测试病例数据**：完整病例正文、修订版 v3 题卡（用于问诊事实核对与网页端展示）。

---

## 3. 目前可用资源总清单（全部已锁定版本与校验和）

### 3.1 Hugging Face 共享大文件资产包（核心二进制一站式拉取）

- **仓库地址**：`https://huggingface.co/JetsonPatient/kv260-qwen3-1p7b-w4a8-fused-20261214`（Private）
- **锁定 Revision**：`eb83159423efa3945363d718745b982fccdf4838`
- **同源上游 BF16**：`Mokuyou06/jetson-patient-qwen3-1p7b-v2-concise-tl-20261213` @ `3fde3382fe550837c8daee89e84d58da69c4b7ea`（`artifacts/merged_bf16`）

| 仓库内路径 | 体积 / 数量 | SHA-256 / 校验说明 | 用途 |
|---|---:|---|---|
| `fused_weights/layer00_mlp_fused.{w,sw}.bin` .. `layer27_...` | 56 文件，`535.50 MiB` | 单层 `18,874,368 B` + `1,179,648 B`，0 个非法 `0x8` 码 | 全部 28 层三合一权重（**推荐仅部署 24 层 = `459.0 MiB`**） |
| `fused_weights/fused_manifest.json` | 1 文件 | `5d840450da6e9ac2767b74aa8f4117f082fbdf1b28a24f1cbff056bf86cc6dcc` | 每层偏移、SHA-256、推荐卸载清单 |
| `layer0_verify/` | 11 文件 | `verify_manifest.json`：`8b63ce20f910ca63ea3dac4396881f504b336bf6c9427df6c7e4343f78bede63` | 第 0 层真实权重 `T=1` & `T=8` 逐位参考输入/输出（含第 8 行全零边界） |
| `gguf/qwen3_1p7b_v2_concise_tl_20261213_Q4_K_M.gguf` | `1.03 GiB` | `df86bc44bdfe52ccd07b3ad9c536d28b97a1bece8be78f0022ea0329b718bf4c` | 同源 CPU 底座与混合推理 GGUF |
| `kernel/w4a8_mlp_1p7b.xo` | `43,873,942 B` | `f09f2c1956be358d92ced686130e3efbd46bd8ab847190a78bda7ac0527bf598` | Vitis HLS 2026.1 导出的 256-MAC 融合核 `.xo` |
| `scripts/build_1p7b_fused_pack.py` | 1 文件 | — | 权重打包与第 0 层样本生成脚本（可复现） |

**一键拉取命令**：
```bash
pip install -U huggingface_hub
huggingface-cli login   # 登录已加入 JetsonPatient 组织的账号 Token
huggingface-cli download JetsonPatient/kv260-qwen3-1p7b-w4a8-fused-20261214 \
  --revision eb83159423efa3945363d718745b982fccdf4838 \
  --local-dir ./kv260_1p7b_bundle
```

### 3.2 GitHub 仓库分支与代码索引（`4hydrofuran/patient-FPGA`）

| 分支名 | 核心内容 | 你怎么用它 |
|---|---|---|
| **`qwen3-1p7b/onboarding-handoff-20261214`**（本分支） | 本交接文档、`qwen3_1p7b/fused_weights_20261214/`（打包脚本与全部 manifest）、**`qwen3_1p7b/mlp_fusion_1p7b/`（1.7B 融合核完整 HLS 源码、TCL 与综合报告）** | 主入口文档；若 `.xo` 需在 Linux 重导出，直接用这里的 HLS 源码 |
| **`codex/qwen3-4b-a-delivery-20261207`**（`7d8ebe87`） | Fang 的 A 侧全套工程快照（`restore_layout_20261213_1515_Fang.py`、`runtime/qwen3_4b`、`platform/qwen3_4b`、`web`、`bench`、`support`、`firmware`） | **直接复用并移植到 1.7B**，省去从零搭建 XRT/llama.cpp/网页/测速框架的时间 |
| `qwen3-1p7b/w4a8-fakequant-20261213`（`4d975ceb`） | 1.7B W4A8 假量化 + 5 方案消融 + 全量 792 轮确认报告 | 查阅为什么跳过 `L1,L2,L3,L27` 及板端精度参照基线 |
| `plan/qwen3-4b-kv260-20261205`（`a14db9af`） | 原 4B 30 天执行计划 | 查阅整体验收口径、测试纪律与原定目标 |

**恢复 Fang A 侧框架命令**（在检出 `codex/qwen3-4b-a-delivery-20261207` 的 `delivery_08_qwen3_4b_mlp_20261213_1515_Fang/` 目录执行）：
```bash
python restore_layout_20261213_1515_Fang.py ./restore_mlp_20261213
```
> 注意：目标目录须尚不存在；脚本会按 `path_map_20261213_1515_Fang.json` 校验 SHA-256 并还原全部目录结构，还原后请按 Linux 环境为 `.sh`/二进制补 `chmod +x`。

### 3.3 1.7B 融合核硬件接口契约速查（`w4a8_mlp`，`SP_W4A8_128x32_V1`）

- **顶层函数**：`w4a8_mlp`（控制协议 `ap_ctrl_hs`，所有地址指针 64 位，输入输出按 token 行主序排列）
- **控制寄存器映射**：

| 参数名 | AXI-Lite 偏移 | 规格与内容 |
|---|---:|---|
| `weights` | `0x10` | `1,179,648` 个 128-bit 字（`18,874,368 B` = `18.000 MiB`） |
| `weight_scales` | `0x1C` | `294,912` 个 FP32（`1,179,648 B` = `1.125 MiB`） |
| `input` | `0x28` | `T × 2048` INT8（最大 `T=8`，共 `16,384 B`） |
| `input_scales` | `0x34` | `T` 个 FP32（`32 B`） |
| `token_count` | `0x40` | `uint32`，合法范围 `1..8` |
| `output` | `0x48` | `T × 2048` FP32（最大 `T=8`，共 `65,536 B`） |
| `status` | `0x54` | 1 个 `uint32`：**`0=kOk`**、`1=kInvalidInputScale`、`2=kNonFiniteSwiGLU`、`3=kInvalidDownScale`、`4=kInvalidTokenCount`（**仅 `0` 时允许读取 `output`**） |

- **单层三合一拼接偏移（顺序固定 `gate → up → down`）**：

| 投影 | 权重字节偏移 | Scale 字节偏移 | Scale 元素偏移（FP32） |
|---|---:|---:|---:|
| `gate` | `0` | `0` | `0` |
| `up` | `6,291,456` | `393,216` | `98,304` |
| `down` | `12,582,912` | `786,432` | `196,608` |
| **总计（单层）** | **`18,874,368`（18.0 MiB）** | **`1,179,648`（1.125 MiB）** | **`294,912`** |

---

## 4. 分阶段上板工作要求与验收标准（建议 10–14 天）

### 阶段 1（Day 1–2）：环境对齐与 1.7B 纯 CPU 基线锁定
**核心任务**：
1. 配齐宿主机（WSL2 + Vitis 2026.1 + `kv260_base.xpfm` + 交叉编译器）并从 GitHub 恢复 Fang 的 `restore_mlp_20261213` 框架。
2. 登录 KV260 并确认：① 串口通信正常；② `df -h` 根分区可用 `>= 10 GiB`；③ `grep -i cma /proc/meminfo` 显示默认 `CmaTotal ≈ 800 MiB`；④ `xmutil listapps` 与 XRT 工作正常。
3. 下载 HF `kv260-qwen3-1p7b-w4a8-fused-20261214` 资产包，核对 GGUF、`.xo`、`fused_manifest.json` 与 `verify_manifest.json` 的 SHA-256。
4. 在 KV260 上用同源 `qwen3_1p7b_v2_concise_tl_20261213_Q4_K_M.gguf` 跑通 **纯 4 核 A53 CPU 基线**（至少 2 例 12 轮固定问句）。

**强制统一推理与评测参数（贯穿全流程，严禁随意改动）**：
- `threads = 4`（A53 全 4 核）、`n_ctx = 2048`、`batch = 128`、`ubatch = 32`
- `temperature = 0`、`seed = 42`、`max_tokens = 96`、**`repeat_penalty = 1.1`**（必开！）
- **关闭思考模式（non-thinking）**、**关闭提示缓存（prompt cache off）**、**绕过答案缓存（0 缓存命中）**

**阶段 1 验收标准**：
- 产出 1.7B 纯 CPU 基线记录表（Prefill s / tok/s、TTFT、Decode tok/s、端到端耗时、问答文本与事实命中率），且回答中 0 `<think>` 泄漏、无死循环复读。

---

### 阶段 2（Day 3–5）：WSL `v++ --link` 硬件链接与固件打包
**核心任务**：
1. 在 WSL/Linux 下参考 `platform/qwen3_4b` 的链接脚本，先用 `kv260_base.xpfm` 以 **`150 MHz`** 为目标直接链接 `kernel/w4a8_mlp_1p7b.xo`。
2. **首件必查事项（Windows `.xo` 兼容性确认）**：
   - `w4a8_mlp_1p7b.xo` 在 Windows Vitis HLS 2026.1 导出时，194 项 IP 引用与 `kernel.xml` 均已逐字节核验通过，但 Vivado `package_xo` 进程在收尾卸载许可证 DLL 时曾异常退出（`0xc0000008`），**尚未经 Linux `v++ --link` 实测**。
   - 若 `v++ --link` 顺利识别并完成综合布线 → 直接继续；
   - **若 `v++ --link` 报错拒绝该 `.xo`** → 立即使用本分支 `qwen3_1p7b/mlp_fusion_1p7b/` 内的完整 HLS 源码（`w4a8_mlp.cpp/.hpp`、`mlp_postprocess.cpp/.hpp`、`hls_w4a8_mlp_1p7b.cfg`），在 Linux Vitis HLS 2026.1 下重新执行一次综合与导出即可（约 15–30 分钟）。
3. **重点核查布局布线时序**：
   - HLS 综合报告提示 MAC 模块存在 `8,192` 高扇出信号、预计周期 `6.104 ns`（`Fmax ≈ 163.83 MHz`）。实现后必须确认 **`WNS >= 0`** 且无 Hold 违例。
4. 按 `platform/qwen3_4b` 流程生成完整固件套件（`w4a8_mlp_1p7b.xclbin`、`.bit.bin`、`.dtbo`、`shell.json`）并部署到 KV260。
5. **可选提频**：150 MHz 上板跑通后再决定是否尝试 `175 MHz` 或 `200 MHz` 链接；若时序不收敛，果断坚守 `150 MHz`。

**阶段 2 验收标准**：
- 成功产出 `150 MHz` 全套固件（`WNS >= 0`），KV260 上 `xmutil loadapp` 加载成功且 `xbutil examine` 能正确识别 `w4a8_mlp` CU。

---

### 阶段 3（Day 6–9）：`llama.cpp` 1.7B 移植与严格三步上板验收
**移植改造清单（基于 Fang `runtime/qwen3_4b` 改造为 `runtime/qwen3_1p7b`）**：
1. **模型维度常量**：`hidden = 2048`、`ffn = 6144`、`n_layer = 28`；
2. **卸载层策略（硬性锁定）**：
   - **FPGA 卸载 24 层**：`{0, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26}`
   - **CPU 原生保留 4 层**：**`{1, 2, 3, 27}`**（严禁擅自将这 4 层放上 FPGA，原因见第 5 节）
3. **权重与 BO 预算配置**：
   - 单层权重 BO `18,874,368 B` + Scale BO `1,179,648 B` = `20,054,016 B`（`19.125 MiB`）；
   - 24 层总计 **`481,296,384 B`（`459.0 MiB`）**，在 `deployment_profile` 中更新预算并留足输入/输出/运行时余量；
4. **已知主机侧移植避坑项**：
   - 检查 `bridge.cpp` / 哈希校验工具中的单文件大小保护上限（早期 0.8B 曾设 `8 MiB` 限制），**确保放宽至 `>= 24 MiB`**；
   - 确认核完成等待路径**不含**早期 `sleep_for(1ms)` 盲等，使用低延迟同步；
   - 确认 GGUF `mmap` 页面管理生效（已卸载到 FPGA 的 24 层 MLP 页不常驻 CPU 物理内存）。

**严格按三步推进（每步过关再进下一步，严禁跳步）**：
1. **步骤 3A — 第 0 层独立硬件验核**：
   - 使用 HF 资产包中的 `layer0_verify/`（真实第 0 层权重 + `layer00_t1_*.bin` + `layer00_t8_*.bin`）直接调 XRT 运行 `w4a8_mlp`；
   - **过关标准**：`T=1`（2,048 个 FP32）与 `T=8`（16,384 个 FP32，含第 8 行全零）均返回 **`status == 0`**，且输出与 `expected_output.bin` **逐位一致**（若 FP 舍入次序有细微差异须 `max_abs_err <= 1e-5`）；记录 `T=1` 与 `T=8` 的主机端单次调用延迟（µs）。
2. **步骤 3B — 第 0 层单独入模**：
   - 仅将 `L0` 路由到 FPGA、`L1..L27` 走 CPU，跑通完整多轮生成；
   - **过关标准**：首片输出抽查与主机参考误差为 `0`（或 `<= 1e-5`），完整对话语句连贯、无乱码。
3. **步骤 3C — 24/28 全量卸载入模**：
   - 启用 `L0, L4..L26` 全部 24 层 FPGA 卸载；
   - **过关标准**：主机完成计数与 XRT CU 执行计数严格相等、0 次非零 `status`、0 `<think>` 泄漏、推理过程无 OOM。

---

### 阶段 4（Day 10–14）：同板公平测速、网页联调与断网冷启动压测
**核心任务与验收标准**：
1. **同板公平 A/B 测速**：
   - 同一块 KV260、同一套 1.7B 同源模型、同一批固定病例问句（至少 2 例 12 轮，鼓励扩至 3 例 18 轮）、统一生成参数、**绕过答案缓存**，交替运行：
     - **A 组**：纯 4 核 A53 CPU（`Q4_K_M`）
     - **B 组**：1.7B 融合核 24/28 卸载（`150 MHz`，若有更高主频可增设 **C 组**）
   - **必报指标（补齐 4B 报告中的空白项）**：
     - 单层 MLP 耗时（`T=1` / `T=8`）、每轮核启动次数；
     - Prefill 耗时（s）与速度（tok/s）、首字延迟 TTFT（s）、Decode 速度（tok/s）、整句端到端耗时（s）；
     - **端到端加速比（核心目标 `> 1.0×`）**；
     - **推理期峰值 RAM 与最低 `CmaFree`（使用后台定时采样，不要只采启停前后快照）**；
     - 病例事实命中率（对照固定题卡逐项打分）。
2. **网页问诊联调**：
   - 复用 Fang `web/` 网关接入 1.7B 服务，验证问诊、保存与历史回看；
   - 界面与日志中**清晰标注“绕过缓存的真实推理”与“缓存命中”**，严禁把缓存耗时混入测速报告。
3. **断网冷启动稳定性压测（补完 4B 未完成的硬验收项）**：
   - **物理拔掉网线**，冷启动 KV260（保持默认 `800 MiB` CMA），通过串口全程监控；
   - 连续跑完 **至少 4 场、12 轮完整文字问诊**；
   - **过关标准**：全程 `OOM == 0`、无 XRT 死锁、无过热死机，完整回收 4 场会话记录、串口日志与温度曲线。
4. **归档交付**：
   - 将 1.7B 移植后的 `runtime/qwen3_1p7b`、`platform/qwen3_1p7b`、测速原始 CSV/JSON、断网压测日志与最终实测总结推送至 GitHub `4hydrofuran/patient-FPGA` 新交付分支。

---

## 5. 关键避坑指南与硬止损线

| 编号 | 风险 / 坑点 | 原因与后果 | 必须遵守的处理方式 |
|---|---|---|---|
| **坑 1** | 擅自将 `L1, L2, L3, L27` 放上 FPGA | ① 全量假量化已证实这 4 层（尤其是 `L2`）掉点最重；② `L2` 激活峰值高达 `17,664`、`L27` 达 `2,528`，而 `mlp_postprocess.cpp` 的 `std::exp(-gate)` 在 `gate < -88.73` 时会触发非有限数异常（`status=2`） | **强制保留 `L1, L2, L3, L27` 在 CPU 执行**，只卸载其余 24 层（`down_in <= 912`，现有 `.xo` 绝对安全） |
| **坑 2** | 漏设 `repeat_penalty = 1.1` | Qwen3-1.7B 在 `temp=0` 贪心解码下，少数问句（如 `F0415_Q13`）极易陷入重复短语死循环直到打满 96 token | 服务端与测速脚本**务必锁死 `repeat_penalty = 1.1`** |
| **坑 3** | 混用不同日期的 GGUF 与 `.w.bin` | 非 MLP 层权重与 FPGA MLP 权重不匹配，会导致输出胡言乱语或数值炸裂 | 上板前必核对 GGUF SHA-256（`df86bc44...`）与 `fused_manifest.json`（`5d840450...`）同源 |
| **坑 4** | `dfx-mgr` 固件加载失败 / 租约冲突 | Fang 在 4B 第 4、8 轮都遇到过旧租约、残留 DTBO 或闲置固件过多导致 `xmutil` 列表失败 | 每次切换频率必须**成套替换** `xclbin/bit.bin/dtbo/shell.json`；异常时归档 `/lib/firmware/xilinx` 中闲置目录并重启 `dfx-mgr` 服务 |
| **坑 5** | Windows 导出 `.xo` 首次 `v++ --link` 报错 | `w4a8_mlp_1p7b.xo` 导出末期遇到过 Windows 许可 DLL 退出异常（`0xc0000008`） | **Day 5 硬止损**：若 Linux `v++ --link` 报错，不死磕修复 `.xo`，直接拿本分支 `qwen3_1p7b/mlp_fusion_1p7b/` 源码在 Linux Vitis HLS 2026.1 重导出 `.xo` |
| **坑 6** | 执着冲 `200 MHz` 拖垮工期 | 1.7B 核 HLS 预计最高主频 `163.83 MHz`，且 MAC 存在 `8,192` 高扇出信号 | **`150 MHz` 是主线保底交付频率**；`175/200 MHz` 仅作为 150 MHz 验收通过后的加分项，若时序不收敛立即放弃 |
| **坑 7** | 4B 代码迁移漏改单文件大小上限 | 1.7B 单层 `.w.bin` 为 `18.0 MiB`，大于早期 0.8B 保护阈值 `8 MiB` | 移植主机代码时全局搜索 `8 * 1024 * 1024` 或类似保护上限，统一放宽至 `>= 24 MiB` |

---

## 6. 接手第一天（Day 1）行动清单
1. 向项目负责人申请加入 HF `JetsonPatient` 组织，并领取线下资料（KV260 凭据、`stage_model.py`、`board_admin.py`、`kv260_base.xpfm`、固定版 `llama.cpp`、测试病例）。
2. 在开发机拉取本交接文档、恢复 Fang 的 `codex/qwen3-4b-a-delivery-20261207` 工程快照，并执行 `huggingface-cli download` 拉取 1.7B 完整资产包。
3. 接通 KV260 的 SSH 与 USB 串口，确认磁盘 `~13.8 GiB`、默认 `CMA 800 MiB`、`xmutil` 正常，随后立刻启动 1.7B 纯 CPU 基线测试，并在 WSL 宿主机上启动 `w4a8_mlp_1p7b.xo` 的 `150 MHz` `v++ --link` 首轮验证。
