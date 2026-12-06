# Qwen3-4B (FFN7680) `A_W4A8_SIDECAR_V1` 权重打包与交付（`0-B3`）

本目录归档了 30 天计划阶段 0 任务 **`[0-B3] 4B W4A8 权重打包`** 的官方打包脚本、完整校验清单 `manifest.json` 与汇总摘要 `export_summary.json`。

> 大体积二进制文件（216 个 `.w.bin` / `.sw.bin`，共 `1,128,038,400` 字节 / `1,075.781 MiB`）托管于 Hugging Face 私有仓库，不直接提交至 Git。

## 1. 交付校验摘要（全绿通过 ✅）

| 项目 | 实测值 |
|---|---|
| 源 BF16 模型 | `Mokuyou06/jetson-patient-d02-v2-concise-tl-20261206` @ `44528fd50f20d7dad8133ee4bffaf418057b6457` (`artifacts/merged_bf16`) |
| 架构规格 | `Qwen3ForCausalLM`，36 层，`hidden_size=2560`，`intermediate_size=7680` |
| Sidecar 协议 | `schema: A_W4A8_SIDECAR_V1` / `contract: SP_W4A8_128x32_V1`（与 0.8B `quant/export_w4a8/core.py` 逐字节位级一致） |
| 导出矩阵总数 | **108 组**（`l00_gate` ～ `l35_down`，共 216 个二进制文件） |
| 单矩阵尺寸 | `.w.bin = 9,830,400 B`（`9.375 MiB`），`.sw.bin = 614,400 B`（`0.586 MiB`），零填充浪费 |
| 108 矩阵总负载 | **`1,128,038,400` 字节（`1,075.781 MiB / 1.0506 GiB`）** |
| 非法保留码 `0x8` 扫描 | **`0` 个**（全量打包期逐字节核验通过，适配已移除推理期 `contains_invalid_w4()` 的 4B 新核） |
| `manifest.json` SHA-256 | `ec199f8a5c74451a41a6618bb5e5654abd36996f0a2920fb5203218b58848e06` |

## 2. 给 A 侧合作者的 2 条重要提醒

1. **按假量化定稿路由（`skip_down_6_16_34_L35full`，102/108 上 FPGA）**：
   - 本次物理导出**全部 108 组矩阵**（并在 `manifest.json` 中标记了 `recommended_cpu_fallback: true`）。
   - 推荐上板时将 `l06_down`、`l16_down`、`l34_down` 及第 35 层整层（`l35_gate`、`l35_up`、`l35_down`）共 6 个矩阵留给 CPU，其余 **102 个矩阵（`1,016.02 MiB`）** 装载至 FPGA，可避免人物/用药混淆红线并省下 `59.77 MiB` 低 2 GiB CMA 内存。
2. **端口迁移防踩坑（`bridge.cpp` 哈希缓冲区上限）**：
   - 0.8B 时代的 `bridge.cpp` 第 17 行写死了 `size > 8*1024*1024` 抛错保护；而 4B 单个 `.w.bin` 为 **`9.375 MiB`（`9,830,400 B`）**，迁移 4B 加载器时请将该上限放宽至 `>= 16 MiB`。

## 3. 文件清单与本地复现

- `export_w4a8_4b.py`：纯 Python + NumPy 打包脚本（流式逐张量读取 safetensors，低内存占用）
- `manifest.json`：完整 108 组 `A_W4A8_SIDECAR_V1` 清单（含每个 `.w.bin` / `.sw.bin` 与源张量的 SHA-256）
- `export_summary.json`：打包校验摘要

```bash
# 本地离线位级自检（无需 GPU / 无需下载模型）
python export_w4a8_4b.py --self-test
```

## 4. 二进制权重下载地址（Hugging Face 组织共享库）
- **组织共享独立仓库（推荐合作者直接拉取）**：  
  `https://huggingface.co/JetsonPatient/kv260-qwen3-4b-w4a8-sidecar-20261206`（私有仓库，平铺存放全部 216 个 `.w.bin`/`.sw.bin` + `manifest.json` + `export_summary.json`）
  ```bash
  huggingface-cli download JetsonPatient/kv260-qwen3-4b-w4a8-sidecar-20261206 --local-dir ./sidecar_4b_v1
  ```
- **同源校验**：仓库内 `manifest.json` SHA-256 与本目录完全一致（`ec199f8a5c74451a41a6618bb5e5654abd36996f0a2920fb5203218b58848e06`）。
