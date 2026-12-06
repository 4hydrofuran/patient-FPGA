# Qwen3-4B W4A8 Linear Kernel (`w4a8_linear_4b_v1`)

阶段 0 任务 `[0-B2]` 交付物：基于 0.8B 比赛版 `B03 double` 线性核改造，面向 KV260 部署剪枝版 `Qwen3-4B`（隐藏维 `2560`、MLP 宽度 `7680`），用于 A 侧 WSL `v++ --link` 链接 `.xclbin` 的保底路线。

## 相对原 0.8B 冻结核（`b/qwen35-compute`）的改动

1. **尺寸上限扩展至 `8192`**
   - `w4a8_linear_v1.hpp`：`kMaxN = 8192`、`kMaxK = 8192`（原为 `4864`）。
   - `w4a8_prefill_v1.cpp`：修复 `compute_prefill_group` / `prefill_overlap` / `compute_prefill` 中 3 处硬编码的 `activations[8][4864]` 为 `activations[w4a8_b2::kMaxT][w4a8_b2::kMaxK]`（64 KiB BRAM）。
2. **移除推理期全矩阵重复读**
   - 删除推理路径中的 `contains_invalid_w4()` 扫描，单次推理立省一半 DDR 权重读流量。
   - **主机/打包侧约定**：非法 W4 保留码 `0x8` 校验移交权重打包脚本与主机加载期一次性完成。
3. **构建号更新与 ABI 兼容**
   - `kKernelBuildId` 更新为 `0xB4040001U`（通过 `-DB04_LINEAR_4B` 启用），与旧核 `0xB3030002U` 明确区分。
   - 顶层核名保持 `w4a8_linear_v1`，`kAbiVersion = 1`、`kAbiMagic = 0x57344138U`、`KernelMeta`（40 字节）与原有 XRT 主机侧接口完全兼容。
4. **AXI `depth` 适配 4B**
   - 更新 `m_axi` `depth` 为 `w_packed=9830400`、`sw=153600`、`xq=65536`、`y=65536`。

## 验证与综合结果（Vitis HLS 2026.1，`xck26-sfvc784-2LV-c`）

- **C 仿真（0 错误，全部与独立参考逐位一致）**：
  - `qwen3_4b_gate_up_t1`（`T=1, N=7680, K=2560`，7,680 outputs）：PASS (bit-exact)
  - `qwen3_4b_gate_up_t8`（`T=8, N=7680, K=2560`，61,440 outputs）：PASS (bit-exact)
  - `qwen3_4b_down_t1`（`T=1, N=2560, K=7680`，2,560 outputs）：PASS (bit-exact)
  - `qwen3_4b_down_t8`（`T=8, N=2560, K=7680`，20,480 outputs）：PASS (bit-exact)
  - `tail_pad_t3`（`T=3, N=50, K=150`）及错误状态码（`BadAbi` / `BadDimension` / `BadBufferLength` / `NullPointer`）：PASS
- **HLS 综合估计**：
  - 时钟：目标 `6.67 ns`（150 MHz），估算 **`5.241 ns`**
  - 资源：`BRAM_18K = 118 / 288 (40%)`，`DSP = 100 / 1248 (8%)`，`FF = 20,265 / 234,240 (8%)`，`LUT = 33,417 / 117,120 (28%)`，`URAM = 0`

## 文件清单

- `w4a8_linear_v1.hpp` / `w4a8_prefill_v1.cpp`：4B 适配版 HLS 核源码
- `tb_w4a8_linear_4b.cpp`：4B C 仿真测试台
- `hls_w4a8_linear_4b.cfg` / `run_local.ps1`：Vitis HLS 配置与 Windows 本机复跑脚本
- `reports/w4a8_linear_v1_csynth.rpt`、`reports/kernel.xml`、`reports/csim.log`、`reports/synth.log`：仿真与综合证据
- `artifacts/w4a8_linear_4b_v1.xo`：可交付 XO（`19,409,220` 字节）
- `artifacts/w4a8_linear_4b_v1.xo.sha256`：SHA-256 校验值 `ca261cec82e730fe1822e0c09bea321d304af3d796c394a0cfaf7cd031f8136f`
