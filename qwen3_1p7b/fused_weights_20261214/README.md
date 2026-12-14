---
license: other
tags:
  - kv260
  - fpga
  - qwen3-1.7b
  - w4a8
  - mlp-fusion
---

# KV260 Qwen3-1.7B W4A8 融合 MLP 权重与板端资产包（2026-12-14）

本仓库存放 **Qwen3-1.7B（28 层，hidden=2048，ffn=6144）** 上板 KV260 所需的全套同源资产，所有二进制均源自同一冻结 BF16 快照，严禁与其他日期的 GGUF 或权重混用。

## 1. 同源基线锁定
- **上游微调 BF16 仓库**：`Mokuyou06/jetson-patient-qwen3-1p7b-v2-concise-tl-20261213`
- **锁定 Revision**：`3fde3382fe550837c8daee89e84d58da69c4b7ea`（`artifacts/merged_bf16`）
- **同源 GGUF**：`gguf/qwen3_1p7b_v2_concise_tl_20261213_Q4_K_M.gguf`
  - SHA-256：`df86bc44bdfe52ccd07b3ad9c536d28b97a1bece8be78f0022ea0329b718bf4c`
- **硬件核（Vitis HLS 2026.1）**：`kernel/w4a8_mlp_1p7b.xo`
  - Size：`43,873,942` B（41.84 MiB）
  - SHA-256：`f09f2c1956be358d92ced686130e3efbd46bd8ab847190a78bda7ac0527bf598`

## 2. 目录结构

| 路径 | 内容 | 说明 |
|---|---|---|
| `fused_weights/` | `layer00_mlp_fused.{w,sw}.bin` .. `layer27_mlp_fused.{w,sw}.bin` + `fused_manifest.json` | 全部 28 层三合一拼接权重（`gate -> up -> down`），单层 `18.000 MiB` 权重 + `1.125 MiB` scale = `19.125 MiB`；28 层合计 `535.500 MiB` |
| `layer0_verify/` | `layer00_t1_*.bin`、`layer00_t8_*.bin` + `verify_manifest.json` | 第 0 层真实权重的 `T=1` 与 `T=8` 硬件逐位参考样本（含第 8 行全零边界测试） |
| `gguf/` | `qwen3_1p7b_v2_concise_tl_20261213_Q4_K_M.gguf` + `quantization_summary.json` + `completion.json` | 同源 `Q4_K_M` CPU/混合推理底座 |
| `kernel/` | `w4a8_mlp_1p7b.xo` + `w4a8_mlp_1p7b.xo.sha256` | 256 MAC/cycle（8-token × 32-lane）整层融合核，目标 150 MHz |
| `scripts/` | `build_1p7b_fused_pack.py` | 本包打包与校验复现脚本 |
| `bundle_summary.json` | 打包汇总与各 manifest SHA-256 | 便于自动化校验 |

## 3. 推荐上板卸载策略（全量 792 轮假量化锁定）
- **卸载到 FPGA（24/28 层）**：`L0` 以及 `L4..L26`，共 **`459.0 MiB`**（KV260 默认 `800 MiB` CMA 即可轻松容纳，无需 `cma=1300M` 临时启动项）。
- **强制留在 CPU（4/28 层）**：`L1, L2, L3, L27`。
  - 精度收益：全量 792 轮无 `<think>` 泄漏、无空回复，64 行 loss 偏移从 `+0.0639` 降至 `+0.0458`。
  - 硬件安全收益：跳过 `L2`（`down_in` 峰值 17,664）与 `L27`（2,528），规避 `mlp_postprocess.cpp` 中 `exp(-gate)` 极端溢出风险，现有 `w4a8_mlp_1p7b.xo` 无需重新综合即可安全上板。

## 4. 快捷下载命令
```bash
pip install -U huggingface_hub
huggingface-cli download JetsonPatient/kv260-qwen3-1p7b-w4a8-fused-20261214 --local-dir ./kv260_1p7b_bundle
```
