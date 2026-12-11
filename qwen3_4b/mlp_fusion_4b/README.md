# Qwen3-4B Whole-Layer Fused MLP Kernel (`w4a8_mlp_4b`)

面向 KV260 剪枝版 `Qwen3-4B`（模型宽 `2560`、MLP 宽 `7680`）的整层 MLP 融合 HLS 核（对应计划 `1-B2` / `2.1`）：单次核调用在片上完成 `gate -> up -> SwiGLU -> 逐 token A8 量化 -> down`，将每微批 36 层的 FPGA 调用次数从 108 次压减至 36 次。

## 1. 相对 0.8B 融合核的改动

1. **尺寸升级**：`kModelWidth = 2560`、`kHiddenWidth = 7680`、`mlp::kWidth = 7680`（`T = 1..8`）。
2. **片上存储优化**：`gate_product[8][7680]`（240 KiB）由 BRAM 改绑 **URAM**（`impl=uram`，占 15 / 64 URAM）；`activations[8][7680]`（60 KiB）保留 BRAM。
3. **AXI 接口深度与循环提示更新**：`weights` `depth=1843200`（16B 字）、`weight_scales` `depth=460800`（FP32）、`input`/`output` `depth=20480`。

## 2. 寄存器与接口契约（见 `reports/kernel.xml` & `w4a8_mlp.hpp`）

- 顶层核名：`w4a8_mlp`（控制协议 `ap_ctrl_hs`，带 `interrupt`）

| 偏移 | 参数 | 类型 / 端口 | 说明 |
|---|---|---|---|
| `0x10` | `weights` | 64-bit ptr (`M_AXI_GMEM_W`, 128b) | 单层三合一 W4 权重，共 `29,491,200` 字节 |
| `0x1C` | `weight_scales` | 64-bit ptr (`M_AXI_GMEM_SW`, 32b) | 单层三合一 FP32 scale，共 `1,843,200` 字节（`460,800` float） |
| `0x28` | `input` | 64-bit ptr (`M_AXI_GMEM_X`, 128b) | INT8 `[T][2560]`，最大 `20,480` 字节 |
| `0x34` | `input_scales` | 64-bit ptr (`M_AXI_GMEM_X`, 128b) | FP32 `[T]`，最大 `32` 字节 |
| `0x40` | `token_count` | UINT32 (`S_AXI_CONTROL`) | 取值 `1..8` |
| `0x48` | `output` | 64-bit ptr (`M_AXI_GMEM_Y`, 512b) | FP32 `[T][2560]`，最大 `81,920` 字节 |
| `0x54` | `status` | 64-bit ptr (`M_AXI_GMEM_Y`) | 指向单个 UINT32 设备地址（写回状态码） |

### 5 种状态码（`mlp_batch::Status`）
- `0` (`kOk`)：成功，仅此时可消费 `output`
- `1` (`kInvalidInputScale`)：输入 `input_scales` 含非有限值或 `<= 0`
- `2` (`kNonFiniteSwiGLU`)：SwiGLU 中间结果出现 NaN/Inf
- `3` (`kInvalidDownScale`)：中间层量化 scale 非有限或下溢为 `<= 0`
- `4` (`kInvalidTokenCount`)：`token_count == 0` 或 `> 8`

## 3. 三合一权重拼接布局（顺序固定：`gate -> up -> down`）

| 段 | 权重字节偏移 | 权重长度（字节） | Scale 元素偏移（FP32） | Scale 字节偏移 | Scale 长度（字节） |
|---|---:|---:|---:|---:|---:|
| `gate` | `0` | `9,830,400` | `0` | `0` | `614,400` |
| `up` | `9,830,400` | `9,830,400` | `153,600` | `614,400` | `614,400` |
| `down` | `19,660,800` | `9,830,400` | `307,200` | `1,228,800` | `614,400` |
| **总计** | — | **`29,491,200`** | — | — | **`1,843,200`** |

### 本地原地生成全部 36 层三合一权重（免传输 1.05 GiB）
A 侧可直接在已有 216 个逐投影文件（`l00_gate.w.bin` … `l35_down.sw.bin`）的目录上运行：

```bash
python pack_fused_weights.py \
  --input-dir <216个逐投影文件目录> \
  --output-dir <输出目录> \
  --layers all
```

脚本会逐文件校验字节长度与非法 W4 保留码 `0x8`，输出 72 个 `layerXX_mlp_fused.{w,sw}.bin` 及带 SHA-256 的 `fused_manifest.json`。

## 4. 仿真与综合结果（Vitis HLS 2026.1，`xck26-sfvc784-2LV-c`）

- **C 仿真（0 错误）**：
  - 使用 12 月 6 日 HF sidecar（`JetsonPatient/kv260-qwen3-4b-w4a8-sidecar-20261206`）真实第 0 层三合一权重，覆盖 `T = 1..8` 全部 **92,160 个 FP32 输出**（含 `T=8` 时的全零输入行），全部与独立参考**逐位一致**；并完成状态码边界校验。
- **RTL 协同仿真（Verilog / XSim，PASS）**（`reports/w4a8_mlp_cosim.rpt`、`reports/cosim.log`）：
  - 使用真实第 0 层三合一权重抽检 `T=1`（2,560 输出）与 `T=2`（5,120 输出），共 **7,680 个 FP32 输出**全部与参考实现**逐位一致**，0 错误。
  - RTL 实测周期数：`T=1` 为 **`3,921,307` cycles**（约 `26.14 ms` @ 150 MHz）；`T=2` 为 **`7,158,119` cycles**（约 `47.72 ms` @ 150 MHz，单 token 约 `23.86 ms`）；总耗时 `2h 49m 39s`，`xsimkernel` 峰值内存 `19.6 GB`。
- **HLS 综合估计**（`reports/w4a8_mlp_csynth.rpt`）：
  - 时钟：目标 `6.67 ns`（150 MHz），估算 **`6.104 ns`**
  - 资源：`BRAM_18K = 97 / 288 (33%)`，`URAM = 15 / 64 (23%)`，`DSP = 52 / 1248 (4%)`，`FF = 10,711 / 234,240 (4%)`，`LUT = 16,880 / 117,120 (14%)`

## 5. 产物与校验样本清单

- `artifacts/w4a8_mlp_4b.xo`（`49,260,087` 字节，SHA-256：`f91f92b64736fa7c188c7966966e6480b36f096de9c0b50e8e5603c4748d6974`）
- `samples/`：基于 12 月 6 日 HF sidecar 第 0 层真实权重导出的 `T=1` 与 `T=8` 逐位参考校验样本（`layer00_t{1,8}_input.int8.bin`、`layer00_t{1,8}_input_scales.fp32.bin`、`layer00_t{1,8}_output_ref.fp32.bin` 与 `layer00_fused_manifest.json`）
- `reports/`：`w4a8_mlp_csynth.rpt`、`w4a8_mlp_cosim.rpt`、`kernel.xml`、`csim.log`、`synth.log`、`cosim.log`、`xsim.log`
