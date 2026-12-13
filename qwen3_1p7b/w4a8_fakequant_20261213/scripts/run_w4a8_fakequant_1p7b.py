#!/usr/bin/env python3
"""KV260 Qwen3-1.7B (28L, H=2048, FFN=6144) PyTorch W4A8 Fake Quantization & Layer Sensitivity Profiling.

Strictly aligns with:
1. KV260 1.7B fused MLP kernel `w4a8_mlp_1p7b.xo` (`SP_W4A8_128x32_V1`):
   - Whole-layer offload granularity (`--skip-layers` skips entire MLP layer: gate + up + down).
   - Symmetric W4 per-group along K (group_size=128 -> 16 groups for 2048, 48 groups for 6144):
     sw = absmax / 7.0 (FP32, 1.0 when absmax == 0), round-to-nearest-even (`torch.round`),
     clamped to [-7, 7] (reserved -8 / 0x8 strictly forbidden).
   - Symmetric dynamic per-token A8 at both fused-kernel activation boundaries:
     (a) MLP input (2048-dim, shared by gate_proj & up_proj),
     (b) down_proj input (6144-dim after SwiGLU),
     sx = absmax / 127.0 (FP32, 1.0 when absmax == 0), round-to-nearest-even, clamped to [-127, 127].
   - Non-MLP layers (Attention q/k/v/o, RMSNorm, tied embed_tokens/lm_head) remain in BF16.
2. Qwen3-1.7B non-thinking evaluation protocol (`worker.py` in `Mokuyou06/jetson-patient-qwen3-1p7b-v2-concise-tl-20261213`):
   - `enable_thinking=False`, greedy decoding (`do_sample=False`), `max_new_tokens=128`, `board_cap=96`.
   - Tracks `nonempty_natural_end`, `within_96_tokens_natural_end`, `think_tag_leak_count` (151667/151668/<think>).
   - Multi-turn history stitches the W4A8 model's own generated answers.
   - Paired comparison against `artifacts/evaluations/trained_qwen3_1p7b_BF16_*.jsonl`.
"""

from __future__ import annotations

import argparse
import gc
import json
import math
import os
import random
import re
import time
from pathlib import Path
from typing import Any

DEFAULT_REPO_ID = "Mokuyou06/jetson-patient-qwen3-1p7b-v2-concise-tl-20261213"
DEFAULT_REVISION = "3fde3382fe550837c8daee89e84d58da69c4b7ea"
DEFAULT_MODEL_SUBFOLDER = "artifacts/merged_bf16"
DEFAULT_BASELINE_PREFIX = "trained_qwen3_1p7b_BF16"
DEFAULT_SPLITS = ("traffic_light_probe", "dev", "regression")

EXPECTED_LAYERS = 28
EXPECTED_HIDDEN = 2048
EXPECTED_FFN = 6144
LAYER_FUSED_MIB = 19.125  # 3 * (2048*6144/2 + 2048*48*4) / 1024^2 = 19.125 MiB per fused layer

THINK_TOKEN_ID = 151667
END_THINK_TOKEN_ID = 151668

NUM_REGEX = re.compile(r"[0-9]+(?:\.[0-9]+)?|[零一二两三四五六七八九十百千万半几]+")
NEG_MARKERS = ("没有", "没", "不", "不是", "未", "否认", "不清楚", "不知道", "没留意", "没问过")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    ]


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def parse_layer_set(spec: str) -> set[int]:
    if not spec or not spec.strip():
        return set()
    return {int(item.strip()) for item in spec.split(",") if item.strip()}


