# Qwen3-4B (FFN7680) W4A8 Fake Quantization Verification (`2026-12-06`)

本目录归档了 KV260 部署剪枝版 `Qwen3-4B`（宽度 `7680`）阶段 0 任务 **`[0-B1] W4A8 假量化精度排雷`** 的全部可复现脚本、Colab 笔记本与轻量实测结果。

- **合作者速读总结文档**：见仓库根目录 [`docs/KV260_QWEN3_4B_W4A8_FAKEQUANT_SUMMARY_20261206.md`](../../docs/KV260_QWEN3_4B_W4A8_FAKEQUANT_SUMMARY_20261206.md)
- **推荐定稿配置**：`skip_down_6_16_34_L35full`（102/108 MLP 矩阵上 FPGA，仅 `L6/L16/L34` 的 `down_proj` 及 `L35` 整层 MLP 留 CPU，FPGA 权重总内存降至 `1,016.02 MiB`）

## 目录结构

```text
qwen3_4b/w4a8_fakequant_20261206/
├── README.md
├── scripts/
│   ├── run_w4a8_fakequant.py        # 完整 SP_W4A8_128x32_V1 假量化、离群值诊断与 792 轮评测脚本
│   ├── run_ablation_fast.py         # 4 套敏感层保底 / SmoothQuant 极速消融横评脚本
│   ├── submit_hf_job.py             # 带硬预算超时锁的 HF Jobs (1x L4) 提交脚本
│   └── kv260_w4a8_colab.ipynb       # Google Colab 直拉一键运行笔记本
└── results/
    ├── all108_baseline/             # 全量 108/108 矩阵 792 轮实测结果与 BF16 差异样本
    │   ├── w4a8_config.json
    │   ├── w4a8_metrics_summary.json
    │   ├── bf16_vs_w4a8_diff_samples.json
    │   ├── w4a8_fakequant_traffic_light_probe.jsonl
    │   ├── w4a8_fakequant_dev.jsonl
    │   └── w4a8_fakequant_regression.jsonl
    └── ablation_4way/               # 4 方案 101 轮高危题消融横评结果
        ├── ablation_summary.json
        ├── skip_down_16_35_records.json
        ├── skip_down_6_16_34_35_records.json
        ├── skip_down_6_16_34_L35full_records.json
        └── smoothquant_a05_all108_records.json
```

## 快速复现

1. **本地离线数学自检（无需 GPU / 无需下载模型）**：
   ```bash
   python scripts/run_w4a8_fakequant.py --self-test
   ```
2. **Google Colab（推荐 L4 GPU）**：直接上传 `scripts/kv260_w4a8_colab.ipynb`，在 Colab Secrets 中配置 `HF_TOKEN` 后顺序运行即可。
3. **Hugging Face Jobs（1x L4，约 USD 0.27/轮）**：
   ```bash
   # 复现推荐方案 ③（102/108 上 FPGA）全量 792 轮（预算硬上限 USD 0.60）
   python scripts/submit_hf_job.py --budget-usd 0.60 --skip-layers 35 --skip-down-layers 6,16,34 --upload-prefix artifacts/kv260_w4a8_skip6_16_34_L35
   ```