def get_hf_token() -> str | None:
    for env_key in ("HF_TOKEN", "HUGGINGFACE_HUB_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    try:
        from google.colab import userdata  # type: ignore

        val = userdata.get("HF_TOKEN")
        if val:
            return val.strip()
    except Exception:
        pass
    tok_path = Path.home() / ".cache" / "huggingface" / "token"
    if tok_path.is_file():
        return tok_path.read_text(encoding="utf-8").strip() or None
    return None


# ---------------------------------------------------------------------------
# Offline NumPy self-test for 1.7B SP_W4A8_128x32_V1 math
# ---------------------------------------------------------------------------
def _self_test_numpy() -> None:
    import numpy as np

    rng = np.random.default_rng(20261213)
    # Verify ties-to-even: 0.5 -> 0, 1.5 -> 2, 2.5 -> 2, -2.5 -> -2
    ties = np.array([0.5, 1.5, 2.5, -2.5], dtype=np.float32)
    assert np.array_equal(np.rint(ties), np.array([0.0, 2.0, 2.0, -2.0], dtype=np.float32))

    # Verify exact 1.7B shapes: gate/up [6144, 2048] (16 groups) & down [2048, 6144] (48 groups)
    for label, n_out, k_in in [("gate_up_1p7b", 6144, 2048), ("down_1p7b", 2048, 6144)]:
        assert n_out % 32 == 0 and k_in % 128 == 0
        # Use 64 output rows slice to keep self-test instant while checking full K group count
        w = rng.normal(0.0, 0.2, size=(64, k_in)).astype(np.float32)
        w[0, :128] = 0.0
        g_cnt = k_in // 128
        wg = w.reshape(64, g_cnt, 128)
        absmax = np.max(np.abs(wg), axis=-1, keepdims=True)
        sw = np.where(absmax == 0.0, 1.0, absmax / 7.0).astype(np.float32)
        qw = np.clip(np.rint(wg / sw), -7.0, 7.0).astype(np.int8)
        assert sw[0, 0, 0] == 1.0
        assert int(qw.min()) >= -7 and int(qw.max()) <= 7
        assert not np.any(qw == -8), "Reserved 0x8 (-8) must never appear"

        x = rng.normal(0.0, 1.2, size=(4, k_in)).astype(np.float32)
        x[2, :] = 0.0
        x_absmax = np.max(np.abs(x), axis=-1, keepdims=True)
        sx = np.where(x_absmax == 0.0, 1.0, x_absmax / 127.0).astype(np.float32)
        qx = np.clip(np.rint(x / sx), -127.0, 127.0).astype(np.int8)
        assert sx[2, 0] == 1.0
        assert int(qx.min()) >= -127 and int(qx.max()) <= 127

        w_hat = (qw.astype(np.float32) * sw).reshape(64, k_in)
        x_hat = qx.astype(np.float32) * sx
        y_fake = x_hat @ w_hat.T

        y_hw = np.zeros((4, 64), dtype=np.float32)
        for g in range(g_cnt):
            acc_i32 = qx[:, g * 128 : (g + 1) * 128].astype(np.int32) @ qw[:, g, :].astype(np.int32).T
            y_hw += (acc_i32.astype(np.float32) * sw[:, g, 0][None, :]) * sx
        max_diff = float(np.max(np.abs(y_fake - y_hw)))
        assert max_diff < 5e-4, f"{label} FP32 order mismatch: {max_diff}"
        print(f"[SELF-TEST OK] {label} (K={k_in}, groups={g_cnt}): max_diff={max_diff:.2e}")

    # Verify per-layer fused weight memory = 19.125 MiB (28 layers = 535.5 MiB)
    w_bytes_per_proj = 2048 * 6144 // 2  # 6,291,456 B (6.0 MiB)
    sw_bytes_per_proj = 2048 * (6144 // 128) * 4  # 393,216 B (0.375 MiB), same for 6144x2048 & 2048x6144
    layer_bytes = 3 * (w_bytes_per_proj + sw_bytes_per_proj)
    assert abs(layer_bytes / (1024 * 1024) - LAYER_FUSED_MIB) < 1e-6
    print(f"[SELF-TEST OK] 1.7B fused layer size = {layer_bytes:,} B ({LAYER_FUSED_MIB:.3f} MiB), 28L = {28 * LAYER_FUSED_MIB:.1f} MiB")


# ---------------------------------------------------------------------------
# PyTorch SP_W4A8_128x32_V1 Fake Quantization
# ---------------------------------------------------------------------------
def quantize_weight_w4_sym_group(weight: "torch.Tensor", group_size: int = 128) -> tuple["torch.Tensor", dict[str, float]]:
    import torch

    orig_dtype = weight.dtype
    n_out, k_in = weight.shape
    if k_in % group_size != 0:
        raise ValueError(f"Weight K={k_in} is not divisible by group_size={group_size}")

    w_orig = weight.detach().to(torch.float32)
    wf = w_orig.view(n_out, k_in // group_size, group_size)
    absmax = wf.abs().amax(dim=-1, keepdim=True)
    zero_groups = int((absmax == 0).sum().item())
    scale = torch.where(absmax == 0, torch.ones_like(absmax), absmax / 7.0)
    q = torch.round(wf / scale).clamp(-7.0, 7.0)
    if bool((q < -7.0).any() or (q > 7.0).any()):
        raise RuntimeError("Weight quantization produced out-of-range code (reserved 0x8 check failed)")

    deq = (q * scale).view(n_out, k_in)
    diff = deq - w_orig
    mse = float(torch.mean(diff * diff).item())
    rel_l2 = float(torch.linalg.norm(diff).item() / max(torch.linalg.norm(w_orig).item(), 1e-12))
    max_err = float(diff.abs().max().item())
    return deq.to(orig_dtype), {
        "zero_groups": zero_groups,
        "mse": round(mse, 9),
        "rel_l2_err": round(rel_l2, 6),
        "max_abs_err": round(max_err, 6),
    }


def fake_quant_activation_a8_dynamic(x: "torch.Tensor") -> "torch.Tensor":
    import torch

    orig_dtype = x.dtype
    xf = x.to(torch.float32)
    absmax = xf.abs().amax(dim=-1, keepdim=True)
    scale = torch.where(absmax == 0, torch.ones_like(absmax), absmax / 127.0)
    q = torch.round(xf / scale).clamp(-127.0, 127.0)
    return (q * scale).to(orig_dtype)


# ---------------------------------------------------------------------------
# Full 28-Layer Activation Outlier + Output Distortion Profiling
# ---------------------------------------------------------------------------
def profile_all_28_layers(
    model: Any,
    tokenizer: Any,
    train_path: Path,
    calib_samples: int = 256,
    output_err_samples: int = 32,
    calib_seed: int = 42,
    group_size: int = 128,
) -> dict[str, Any]:
    """Profile activation outliers (256 train samples) AND exact single-layer W4A8 MLP output distortion (32 samples)."""
    import torch
    import torch.nn.functional as F

    train_rows = read_jsonl(train_path)
    rng = random.Random(calib_seed)
    n_samples = min(calib_samples, len(train_rows))
    chosen = rng.sample(train_rows, n_samples)

    # Precompute W4 fake-quantized weights temporarily on GPU/CPU? Keep on CPU until needed or compute per-layer directly!
    # For 1.7B (28 layers), measuring single-layer W4A8 output distortion on 32 samples takes < 15s total.
    num_layers = len(model.model.layers)
    layer_stats: list[dict[str, Any]] = []
    for i in range(num_layers):
        layer_stats.append(
            {
                "layer": i,
                "mlp_in": {
                    "ch_max": None,
                    "global_absmax": 0.0,
                    "sq_sum": 0.0,
                    "elem_count": 0,
                    "row_max_sum": 0.0,
                    "tokens": 0,
                    "row_max_samples": [],
                },
                "down_in": {
                    "ch_max": None,
                    "global_absmax": 0.0,
                    "sq_sum": 0.0,
                    "elem_count": 0,
                    "row_max_sum": 0.0,
                    "tokens": 0,
                    "row_max_samples": [],
                },
                "mlp_out_err_sq": 0.0,
                "mlp_out_ref_sq": 0.0,
                "mlp_out_tokens": 0,
            }
        )

    # Precompute W4 weight metrics & temporary dequantized W4 weights on GPU for fast single-layer output error check
    print(f"[profile] Precomputing W4 weight error across all {num_layers} layers ...", flush=True)
    w_metrics_by_layer: list[dict[str, Any]] = []
    w4_cache: list[tuple[torch.Tensor, torch.Tensor, torch.Tensor]] = []
    for i, layer in enumerate(model.model.layers):
        wg, mg = quantize_weight_w4_sym_group(layer.mlp.gate_proj.weight.data, group_size)
        wu, mu = quantize_weight_w4_sym_group(layer.mlp.up_proj.weight.data, group_size)
        wd, md = quantize_weight_w4_sym_group(layer.mlp.down_proj.weight.data, group_size)
        w_metrics_by_layer.append({"gate_proj": mg, "up_proj": mu, "down_proj": md})
        w4_cache.append((wg.cpu(), wu.cpu(), wd.cpu()))

    hooks = []
    active_sample_idx = {"idx": 0}

    def update_act_bucket(bucket: dict[str, Any], x: "torch.Tensor") -> None:
        x2d = x.detach().to(torch.float32).reshape(-1, x.shape[-1])
        ch_max = x2d.abs().amax(dim=0).cpu()
        row_max = x2d.abs().amax(dim=-1)
        if bucket["ch_max"] is None:
            bucket["ch_max"] = ch_max
        else:
            bucket["ch_max"] = torch.maximum(bucket["ch_max"], ch_max)
        gmax = float(ch_max.max().item())
        if gmax > bucket["global_absmax"]:
            bucket["global_absmax"] = gmax
        bucket["sq_sum"] += float((x2d * x2d).sum().item())
        bucket["elem_count"] += int(x2d.numel())
        bucket["row_max_sum"] += float(row_max.sum().item())
        bucket["tokens"] += int(x2d.shape[0])
        if len(bucket["row_max_samples"]) < 4096:
            step = max(1, row_max.numel() // 32)
            bucket["row_max_samples"].extend(row_max[::step].cpu().tolist())

    def make_mlp_hook(layer_idx: int):
        def _fwd_hook(mod, inputs, output):
            x = inputs[0]
            update_act_bucket(layer_stats[layer_idx]["mlp_in"], x)
            if active_sample_idx["idx"] <= output_err_samples:
                # Exact single-layer W4A8 fused MLP reference vs BF16 output
                wg_c, wu_c, wd_c = w4_cache[layer_idx]
                dev = x.device
                xq = fake_quant_activation_a8_dynamic(x)
                g_out = F.linear(xq, wg_c.to(dev))
                u_out = F.linear(xq, wu_c.to(dev))
                mid = F.silu(g_out) * u_out
                mid_q = fake_quant_activation_a8_dynamic(mid)
                y_w4a8 = F.linear(mid_q, wd_c.to(dev))
                diff = (y_w4a8.to(torch.float32) - output.detach().to(torch.float32))
                ref = output.detach().to(torch.float32)
                layer_stats[layer_idx]["mlp_out_err_sq"] += float((diff * diff).sum().item())
                layer_stats[layer_idx]["mlp_out_ref_sq"] += float((ref * ref).sum().item())
                layer_stats[layer_idx]["mlp_out_tokens"] += int(x.reshape(-1, x.shape[-1]).shape[0])

        return _fwd_hook

    def make_down_pre_hook(layer_idx: int):
        def _pre_hook(_mod, inputs):
            update_act_bucket(layer_stats[layer_idx]["down_in"], inputs[0])

        return _pre_hook

    for i, layer in enumerate(model.model.layers):
        hooks.append(layer.mlp.register_forward_hook(make_mlp_hook(i)))
        hooks.append(layer.mlp.down_proj.register_forward_pre_hook(make_down_pre_hook(i)))

    t0 = time.monotonic()
    with torch.inference_mode():
        for idx, row in enumerate(chosen, start=1):
            active_sample_idx["idx"] = idx
            text = tokenizer.apply_chat_template(
                row["prompt"] + row["completion"],
                tokenize=False,
                add_generation_prompt=False,
                enable_thinking=False,
            )
            enc = tokenizer(text, return_tensors="pt", truncation=True, max_length=2048).to(model.device)
            _ = model(**enc, use_cache=False)
            if idx % 64 == 0 or idx == n_samples:
                print(f"[profile] {idx}/{n_samples} train samples ({time.monotonic() - t0:.1f}s)", flush=True)

    for h in hooks:
        h.remove()
    del w4_cache
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()

    def finalize_bucket(b: dict[str, Any]) -> dict[str, Any]:
        ch_max = b["ch_max"]
        ch_median = float(ch_max.median().item()) if ch_max is not None else 1.0
        gmax = float(b["global_absmax"])
        rms = math.sqrt(b["sq_sum"] / max(1, b["elem_count"]))
        sorted_rm = sorted(b["row_max_samples"])
        p99 = sorted_rm[int(0.99 * (len(sorted_rm) - 1))] if sorted_rm else gmax
        return {
            "global_absmax": round(gmax, 6),
            "p99_row_absmax": round(float(p99), 6),
            "mean_row_absmax": round(b["row_max_sum"] / max(1, b["tokens"]), 6),
            "rms": round(rms, 6),
            "max_over_rms": round(gmax / max(rms, 1e-6), 3),
            "channel_peak_to_median": round(gmax / max(ch_median, 1e-6), 3),
            "tokens_seen": b["tokens"],
        }

    per_layer_records: list[dict[str, Any]] = []
    for i in range(num_layers):
        st = layer_stats[i]
        mlp_in_s = finalize_bucket(st["mlp_in"])
        down_in_s = finalize_bucket(st["down_in"])
        out_rel_l2 = math.sqrt(st["mlp_out_err_sq"] / max(st["mlp_out_ref_sq"], 1e-12))
        per_layer_records.append(
            {
                "layer": i,
                "mlp_in_gate_up": mlp_in_s,
                "down_in": down_in_s,
                "weight_quant_error": w_metrics_by_layer[i],
                "mlp_output_w4a8_rel_l2_err": round(out_rel_l2, 6),
                "mlp_output_err_tokens": st["mlp_out_tokens"],
            }
        )

    top5_by_output_err = sorted(per_layer_records, key=lambda d: d["mlp_output_w4a8_rel_l2_err"], reverse=True)[:5]
    top5_by_down_absmax = sorted(per_layer_records, key=lambda d: d["down_in"]["global_absmax"], reverse=True)[:5]
    top5_by_down_peak_ratio = sorted(per_layer_records, key=lambda d: d["down_in"]["channel_peak_to_median"], reverse=True)[:5]
    top5_by_mlp_in_absmax = sorted(per_layer_records, key=lambda d: d["mlp_in_gate_up"]["global_absmax"], reverse=True)[:5]

    return {
        "calib_source": "input/train.jsonl",
        "calib_samples": n_samples,
        "output_err_samples": min(output_err_samples, n_samples),
        "calib_seed": calib_seed,
        "num_layers": num_layers,
        "top5_sensitive_by_mlp_output_rel_l2": [
            {
                "layer": d["layer"],
                "mlp_output_w4a8_rel_l2_err": d["mlp_output_w4a8_rel_l2_err"],
                "down_absmax": d["down_in"]["global_absmax"],
                "down_peak_to_median": d["down_in"]["channel_peak_to_median"],
                "mlp_in_absmax": d["mlp_in_gate_up"]["global_absmax"],
            }
            for d in top5_by_output_err
        ],
        "top5_by_down_absmax": [
            {
                "layer": d["layer"],
                "global_absmax": d["down_in"]["global_absmax"],
                "p99_row_absmax": d["down_in"]["p99_row_absmax"],
                "mean_row_absmax": d["down_in"]["mean_row_absmax"],
                "channel_peak_to_median": d["down_in"]["channel_peak_to_median"],
                "mlp_output_w4a8_rel_l2_err": d["mlp_output_w4a8_rel_l2_err"],
            }
            for d in top5_by_down_absmax
        ],
        "top5_by_down_peak_to_median": [
            {
                "layer": d["layer"],
                "channel_peak_to_median": d["down_in"]["channel_peak_to_median"],
                "global_absmax": d["down_in"]["global_absmax"],
                "mlp_output_w4a8_rel_l2_err": d["mlp_output_w4a8_rel_l2_err"],
            }
            for d in top5_by_down_peak_ratio
        ],
        "top5_by_mlp_in_absmax": [
            {
                "layer": d["layer"],
                "global_absmax": d["mlp_in_gate_up"]["global_absmax"],
                "mean_row_absmax": d["mlp_in_gate_up"]["mean_row_absmax"],
                "channel_peak_to_median": d["mlp_in_gate_up"]["channel_peak_to_median"],
            }
            for d in top5_by_mlp_in_absmax
        ],
        "layers": per_layer_records,
    }


def apply_w4a8_whole_layer(
    model: Any,
    group_size: int = 128,
    skip_layers: set[int] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Apply exact SP_W4A8_128x32_V1 fused-MLP fake quantization at whole-layer granularity."""
    import torch

    skip_layers = skip_layers or set()
    hooks: list[Any] = []
    offloaded_layers: list[int] = []
    skipped_layers_sorted: list[int] = []
    quantized_linears = 0

    for layer_idx, layer in enumerate(model.model.layers):
        if layer_idx in skip_layers:
            skipped_layers_sorted.append(layer_idx)
            continue

        offloaded_layers.append(layer_idx)
        with torch.no_grad():
            for proj_name in ("gate_proj", "up_proj", "down_proj"):
                mod = getattr(layer.mlp, proj_name)
                q_w, _ = quantize_weight_w4_sym_group(mod.weight.data, group_size=group_size)
                mod.weight.data.copy_(q_w)
                quantized_linears += 1

        # Two A8 boundaries per fused MLP layer: shared MLP input (2048) & down_proj input (6144)
        hooks.append(
            layer.mlp.register_forward_pre_hook(
                lambda _m, inp: (fake_quant_activation_a8_dynamic(inp[0]),) + inp[1:]
            )
        )
        hooks.append(
            layer.mlp.down_proj.register_forward_pre_hook(
                lambda _m, inp: (fake_quant_activation_a8_dynamic(inp[0]),) + inp[1:]
            )
        )

    return hooks, {
        "granularity": "whole_layer_fused_mlp",
        "total_layers": len(model.model.layers),
        "offloaded_layer_count": len(offloaded_layers),
        "offloaded_layers": offloaded_layers,
        "skipped_layers": skipped_layers_sorted,
        "quantized_linear_count": quantized_linears,
        "active_a8_hook_count": len(hooks),
        "fpga_fused_weight_mib": round(len(offloaded_layers) * LAYER_FUSED_MIB, 3),
        "embed_and_lm_head_protected": True,
        "rmsnorm_and_attention_protected": True,
    }


def compute_completion_loss(
    model: Any,
    tokenizer: Any,
    dev_loss_path: Path,
    max_rows: int = 64,
    max_length: int = 2048,
) -> dict[str, Any]:
    import torch

    if not dev_loss_path.is_file():
        return {"evaluated": False}
    data = read_jsonl(dev_loss_path)[:max_rows]
    total_nll = 0.0
    total_tokens = 0
    t0 = time.monotonic()
    with torch.inference_mode():
        for row in data:
            prompt_ids = tokenizer.apply_chat_template(
                row["prompt"], tokenize=True, add_generation_prompt=True, enable_thinking=False
            )
            full_ids = tokenizer.apply_chat_template(
                row["prompt"] + row["completion"], tokenize=True, add_generation_prompt=False, enable_thinking=False
            )
            if len(full_ids) > max_length or len(full_ids) <= len(prompt_ids):
                continue
            input_ids = torch.tensor([full_ids], dtype=torch.long, device=model.device)
            labels = torch.tensor(
                [[-100] * len(prompt_ids) + full_ids[len(prompt_ids) :]],
                dtype=torch.long,
                device=model.device,
            )
            out = model(input_ids=input_ids, labels=labels, use_cache=False)
            n_comp = len(full_ids) - len(prompt_ids)
            total_nll += float(out.loss.item()) * n_comp
            total_tokens += n_comp

    avg_nll = total_nll / max(1, total_tokens)
    return {
        "evaluated": True,
        "rows": len(data),
        "completion_tokens": total_tokens,
        "completion_loss": round(avg_nll, 6),
        "completion_ppl": round(math.exp(min(avg_nll, 20.0)), 4),
        "seconds": round(time.monotonic() - t0, 2),
    }


# ---------------------------------------------------------------------------
# Protocol-identical Greedy Multi-turn Evaluation (matches 1.7B worker.py)
# ---------------------------------------------------------------------------
def run_evaluation_suite(
    model: Any,
    tokenizer: Any,
    work_dir: Path,
    out_dir: Path,
    splits: tuple[str, ...] = DEFAULT_SPLITS,
    max_new_tokens: int = 128,
    board_cap: int = 96,
    on_split_done: Any = None,
) -> dict[str, Any]:
    import torch

    stop_ids = [tokenizer.eos_token_id]
    if tokenizer.pad_token_id is not None and tokenizer.pad_token_id not in stop_ids:
        stop_ids.append(tokenizer.pad_token_id)

    summaries: dict[str, Any] = {}
    for split in splits:
        plan_file = work_dir / "input" / f"{split}_plans.jsonl"
        if not plan_file.is_file():
            print(f"[eval] Skipping missing split: {plan_file}", flush=True)
            continue
        plans = read_jsonl(plan_file)
        dest = out_dir / f"w4a8_fakequant_{split}.jsonl"
        dest.parent.mkdir(parents=True, exist_ok=True)
        planned_turns = sum(len(p["turns"]) for p in plans)
        count = ok = ok_96 = think_leaks = total_tokens = 0
        split_t0 = time.monotonic()

        with dest.open("w", encoding="utf-8") as stream:
            for plan in plans:
                history = [{"role": "system", "content": plan["system"]}]
                for turn in plan["turns"]:
                    history.append({"role": "user", "content": turn["user"]})
                    t0 = time.monotonic()
                    batch = tokenizer.apply_chat_template(
                        history,
                        tokenize=True,
                        add_generation_prompt=True,
                        enable_thinking=False,
                        return_tensors="pt",
                        return_dict=True,
                    ).to(model.device)
                    prompt_len = int(batch["input_ids"].shape[1])
                    if prompt_len + max_new_tokens > 2048:
                        raise ValueError(
                            f"Evaluation context would be truncated: {plan['question_id']} T{turn['turn']} ({prompt_len}+{max_new_tokens}>2048)"
                        )
                    with torch.inference_mode():
                        output = model.generate(
                            **batch,
                            do_sample=False,
                            temperature=None,
                            top_p=None,
                            top_k=None,
                            max_new_tokens=max_new_tokens,
                            max_time=60,
                            eos_token_id=stop_ids,
                            pad_token_id=tokenizer.pad_token_id,
                        )
                    suffix = output[0, prompt_len:].tolist()
                    raw_decoded = tokenizer.decode(suffix, skip_special_tokens=False)
                    contains_think = (
                        THINK_TOKEN_ID in suffix
                        or END_THINK_TOKEN_ID in suffix
                        or "<think>" in raw_decoded
                        or "</think>" in raw_decoded
                    )
                    ended = any(eid in suffix for eid in stop_ids)
                    would_trunc_96 = len(suffix) > board_cap and not any(eid in suffix[:board_cap] for eid in stop_ids)
                    answer = tokenizer.decode(suffix, skip_special_tokens=True).strip()

                    record = {
                        "question_id": plan["question_id"],
                        "case_id": plan["case_id"],
                        "turn": turn["turn"],
                        "user": turn["user"],
                        **({"zone": plan["zone"]} if "zone" in plan else {}),
                        "answer": answer,
                        "ended": ended,
                        "tokens": len(suffix),
                        "would_truncate_at_96": would_trunc_96,
                        "contains_think_tag": contains_think,
                        "seconds": round(time.monotonic() - t0, 3),
                    }
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                    stream.flush()
                    history.append({"role": "assistant", "content": answer})

                    count += 1
                    total_tokens += len(suffix)
                    if ended and answer:
                        ok += 1
                        if not would_trunc_96:
                            ok_96 += 1
                    think_leaks += int(contains_think)
                    if count % 50 == 0 or count == planned_turns:
                        print(
                            f"[eval:{split}] {count}/{planned_turns} | ended={ok}/{count} | <=96={ok_96}/{count} | think_leak={think_leaks} | {time.monotonic() - split_t0:.1f}s",
                            flush=True,
                        )

        summaries[split] = {
            "planned": planned_turns,
            "recorded": count,
            "nonempty_natural_end": ok,
            "natural_end_rate": round(ok / max(1, count), 4),
            "within_96_tokens_natural_end": ok_96,
            "within_96_rate": round(ok_96 / max(1, count), 4),
            "think_tag_leak_count": think_leaks,
            "avg_tokens": round(total_tokens / max(1, count), 2),
            "elapsed_seconds": round(time.monotonic() - split_t0, 2),
            "output_file": dest.name,
            "semantically_graded": False,
        }
        write_json(out_dir / f"w4a8_fakequant_{split}.summary.json", summaries[split])
        if on_split_done is not None:
            on_split_done(split, summaries[split])
    return summaries


# ---------------------------------------------------------------------------
# Paired Comparison vs trained_qwen3_1p7b_BF16_*.jsonl
# ---------------------------------------------------------------------------
def _char_jaccard(a: str, b: str) -> float:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 1.0
    return len(sa & sb) / max(1, len(sa | sb))


def _norm_edit_distance(a: str, b: str) -> float:
    if a == b:
        return 0.0
    la, lb = len(a), len(b)
    if la == 0 or lb == 0:
        return 1.0
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * lb
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev = curr
    return prev[lb] / max(la, lb)


def _has_repetition_loop(text: str) -> bool:
    if len(text) < 40:
        return False
    for k in (6, 10, 16):
        tail = text[-k:]
        if text.count(tail) >= 3:
            return True
    return False


def compare_with_bf16_baseline(
    work_dir: Path,
    out_dir: Path,
    splits: tuple[str, ...] = DEFAULT_SPLITS,
    baseline_prefix: str = DEFAULT_BASELINE_PREFIX,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    comparison: dict[str, Any] = {}
    flagged_samples: list[dict[str, Any]] = []

    for split in splits:
        bf16_path = work_dir / "artifacts" / "evaluations" / f"{baseline_prefix}_{split}.jsonl"
        w4a8_path = out_dir / f"w4a8_fakequant_{split}.jsonl"
        if not bf16_path.is_file() or not w4a8_path.is_file():
            print(f"[compare] Missing pair for {split}: {bf16_path.is_file()} / {w4a8_path.is_file()}", flush=True)
            continue

        bf16_map = {(r["question_id"], r["turn"]): r for r in read_jsonl(bf16_path)}
        w4a8_rows = read_jsonl(w4a8_path)

        paired = exact = new_trunc = new_trunc_96 = new_empty = new_rep = new_think = 0
        num_diff_cnt = neg_diff_cnt = 0
        bf16_tokens = w4a8_tokens = 0
        jac_sum = ned_sum = 0.0
        sim_buckets = {"exact": 0, "high_ge_0.8": 0, "mid_0.5_0.8": 0, "low_lt_0.5": 0}
        split_diffs: list[dict[str, Any]] = []

        for wr in w4a8_rows:
            br = bf16_map.get((wr["question_id"], wr["turn"]))
            if br is None:
                continue
            paired += 1
            ba = br["answer"].strip()
            wa = wr["answer"].strip()
            bf16_tokens += int(br.get("tokens", 0))
            w4a8_tokens += int(wr.get("tokens", 0))

            jac = _char_jaccard(ba, wa)
            ned = _norm_edit_distance(ba, wa)
            jac_sum += jac
            ned_sum += ned

            if ba == wa:
                exact += 1
                sim_buckets["exact"] += 1
            elif jac >= 0.8:
                sim_buckets["high_ge_0.8"] += 1
            elif jac >= 0.5:
                sim_buckets["mid_0.5_0.8"] += 1
            else:
                sim_buckets["low_lt_0.5"] += 1

            b_ended = bool(br.get("ended", False))
            w_ended = bool(wr.get("ended", False))
            b_t96 = bool(br.get("would_truncate_at_96", False))
            w_t96 = bool(wr.get("would_truncate_at_96", False))
            b_think = bool(br.get("contains_think_tag", False))
            w_think = bool(wr.get("contains_think_tag", False))

            if b_ended and not w_ended:
                new_trunc += 1
            if not b_t96 and w_t96:
                new_trunc_96 += 1
            if not b_think and w_think:
                new_think += 1
            if ba and not wa:
                new_empty += 1

            w_rep = _has_repetition_loop(wa)
            b_rep = _has_repetition_loop(ba)
            if w_rep and not b_rep:
                new_rep += 1

            num_diff = set(NUM_REGEX.findall(ba)) != set(NUM_REGEX.findall(wa))
            neg_diff = any(m in ba for m in NEG_MARKERS) != any(m in wa for m in NEG_MARKERS)
            num_diff_cnt += int(num_diff)
            neg_diff_cnt += int(neg_diff)

            if ba != wa:
                severity = (
                    (6 if (not b_think and w_think) else 0)
                    + (5 if (ba and not wa) else 0)
                    + (4 if (b_ended and not w_ended) else 0)
                    + (4 if (w_rep and not b_rep) else 0)
                    + (3 if (not b_t96 and w_t96) else 0)
                    + (2 if num_diff else 0)
                    + (2 if neg_diff else 0)
                    + ned
                )
                split_diffs.append(
                    {
                        "split": split,
                        "question_id": wr["question_id"],
                        "case_id": wr["case_id"],
                        "turn": wr["turn"],
                        **({"zone": wr["zone"]} if "zone" in wr else {}),
                        "user": wr["user"],
                        "bf16_answer": ba,
                        "w4a8_answer": wa,
                        "bf16_ended": b_ended,
                        "w4a8_ended": w_ended,
                        "would_truncate_at_96": w_t96,
                        "contains_think_tag": w_think,
                        "char_jaccard": round(jac, 3),
                        "norm_edit_dist": round(ned, 3),
                        "num_diff": num_diff,
                        "neg_diff": neg_diff,
                        "new_truncation": bool(b_ended and not w_ended),
                        "new_rep_loop": bool(w_rep and not b_rep),
                        "severity": round(severity, 3),
                    }
                )

        comparison[split] = {
            "paired_turns": paired,
            "exact_match_count": exact,
            "exact_match_rate": round(exact / max(1, paired), 4),
            "similarity_buckets": sim_buckets,
            "avg_char_jaccard": round(jac_sum / max(1, paired), 4),
            "avg_norm_edit_dist": round(ned_sum / max(1, paired), 4),
            "bf16_avg_tokens": round(bf16_tokens / max(1, paired), 2),
            "w4a8_avg_tokens": round(w4a8_tokens / max(1, paired), 2),
            "incremental_new_truncations_128": new_trunc,
            "incremental_new_truncations_96": new_trunc_96,
            "incremental_think_leaks": new_think,
            "new_empty_answers": new_empty,
            "new_repetition_loops": new_rep,
            "numeric_token_diff_turns": num_diff_cnt,
            "negation_marker_flip_turns": neg_diff_cnt,
        }

        split_diffs.sort(key=lambda d: d["severity"], reverse=True)
        keep_n = len(split_diffs) if split == "traffic_light_probe" else 20
        flagged_samples.extend(split_diffs[:keep_n])

    return comparison, flagged_samples


def main() -> None:
    parser = argparse.ArgumentParser(
        description="KV260 Qwen3-1.7B PyTorch W4A8 Fake Quantization & 28-Layer Sensitivity Profiling"
    )
    parser.add_argument("--self-test", action="store_true", help="Run offline SP_W4A8 1.7B math self-test and exit")
    parser.add_argument("--repo-id", default=DEFAULT_REPO_ID)
    parser.add_argument("--revision", default=DEFAULT_REVISION)
    parser.add_argument("--work-dir", default="/tmp/kv260_1p7b_work")
    parser.add_argument("--out-dir", default="/tmp/kv260_1p7b_w4a8_out")
    parser.add_argument("--splits", default="traffic_light_probe,dev,regression")
    parser.add_argument("--w-group-size", type=int, default=128)
    parser.add_argument("--skip-layers", default="", help="Whole-layer indices to leave on CPU (e.g. 0,27)")
    parser.add_argument("--calib-samples", type=int, default=256)
    parser.add_argument("--output-err-samples", type=int, default=32)
    parser.add_argument("--calib-seed", type=int, default=42)
    parser.add_argument("--ppl-rows", type=int, default=64)
    parser.add_argument("--upload-repo", default="")
    parser.add_argument("--upload-prefix", default="artifacts/kv260_w4a8_fakequant_1p7b_20261213")
    args = parser.parse_args()

    if args.self_test:
        _self_test_numpy()
        return

    import torch
    from huggingface_hub import HfApi, snapshot_download
    from transformers import AutoModelForCausalLM, AutoTokenizer

    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    hf_token = get_hf_token()
    if not hf_token:
        raise RuntimeError("HF_TOKEN not found.")

    work_dir = Path(args.work_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    splits = tuple(s.strip() for s in args.splits.split(",") if s.strip())
    skip_layers = parse_layer_set(args.skip_layers)

    t_start = time.monotonic()
    print(f"[1/6] Downloading 1.7B BF16 + inputs + baselines from {args.repo_id}@{args.revision[:10]} ...", flush=True)
    snapshot_download(
        repo_id=args.repo_id,
        revision=args.revision,
        token=hf_token,
        local_dir=str(work_dir),
        allow_patterns=[
            f"{DEFAULT_MODEL_SUBFOLDER}/*",
            "input/*",
            f"artifacts/evaluations/{DEFAULT_BASELINE_PREFIX}_*",
        ],
    )

    model_dir = work_dir / DEFAULT_MODEL_SUBFOLDER
    tokenizer = AutoTokenizer.from_pretrained(model_dir, local_files_only=True)
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token

    use_cuda = torch.cuda.is_available()
    bf16_ok = bool(use_cuda and torch.cuda.is_bf16_supported())
    dtype = torch.bfloat16 if bf16_ok else (torch.float16 if use_cuda else torch.float32)
    gpu_name = torch.cuda.get_device_name(0) if use_cuda else "CPU"
    print(f"[2/6] Loading Qwen3-1.7B on {gpu_name} (dtype={dtype}) ...", flush=True)

    model = AutoModelForCausalLM.from_pretrained(
        model_dir,
        dtype=dtype,
        device_map="auto" if use_cuda else None,
        attn_implementation="sdpa",
        local_files_only=True,
    ).eval()

    assert model.config.num_hidden_layers == EXPECTED_LAYERS, f"Expected {EXPECTED_LAYERS} layers, got {model.config.num_hidden_layers}"
    assert model.config.hidden_size == EXPECTED_HIDDEN, f"Expected hidden {EXPECTED_HIDDEN}, got {model.config.hidden_size}"
    assert model.config.intermediate_size == EXPECTED_FFN, f"Expected FFN {EXPECTED_FFN}, got {model.config.intermediate_size}"
    print(
        f"      Verified Qwen3-1.7B: layers={model.config.num_hidden_layers}, hidden={model.config.hidden_size}, "
        f"ffn={model.config.intermediate_size}, heads={model.config.num_attention_heads}/{model.config.num_key_value_heads}, "
        f"tie_word_embeddings={model.config.tie_word_embeddings}",
        flush=True,
    )

    bf16_loss_info = {"evaluated": False}
    if args.ppl_rows > 0:
        print(f"[3/6] Measuring BF16 reference completion loss on {args.ppl_rows} dev_loss rows ...", flush=True)
        bf16_loss_info = compute_completion_loss(
            model, tokenizer, work_dir / "input" / "dev_loss.jsonl", max_rows=args.ppl_rows
        )
        print(f"      BF16 completion loss: {bf16_loss_info}", flush=True)

    outlier_profile: dict[str, Any] = {}
    if args.calib_samples > 0:
        print(
            f"[3b/6] Profiling all {EXPECTED_LAYERS} layers ({args.calib_samples} train samples, "
            f"{args.output_err_samples} single-layer output error samples) ...",
            flush=True,
        )
        outlier_profile = profile_all_28_layers(
            model,
            tokenizer,
            work_dir / "input" / "train.jsonl",
            calib_samples=args.calib_samples,
            output_err_samples=args.output_err_samples,
            calib_seed=args.calib_seed,
            group_size=args.w_group_size,
        )
        write_json(out_dir / "layer_outlier_profile.json", outlier_profile)
        print("      Top-5 sensitive layers by MLP output rel L2 error:", outlier_profile["top5_sensitive_by_mlp_output_rel_l2"], flush=True)

    print(
        f"[4/6] Applying whole-layer SP_W4A8_128x32_V1 fake quantization (G={args.w_group_size}, skip_layers={sorted(skip_layers)}) ...",
        flush=True,
    )
    hooks, quant_info = apply_w4a8_whole_layer(model, group_size=args.w_group_size, skip_layers=skip_layers)
    print(
        f"      Offloaded {quant_info['offloaded_layer_count']}/{EXPECTED_LAYERS} layers "
        f"({quant_info['quantized_linear_count']} linears, {quant_info['active_a8_hook_count']} A8 hooks, "
        f"{quant_info['fpga_fused_weight_mib']} MiB fused weights).",
        flush=True,
    )

    w4a8_loss_info = {"evaluated": False}
    if args.ppl_rows > 0:
        w4a8_loss_info = compute_completion_loss(
            model, tokenizer, work_dir / "input" / "dev_loss.jsonl", max_rows=args.ppl_rows
        )
        print(f"      W4A8 completion loss: {w4a8_loss_info}", flush=True)

    w4a8_config = {
        "contract": "SP_W4A8_128x32_V1",
        "kernel_granularity": "whole_layer_fused_mlp",
        "source_repo": args.repo_id,
        "source_revision": args.revision,
        "source_subfolder": DEFAULT_MODEL_SUBFOLDER,
        "architecture": {
            "model_type": "qwen3",
            "num_hidden_layers": EXPECTED_LAYERS,
            "hidden_size": EXPECTED_HIDDEN,
            "intermediate_size": EXPECTED_FFN,
            "layer_fused_weight_mib": LAYER_FUSED_MIB,
        },
        "weight_bits": 4,
        "weight_symmetric": True,
        "weight_range": [-7, 7],
        "weight_group_size_k": args.w_group_size,
        "activation_bits": 8,
        "activation_symmetric": True,
        "activation_range": [-127, 127],
        "activation_mode": "dynamic_per_token",
        "rounding": "nearest_ties_to_even",
        "zero_group_scale": 1.0,
        "skip_layers": sorted(skip_layers),
        "offloaded_layer_count": quant_info["offloaded_layer_count"],
        "fpga_fused_weight_mib": quant_info["fpga_fused_weight_mib"],
        "embed_tokens_and_lm_head_fp": True,
        "rmsnorm_and_attention_fp": True,
        "calib_source": "input/train.jsonl",
        "calib_samples": args.calib_samples,
        "calib_seed": args.calib_seed,
        "decoding": {
            "enable_thinking": False,
            "do_sample": False,
            "max_new_tokens": 128,
            "board_reference_max_new_tokens": 96,
            "max_context_tokens": 2048,
            "self_history_multiturn": True,
        },
        "runtime": {
            "gpu": gpu_name,
            "dtype": str(dtype),
            "torch_version": torch.__version__,
        },
    }

    def upload_checkpoint(tag: str) -> None:
        if not args.upload_repo:
            return
        print(f"[upload:{tag}] Syncing to {args.upload_repo}/{args.upload_prefix} ...", flush=True)
        HfApi(token=hf_token).upload_folder(
            repo_id=args.upload_repo,
            folder_path=str(out_dir),
            path_in_repo=args.upload_prefix,
            commit_message=f"KV260 1.7B W4A8 fake-quant ({tag}, offloaded={quant_info['offloaded_layer_count']}/28)",
        )
        print(f"[upload:{tag}] Done.", flush=True)

    write_json(out_dir / "w4a8_config.json", w4a8_config)
    write_json(
        out_dir / "progress.json",
        {"phase": "evaluating", "completed_splits": [], "elapsed_seconds": round(time.monotonic() - t_start, 2)},
    )
    upload_checkpoint("config_and_profile_ready")

    completed_splits: list[str] = []

    def _on_split_done(split_name: str, split_summary: dict[str, Any]) -> None:
        completed_splits.append(split_name)
        write_json(
            out_dir / "progress.json",
            {
                "phase": f"finished_{split_name}",
                "completed_splits": list(completed_splits),
                "last_split_summary": split_summary,
                "elapsed_seconds": round(time.monotonic() - t_start, 2),
            },
        )
        upload_checkpoint(f"split_{split_name}")

    try:
        print(f"[5/6] Running 792-turn greedy non-thinking evaluation: {splits} ...", flush=True)
        eval_summaries = run_evaluation_suite(
            model,
            tokenizer,
            work_dir,
            out_dir,
            splits=splits,
            on_split_done=_on_split_done,
        )

        for h in hooks:
            h.remove()
        del model
        gc.collect()
        if use_cuda:
            torch.cuda.empty_cache()

        print("[6/6] Computing paired comparison against trained_qwen3_1p7b_BF16 baseline ...", flush=True)
        paired_diff, diff_samples = compare_with_bf16_baseline(work_dir, out_dir, splits=splits)
        write_json(out_dir / "bf16_vs_w4a8_diff_samples.json", diff_samples)

        metrics_summary = {
            "status": "completed",
            "total_elapsed_seconds": round(time.monotonic() - t_start, 2),
            "gpu": gpu_name,
            "dtype": str(dtype),
            "quantization_summary": quant_info,
            "completion_loss_check": {
                "bf16": bf16_loss_info,
                "w4a8": w4a8_loss_info,
                "delta_loss": (
                    round(w4a8_loss_info["completion_loss"] - bf16_loss_info["completion_loss"], 6)
                    if bf16_loss_info.get("evaluated") and w4a8_loss_info.get("evaluated")
                    else None
                ),
            },
            "top5_sensitive_layers": outlier_profile.get("top5_sensitive_by_mlp_output_rel_l2", []),
            "top5_down_absmax_layers": outlier_profile.get("top5_by_down_absmax", []),
            "evaluation_summaries": eval_summaries,
            "paired_vs_bf16_baseline": paired_diff,
        }
        write_json(out_dir / "w4a8_metrics_summary.json", metrics_summary)
        write_json(
            out_dir / "progress.json",
            {"phase": "completed", "completed_splits": list(completed_splits), "elapsed_seconds": round(time.monotonic() - t_start, 2)},
        )

        print("\n================ 1.7B W4A8 vs BF16 SUMMARY ================")
        print(json.dumps(metrics_summary["completion_loss_check"], ensure_ascii=False, indent=2))
        print(json.dumps(paired_diff, ensure_ascii=False, indent=2))
        upload_checkpoint("final_completed")
    except BaseException as exc:
        write_json(
            out_dir / "failure.json",
            {
                "status": "failed",
                "type": type(exc).__name__,
                "message": str(exc),
                "completed_splits": list(completed_splits),
                "elapsed_seconds": round(time.monotonic() - t_start, 2),
            },
        )
        try:
            upload_checkpoint("failure")
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
