#!/usr/bin/env python3
"""KV260 Qwen3-4B (FFN7680) PyTorch W4A8 Fake Quantization & Paired Evaluation.

Aligns strictly with:
1. KV260 hardware numerical contract `SP_W4A8_128x32_V1`:
   - Symmetric W4 per-group along K (default group_size=128):
     scale sw = absmax / 7.0 (FP32, 1.0 when absmax == 0),
     nearest-ties-to-even rounding (`torch.round`), clamped to [-7, 7] (never 0x8).
   - Symmetric A8 per-token dynamic (or optional static per-tensor):
     scale sx = absmax / 127.0 (FP32, 1.0 when absmax == 0),
     nearest-ties-to-even rounding (`torch.round`), clamped to [-127, 127].
   - By default quantizes ONLY the 36-layer MLP (`gate_proj`, `up_proj`, `down_proj`,
     108 linear matrices total), keeping `embed_tokens` / `lm_head` (tied), `RMSNorm`,
     and Attention in BF16 (matching KV260 FPGA offload boundary).
2. Jetson-patient 2026-12-06 handoff protocol:
   - Locked HF repo `Mokuyou06/jetson-patient-d02-v2-concise-tl-20261206`
     at revision `44528fd50f20d7dad8133ee4bffaf418057b6457`, subfolder `artifacts/merged_bf16`.
   - Calibration strictly sampled from `input/train.jsonl` (seed=42); never touches dev/regression.
   - Greedy decoding (`do_sample=False`), `max_new_tokens=128`, `prompt_len + 128 <= 2048`.
   - Multi-turn history uses the W4A8 model's own prior generated answers.
   - Outputs lightweight return bundle + side-by-side comparison vs `trained_BF16_*.jsonl`.
"""

from __future__ import annotations

import argparse
import gc
import json
import math
import os
import random
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

DEFAULT_REPO_ID = "Mokuyou06/jetson-patient-d02-v2-concise-tl-20261206"
DEFAULT_REVISION = "44528fd50f20d7dad8133ee4bffaf418057b6457"
DEFAULT_MODEL_SUBFOLDER = "artifacts/merged_bf16"
DEFAULT_SPLITS = ("traffic_light_probe", "dev", "regression")
NUM_REGEX = re.compile(r"[0-9]+(?:\.[0-9]+)?|[零一二两三四五六七八九十百千万半几]+")
NEG_MARKERS = ("没有", "没", "不", "不是", "未", "否认", "不清楚", "不知道", "没留意", "没问过")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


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
# Pure NumPy self-test (allows offline math verification without PyTorch)
# ---------------------------------------------------------------------------
def _self_test_numpy() -> None:
    import numpy as np

    rng = np.random.default_rng(1234)
    w = rng.normal(0.0, 0.25, size=(64, 256)).astype(np.float32)
    w[0, :128] = 0.0  # test zero-group scale == 1.0

    # Symmetric W4 group=128
    wg = w.reshape(64, 2, 128)
    absmax = np.max(np.abs(wg), axis=-1, keepdims=True)
    sw = np.where(absmax == 0.0, 1.0, absmax / 7.0).astype(np.float32)
    qw = np.clip(np.rint(wg / sw), -7.0, 7.0).astype(np.int8)
    assert sw[0, 0, 0] == 1.0, "zero-group scale must be 1.0"
    assert int(qw.min()) >= -7 and int(qw.max()) <= 7, "W4 range must be [-7, 7]"
    assert not np.any(qw == -8), "Reserved nibble 0x8 (-8) must never appear"

    # Ties-to-even check: 0.5 -> 0, 1.5 -> 2, 2.5 -> 2, -2.5 -> -2
    ties = np.array([0.5, 1.5, 2.5, -2.5], dtype=np.float32)
    assert np.array_equal(np.rint(ties), np.array([0.0, 2.0, 2.0, -2.0], dtype=np.float32))

    # Symmetric A8 per-token
    x = rng.normal(0.0, 1.5, size=(4, 256)).astype(np.float32)
    x[1, :] = 0.0
    x_absmax = np.max(np.abs(x), axis=-1, keepdims=True)
    sx = np.where(x_absmax == 0.0, 1.0, x_absmax / 127.0).astype(np.float32)
    qx = np.clip(np.rint(x / sx), -127.0, 127.0).astype(np.int8)
    assert sx[1, 0] == 1.0
    assert int(qx.min()) >= -127 and int(qx.max()) <= 127

    # Verify grouped int32 MAC + scale order matches dequantized matmul within fp32 tol
    w_hat = (qw.astype(np.float32) * sw).reshape(64, 256)
    x_hat = qx.astype(np.float32) * sx
    y_fake = x_hat @ w_hat.T

    y_hw = np.zeros((4, 64), dtype=np.float32)
    for g in range(2):
        acc_i32 = qx[:, g * 128 : (g + 1) * 128].astype(np.int32) @ qw[:, g, :].astype(np.int32).T
        y_hw += (acc_i32.astype(np.float32) * sw[:, g, 0][None, :]) * sx
    max_diff = float(np.max(np.abs(y_fake - y_hw)))
    assert max_diff < 1e-4, f"FP32 order mismatch too large: {max_diff}"
    print(f"[SELF-TEST OK] NumPy SP_W4A8_128x32_V1 math verified (max_diff={max_diff:.2e})")


# ---------------------------------------------------------------------------
# PyTorch SP_W4A8_128x32_V1 Fake Quantization
# ---------------------------------------------------------------------------
def quantize_weight_w4_sym_group(weight: "torch.Tensor", group_size: int = 128) -> tuple["torch.Tensor", dict[str, float]]:
    """Fake-quantize a 2D weight tensor [N, K] using SP_W4A8_128x32_V1 rules."""
    import torch

    orig_dtype = weight.dtype
    n_out, k_in = weight.shape
    if k_in % group_size != 0:
        raise ValueError(f"Weight K={k_in} is not divisible by group_size={group_size}")

    wf = weight.detach().to(torch.float32).view(n_out, k_in // group_size, group_size)
    absmax = wf.abs().amax(dim=-1, keepdim=True)
    zero_groups = int((absmax == 0).sum().item())
    scale = torch.where(absmax == 0, torch.ones_like(absmax), absmax / 7.0)
    q = torch.round(wf / scale).clamp(-7.0, 7.0)
    if bool((q < -7.0).any() or (q > 7.0).any()):
        raise RuntimeError("Weight quantization produced out-of-range code (reserved 0x8 check failed)")

    deq = (q * scale).view(n_out, k_in)
    mse = float(torch.mean((deq - weight.detach().to(torch.float32)) ** 2).item())
    max_err = float((deq - weight.detach().to(torch.float32)).abs().max().item())
    return deq.to(orig_dtype), {
        "zero_groups": zero_groups,
        "mse": mse,
        "max_abs_err": max_err,
    }


def fake_quant_activation_a8_dynamic(x: "torch.Tensor") -> "torch.Tensor":
    """Per-token (last-dim row) symmetric A8 fake quantization, matching SP_W4A8_128x32_V1."""
    import torch

    orig_dtype = x.dtype
    xf = x.to(torch.float32)
    absmax = xf.abs().amax(dim=-1, keepdim=True)
    scale = torch.where(absmax == 0, torch.ones_like(absmax), absmax / 127.0)
    q = torch.round(xf / scale).clamp(-127.0, 127.0)
    return (q * scale).to(orig_dtype)


def fake_quant_activation_a8_static(x: "torch.Tensor", static_absmax: float) -> "torch.Tensor":
    """Per-tensor static symmetric A8 fake quantization for hardware comparison."""
    import torch

    orig_dtype = x.dtype
    scale = 1.0 if static_absmax <= 0.0 else (static_absmax / 127.0)
    xf = x.to(torch.float32)
    q = torch.round(xf / scale).clamp(-127.0, 127.0)
    return (q * scale).to(orig_dtype)


def collect_calibration_stats(
    model: Any,
    tokenizer: Any,
    train_path: Path,
    calib_samples: int = 256,
    calib_seed: int = 42,
    max_length: int = 2048,
) -> dict[str, dict[str, Any]]:
    """Run forward passes on train.jsonl subset to profile input activation outliers."""
    import torch

    train_rows = read_jsonl(train_path)
    rng = random.Random(calib_seed)
    n_samples = min(calib_samples, len(train_rows))
    chosen = rng.sample(train_rows, n_samples)

    # Track per-module activation statistics (channel-wise absmax + global absmax + p99.9 estimate)
    stats: dict[str, dict[str, Any]] = {}
    hooks = []

    target_suffixes = ("mlp.gate_proj", "mlp.up_proj", "mlp.down_proj", "self_attn.o_proj")

    def make_hook(name: str):
        def _hook(_mod, inputs):
            x = inputs[0].detach().to(torch.float32)
            x2d = x.reshape(-1, x.shape[-1])
            ch_max = x2d.abs().amax(dim=0)
            row_max = x2d.abs().amax(dim=-1)
            row_mean = x2d.abs().mean(dim=-1)
            cur = stats.get(name)
            if cur is None:
                stats[name] = {
                    "ch_max": ch_max.cpu(),
                    "global_absmax": float(ch_max.max().item()),
                    "row_max_sum": float(row_max.sum().item()),
                    "row_mean_sum": float(row_mean.sum().item()),
                    "tokens": int(x2d.shape[0]),
                    "row_max_samples": row_max[:: max(1, row_max.numel() // 64)].cpu().tolist(),
                }
            else:
                cur["ch_max"] = torch.maximum(cur["ch_max"], ch_max.cpu())
                cur["global_absmax"] = max(cur["global_absmax"], float(ch_max.max().item()))
                cur["row_max_sum"] += float(row_max.sum().item())
                cur["row_mean_sum"] += float(row_mean.sum().item())
                cur["tokens"] += int(x2d.shape[0])
                if len(cur["row_max_samples"]) < 4096:
                    cur["row_max_samples"].extend(
                        row_max[:: max(1, row_max.numel() // 32)].cpu().tolist()
                    )

        return _hook

    for name, mod in model.named_modules():
        if name.endswith(target_suffixes):
            hooks.append(mod.register_forward_pre_hook(make_hook(name)))

    t0 = time.monotonic()
    with torch.inference_mode():
        for idx, row in enumerate(chosen, start=1):
            text = tokenizer.apply_chat_template(
                row["prompt"] + row["completion"],
                tokenize=False,
                add_generation_prompt=False,
            )
            enc = tokenizer(
                text,
                return_tensors="pt",
                truncation=True,
                max_length=max_length,
            ).to(model.device)
            _ = model(**enc, use_cache=False)
            if idx % 64 == 0 or idx == n_samples:
                print(
                    f"[calib] {idx}/{n_samples} samples ({time.monotonic() - t0:.1f}s)",
                    flush=True,
                )

    for h in hooks:
        h.remove()

    summary: dict[str, dict[str, Any]] = {}
    for name, st in stats.items():
        ch_max = st["ch_max"]
        ch_median = float(ch_max.median().item())
        gmax = float(st["global_absmax"])
        sorted_rm = sorted(st["row_max_samples"])
        p99 = sorted_rm[int(0.99 * (len(sorted_rm) - 1))] if sorted_rm else gmax
        summary[name] = {
            "global_absmax": round(gmax, 6),
            "p99_row_absmax": round(float(p99), 6),
            "mean_row_absmax": round(st["row_max_sum"] / max(1, st["tokens"]), 6),
            "mean_abs": round(st["row_mean_sum"] / max(1, st["tokens"]), 6),
            "channel_peak_to_median": round(gmax / max(ch_median, 1e-6), 3),
            "tokens_seen": st["tokens"],
            "ch_max_tensor": ch_max,  # stripped before JSON serialization
        }
    return summary


def apply_w4a8_fake_quant(
    model: Any,
    group_size: int = 128,
    a_mode: str = "dynamic_per_token",
    include_attn: bool = False,
    skip_layers: set[int] | None = None,
    skip_down_layers: set[int] | None = None,
    smooth_alpha: float = 0.0,
    calib_stats: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Apply W4 fake quant to weights and register A8 pre-hooks on target Linear layers."""
    import torch

    skip_layers = skip_layers or set()
    skip_down_layers = skip_down_layers or set()

    mlp_targets = {"gate_proj", "up_proj", "down_proj"}
    attn_targets = {"q_proj", "k_proj", "v_proj", "o_proj"} if include_attn else set()
    target_leaf_names = mlp_targets | attn_targets

    hooks: list[Any] = []
    quantized_layers: list[str] = []
    skipped_layers_list: list[str] = []
    weight_mse_by_layer: dict[str, float] = {}
    smooth_scales_store: dict[str, torch.Tensor] = {}

    for layer_idx, layer in enumerate(model.model.layers):
        modules_map = {
            "gate_proj": layer.mlp.gate_proj,
            "up_proj": layer.mlp.up_proj,
            "down_proj": layer.mlp.down_proj,
            "q_proj": layer.self_attn.q_proj,
            "k_proj": layer.self_attn.k_proj,
            "v_proj": layer.self_attn.v_proj,
            "o_proj": layer.self_attn.o_proj,
        }
        # Fast-path optimization: when smooth_alpha == 0 and neither gate_proj nor up_proj is skipped,
        # quantize the shared MLP input ONCE via a pre-hook on layer.mlp instead of twice on gate_proj & up_proj.
        # Mathematically 100% identical, reduces hooks from 108 -> 72 per generated token (~15% faster on GPU).
        share_mlp_input_hook = (
            layer_idx not in skip_layers
            and smooth_alpha == 0.0
            and a_mode in ("dynamic_per_token", "none")
        )
        if share_mlp_input_hook:
            def _make_mlp_in_hook(_a_mode: str = a_mode):
                def _pre_hook(_module, inputs):
                    if _a_mode == "dynamic_per_token":
                        return (fake_quant_activation_a8_dynamic(inputs[0]),) + inputs[1:]
                    return inputs

                return _pre_hook

            hooks.append(layer.mlp.register_forward_pre_hook(_make_mlp_in_hook()))

        for proj_name, mod in modules_map.items():
            full_name = f"model.layers.{layer_idx}.{'mlp' if proj_name in mlp_targets else 'self_attn'}.{proj_name}"
            if proj_name not in target_leaf_names:
                continue
            if layer_idx in skip_layers or (proj_name == "down_proj" and layer_idx in skip_down_layers):
                skipped_layers_list.append(full_name)
                continue

            # Optional SmoothQuant input-channel scaling s_j = (max|x_j|^alpha) / (max|w_j|^(1-alpha))
            s_vec = None
            if smooth_alpha > 0.0 and calib_stats and full_name in calib_stats:
                x_ch = calib_stats[full_name]["ch_max_tensor"].to(mod.weight.device, dtype=torch.float32)
                w_ch = mod.weight.detach().to(torch.float32).abs().amax(dim=0)
                s_vec = (x_ch.clamp(min=1e-5).pow(smooth_alpha)) / (
                    w_ch.clamp(min=1e-5).pow(1.0 - smooth_alpha)
                )
                s_vec = s_vec.clamp(min=1e-3, max=1e3)
                smooth_scales_store[full_name] = s_vec
                with torch.no_grad():
                    scaled_w = mod.weight.detach().to(torch.float32) * s_vec.unsqueeze(0)
                    q_w, q_info = quantize_weight_w4_sym_group(scaled_w.to(mod.weight.dtype), group_size=group_size)
                    mod.weight.data.copy_(q_w)
            else:
                with torch.no_grad():
                    q_w, q_info = quantize_weight_w4_sym_group(mod.weight.data, group_size=group_size)
                    mod.weight.data.copy_(q_w)

            quantized_layers.append(full_name)
            weight_mse_by_layer[full_name] = round(q_info["mse"], 8)

            # Skip per-linear A8 hook for gate_proj/up_proj when already handled by shared layer.mlp pre-hook
            if share_mlp_input_hook and proj_name in ("gate_proj", "up_proj"):
                continue

            static_absmax = None
            if a_mode == "static_per_tensor":
                if not calib_stats or full_name not in calib_stats:
                    raise ValueError(f"Static A8 mode requires calibration stats for {full_name}")
                static_absmax = float(calib_stats[full_name]["p99_row_absmax"])

            def make_pre_hook(
                _a_mode: str = a_mode,
                _static_max: float | None = static_absmax,
                _s_vec: torch.Tensor | None = s_vec,
            ):
                def _pre_hook(_module, inputs):
                    x = inputs[0]
                    if _s_vec is not None:
                        x = (x.to(torch.float32) / _s_vec.to(x.device)).to(x.dtype)
                    if _a_mode == "dynamic_per_token":
                        xq = fake_quant_activation_a8_dynamic(x)
                    elif _a_mode == "static_per_tensor":
                        assert _static_max is not None
                        xq = fake_quant_activation_a8_static(x, _static_max)
                    elif _a_mode == "none":
                        xq = x
                    else:
                        raise ValueError(f"Unknown a_mode: {_a_mode}")
                    return (xq,) + inputs[1:]

                return _pre_hook

            hooks.append(mod.register_forward_pre_hook(make_pre_hook()))

    top_mse = sorted(weight_mse_by_layer.items(), key=lambda kv: kv[1], reverse=True)[:12]
    info = {
        "quantized_linear_count": len(quantized_layers),
        "active_a8_hook_count": len(hooks),
        "skipped_linear_count": len(skipped_layers_list),
        "skipped_linears": skipped_layers_list,
        "embed_and_lm_head_protected": True,
        "rmsnorm_protected": True,
        "top12_weight_mse_layers": [{"layer": k, "mse": v} for k, v in top_mse],
    }
    return hooks, info


# ---------------------------------------------------------------------------
# Completion-only Dev Loss / PPL diagnostic (fast quantitative check)
# ---------------------------------------------------------------------------
def compute_completion_loss(
    model: Any,
    tokenizer: Any,
    dev_loss_path: Path,
    max_rows: int = 64,
    max_length: int = 2048,
) -> dict[str, Any]:
    """Compute completion-only cross-entropy loss and PPL on a subset of dev_loss.jsonl."""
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
                row["prompt"], tokenize=True, add_generation_prompt=True
            )
            full_ids = tokenizer.apply_chat_template(
                row["prompt"] + row["completion"], tokenize=True, add_generation_prompt=False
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
# Protocol-identical Greedy Multi-turn Evaluation (matches worker.py)
# ---------------------------------------------------------------------------
def run_evaluation_suite(
    model: Any,
    tokenizer: Any,
    work_dir: Path,
    out_dir: Path,
    splits: tuple[str, ...] = DEFAULT_SPLITS,
    max_plans_per_split: int = 0,
    on_split_done: Any = None,
) -> dict[str, Any]:
    """Run greedy multi-turn evaluation using the W4A8 model's own generated history."""
    import torch

    summaries: dict[str, Any] = {}
    for split in splits:
        plan_file = work_dir / "input" / f"{split}_plans.jsonl"
        if not plan_file.is_file():
            print(f"[eval] Skipping missing split: {plan_file}", flush=True)
            continue
        plans = read_jsonl(plan_file)
        if max_plans_per_split > 0:
            plans = plans[:max_plans_per_split]

        dest = out_dir / f"w4a8_fakequant_{split}.jsonl"
        dest.parent.mkdir(parents=True, exist_ok=True)
        planned_turns = sum(len(p["turns"]) for p in plans)
        count = 0
        ok = 0
        total_tokens = 0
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
                        return_tensors="pt",
                        return_dict=True,
                    ).to(model.device)
                    prompt_len = int(batch["input_ids"].shape[1])
                    if prompt_len + 128 > 2048:
                        raise ValueError(
                            f"Evaluation context would be truncated: {plan['question_id']} turn {turn['turn']} ({prompt_len}+128>2048)"
                        )
                    with torch.inference_mode():
                        output = model.generate(
                            **batch,
                            do_sample=False,
                            max_new_tokens=128,
                            max_time=60,
                            eos_token_id=tokenizer.eos_token_id,
                            pad_token_id=tokenizer.pad_token_id,
                        )
                    suffix = output[0, prompt_len:].tolist()
                    answer = tokenizer.decode(suffix, skip_special_tokens=True).strip()
                    ended = tokenizer.eos_token_id in suffix
                    record = {
                        "question_id": plan["question_id"],
                        "case_id": plan["case_id"],
                        "turn": turn["turn"],
                        "user": turn["user"],
                        **({"zone": plan["zone"]} if "zone" in plan else {}),
                        "answer": answer,
                        "ended": ended,
                        "tokens": len(suffix),
                        "seconds": round(time.monotonic() - t0, 3),
                    }
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                    stream.flush()
                    # Strictly feed W4A8's own answer into next turn history
                    history.append({"role": "assistant", "content": answer})
                    count += 1
                    total_tokens += len(suffix)
                    ok += int(bool(ended and answer))
                    if count % 25 == 0 or count == planned_turns:
                        elapsed = time.monotonic() - split_t0
                        print(
                            f"[eval:{split}] {count}/{planned_turns} turns | ended={ok}/{count} | {elapsed:.1f}s",
                            flush=True,
                        )

        summaries[split] = {
            "planned": planned_turns,
            "recorded": count,
            "nonempty_natural_end": ok,
            "natural_end_rate": round(ok / max(1, count), 4),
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
# Side-by-side Paired Diff vs 同源 BF16 基线 (artifacts/evaluations/trained_BF16_*.jsonl)
# ---------------------------------------------------------------------------
def _char_jaccard(a: str, b: str) -> float:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 1.0
    return len(sa & sb) / max(1, len(sa | sb))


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
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compare W4A8 answers against paired BF16 baseline answers."""
    comparison: dict[str, Any] = {}
    flagged_samples: list[dict[str, Any]] = []

    for split in splits:
        bf16_path = work_dir / "artifacts" / "evaluations" / f"trained_BF16_{split}.jsonl"
        w4a8_path = out_dir / f"w4a8_fakequant_{split}.jsonl"
        if not bf16_path.is_file() or not w4a8_path.is_file():
            continue

        bf16_map = {(r["question_id"], r["turn"]): r for r in read_jsonl(bf16_path)}
        w4a8_rows = read_jsonl(w4a8_path)

        paired = 0
        exact_match = 0
        new_truncations = 0
        resolved_truncations = 0
        both_truncated = 0
        new_empty = 0
        new_rep_loop = 0
        num_mismatch = 0
        neg_flip_candidates = 0
        bf16_tokens = 0
        w4a8_tokens = 0
        jaccard_sum = 0.0
        split_diffs: list[dict[str, Any]] = []

        for wr in w4a8_rows:
            key = (wr["question_id"], wr["turn"])
            br = bf16_map.get(key)
            if br is None:
                continue
            paired += 1
            ba = br["answer"].strip()
            wa = wr["answer"].strip()
            bf16_tokens += int(br.get("tokens", 0))
            w4a8_tokens += int(wr.get("tokens", 0))

            if ba == wa:
                exact_match += 1
            jac = _char_jaccard(ba, wa)
            jaccard_sum += jac

            b_ended = bool(br.get("ended", False))
            w_ended = bool(wr.get("ended", False))
            if b_ended and not w_ended:
                new_truncations += 1
            elif not b_ended and w_ended:
                resolved_truncations += 1
            elif not b_ended and not w_ended:
                both_truncated += 1

            if ba and not wa:
                new_empty += 1
            w_rep = _has_repetition_loop(wa)
            b_rep = _has_repetition_loop(ba)
            if w_rep and not b_rep:
                new_rep_loop += 1

            b_nums = set(NUM_REGEX.findall(ba))
            w_nums = set(NUM_REGEX.findall(wa))
            num_diff = b_nums != w_nums
            if num_diff:
                num_mismatch += 1

            b_neg = any(m in ba for m in NEG_MARKERS)
            w_neg = any(m in wa for m in NEG_MARKERS)
            neg_diff = b_neg != w_neg
            if neg_diff:
                neg_flip_candidates += 1

            severity = (
                (4 if (b_ended and not w_ended) else 0)
                + (5 if (ba and not wa) else 0)
                + (4 if (w_rep and not b_rep) else 0)
                + (2 if num_diff else 0)
                + (2 if neg_diff else 0)
                + (1.0 - jac)
            )
            if ba != wa:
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
                        "char_jaccard": round(jac, 3),
                        "num_diff": num_diff,
                        "neg_diff": neg_diff,
                        "new_truncation": bool(b_ended and not w_ended),
                        "new_rep_loop": bool(w_rep and not b_rep),
                        "severity": round(severity, 3),
                    }
                )

        comparison[split] = {
            "paired_turns": paired,
            "exact_match_count": exact_match,
            "exact_match_rate": round(exact_match / max(1, paired), 4),
            "avg_char_jaccard": round(jaccard_sum / max(1, paired), 4),
            "bf16_avg_tokens": round(bf16_tokens / max(1, paired), 2),
            "w4a8_avg_tokens": round(w4a8_tokens / max(1, paired), 2),
            "incremental_new_truncations": new_truncations,
            "both_truncated_baseline_inherent": both_truncated,
            "resolved_truncations": resolved_truncations,
            "new_empty_answers": new_empty,
            "new_repetition_loops": new_rep_loop,
            "numeric_token_diff_turns": num_mismatch,
            "negation_marker_flip_turns": neg_flip_candidates,
        }

        split_diffs.sort(key=lambda d: d["severity"], reverse=True)
        # Keep all traffic-light diffs and top 15 most divergent for dev/regression
        keep_n = len(split_diffs) if split == "traffic_light_probe" else 15
        flagged_samples.extend(split_diffs[:keep_n])

    return comparison, flagged_samples


def main() -> None:
    parser = argparse.ArgumentParser(
        description="KV260 Qwen3-4B (FFN7680) PyTorch W4A8 Fake Quantization & Paired Eval"
    )
    parser.add_argument("--self-test", action="store_true", help="Run offline SP_W4A8 math unit test and exit")
    parser.add_argument("--repo-id", default=DEFAULT_REPO_ID)
    parser.add_argument("--revision", default=DEFAULT_REVISION)
    parser.add_argument("--work-dir", default="/tmp/kv260_d02_work")
    parser.add_argument("--out-dir", default="/tmp/kv260_w4a8_out")
    parser.add_argument("--splits", default="traffic_light_probe,dev,regression")
    parser.add_argument("--max-plans-per-split", type=int, default=0, help="0 = all plans; >0 for quick smoke test")
    parser.add_argument("--w-group-size", type=int, default=128, choices=(64, 128))
    parser.add_argument(
        "--a-mode",
        default="dynamic_per_token",
        choices=("dynamic_per_token", "static_per_tensor", "none"),
    )
    parser.add_argument("--include-attn", action="store_true", help="Also fake-quantize q/k/v/o attention projections")
    parser.add_argument("--skip-layers", default="", help="Comma-separated layer indices to keep in BF16 (e.g. 0,35)")
    parser.add_argument(
        "--skip-down-layers",
        default="",
        help="Comma-separated layer indices whose down_proj stays in BF16 (e.g. 0,35)",
    )
    parser.add_argument("--smooth-alpha", type=float, default=0.0, help="SmoothQuant alpha (0.0 disables smoothing)")
    parser.add_argument("--calib-samples", type=int, default=256, help="Calibration samples from train.jsonl (0 skips)")
    parser.add_argument("--calib-seed", type=int, default=42)
    parser.add_argument("--ppl-rows", type=int, default=64, help="Rows from dev_loss.jsonl for BF16 vs W4A8 PPL check")
    parser.add_argument(
        "--upload-repo",
        default="",
        help="Optional HF repo to upload lightweight artifacts (e.g. Mokuyou06/jetson-patient-d02-v2-concise-tl-20261206)",
    )
    parser.add_argument("--upload-prefix", default="artifacts/kv260_w4a8_fakequant_20261206")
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
        raise RuntimeError(
            "HF_TOKEN not found. Set HF_TOKEN env var, Colab Secret 'HF_TOKEN', or ~/.cache/huggingface/token."
        )

    work_dir = Path(args.work_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    splits = tuple(s.strip() for s in args.splits.split(",") if s.strip())
    skip_layers = parse_layer_set(args.skip_layers)
    skip_down_layers = parse_layer_set(args.skip_down_layers)

    t_start = time.monotonic()
    print(f"[1/6] Downloading locked BF16 + inputs + baselines from {args.repo_id}@{args.revision[:10]} ...", flush=True)
    snapshot_download(
        repo_id=args.repo_id,
        revision=args.revision,
        token=hf_token,
        local_dir=str(work_dir),
        allow_patterns=[
            f"{DEFAULT_MODEL_SUBFOLDER}/*",
            "input/*",
            "artifacts/evaluations/*",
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
    print(f"[2/6] Loading model on {gpu_name} (dtype={dtype}) ...", flush=True)

    model = AutoModelForCausalLM.from_pretrained(
        model_dir,
        torch_dtype=dtype,
        device_map="auto" if use_cuda else None,
        attn_implementation="sdpa",
        local_files_only=True,
    ).eval()

    assert model.config.intermediate_size == 7680, f"Expected FFN 7680, got {model.config.intermediate_size}"
    assert model.config.hidden_size == 2560, f"Expected hidden 2560, got {model.config.hidden_size}"
    assert model.config.num_hidden_layers == 36, f"Expected 36 layers, got {model.config.num_hidden_layers}"
    print(
        f"      Verified Qwen3-4B pruned architecture: layers={model.config.num_hidden_layers}, "
        f"hidden={model.config.hidden_size}, ffn={model.config.intermediate_size}, "
        f"tie_word_embeddings={model.config.tie_word_embeddings}",
        flush=True,
    )

    # BF16 reference completion loss (optional, fast)
    bf16_loss_info = {"evaluated": False}
    if args.ppl_rows > 0:
        print(f"[3/6] Measuring BF16 reference completion loss on {args.ppl_rows} dev_loss rows ...", flush=True)
        bf16_loss_info = compute_completion_loss(
            model, tokenizer, work_dir / "input" / "dev_loss.jsonl", max_rows=args.ppl_rows
        )
        print(f"      BF16 completion loss: {bf16_loss_info}", flush=True)

    # Calibration & outlier diagnostics (strictly on train.jsonl)
    calib_stats = None
    calib_summary_clean: dict[str, Any] = {}
    if args.calib_samples > 0:
        print(
            f"[3b/6] Profiling activation outliers on {args.calib_samples} train.jsonl samples (seed={args.calib_seed}) ...",
            flush=True,
        )
        calib_stats = collect_calibration_stats(
            model,
            tokenizer,
            work_dir / "input" / "train.jsonl",
            calib_samples=args.calib_samples,
            calib_seed=args.calib_seed,
        )
        # Strip tensors for JSON reporting and rank top outlier layers
        by_proj: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for name, st in calib_stats.items():
            clean = {k: v for k, v in st.items() if k != "ch_max_tensor"}
            proj_kind = name.split(".")[-1]
            by_proj[proj_kind].append({"layer": name, **clean})
        for proj_kind, items in by_proj.items():
            items.sort(key=lambda d: d["global_absmax"], reverse=True)
            calib_summary_clean[f"top8_{proj_kind}_by_absmax"] = items[:8]

    print(
        f"[4/6] Applying SP_W4A8_128x32_V1 fake quantization "
        f"(W4 group={args.w_group_size}, A8={args.a_mode}, include_attn={args.include_attn}, "
        f"smooth_alpha={args.smooth_alpha}, skip_down={sorted(skip_down_layers)}) ...",
        flush=True,
    )
    hooks, quant_info = apply_w4a8_fake_quant(
        model,
        group_size=args.w_group_size,
        a_mode=args.a_mode,
        include_attn=args.include_attn,
        skip_layers=skip_layers,
        skip_down_layers=skip_down_layers,
        smooth_alpha=args.smooth_alpha,
        calib_stats=calib_stats,
    )
    print(
        f"      Quantized {quant_info['quantized_linear_count']} linear layers "
        f"(skipped {quant_info['skipped_linear_count']}).",
        flush=True,
    )

    w4a8_loss_info = {"evaluated": False}
    if args.ppl_rows > 0:
        w4a8_loss_info = compute_completion_loss(
            model, tokenizer, work_dir / "input" / "dev_loss.jsonl", max_rows=args.ppl_rows
        )
        print(f"      W4A8 completion loss: {w4a8_loss_info}", flush=True)

    # Save w4a8_config.json before long generation
    w4a8_config = {
        "contract": "SP_W4A8_128x32_V1",
        "source_repo": args.repo_id,
        "source_revision": args.revision,
        "source_subfolder": DEFAULT_MODEL_SUBFOLDER,
        "weight_bits": 4,
        "weight_symmetric": True,
        "weight_range": [-7, 7],
        "weight_group_size_k": args.w_group_size,
        "activation_bits": 8,
        "activation_symmetric": True,
        "activation_range": [-127, 127],
        "activation_mode": args.a_mode,
        "rounding": "nearest_ties_to_even",
        "zero_group_scale": 1.0,
        "quantized_scope": "mlp_and_attn" if args.include_attn else "mlp_only_kv260_fpga",
        "embed_tokens_and_lm_head_fp": True,
        "rmsnorm_fp": True,
        "smooth_alpha": args.smooth_alpha,
        "skip_layers": sorted(skip_layers),
        "skip_down_layers": sorted(skip_down_layers),
        "calib_source": "input/train.jsonl",
        "calib_samples": args.calib_samples,
        "calib_seed": args.calib_seed,
        "decoding": {
            "do_sample": False,
            "max_new_tokens": 128,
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
        print(f"[upload:{tag}] Syncing lightweight results to {args.upload_repo}/{args.upload_prefix} ...", flush=True)
        HfApi(token=hf_token).upload_folder(
            repo_id=args.upload_repo,
            folder_path=str(out_dir),
            path_in_repo=args.upload_prefix,
            commit_message=f"KV260 W4A8 fake-quant ({tag}): {args.a_mode}, G={args.w_group_size}",
        )
        print(f"[upload:{tag}] Done.", flush=True)

    write_json(out_dir / "w4a8_config.json", w4a8_config)
    write_json(
        out_dir / "progress.json",
        {
            "phase": "evaluating",
            "completed_splits": [],
            "elapsed_seconds": round(time.monotonic() - t_start, 2),
        },
    )
    upload_checkpoint("config_ready")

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
        print(f"[5/6] Running greedy multi-turn evaluations: {splits} ...", flush=True)
        eval_summaries = run_evaluation_suite(
            model,
            tokenizer,
            work_dir,
            out_dir,
            splits=splits,
            max_plans_per_split=args.max_plans_per_split,
            on_split_done=_on_split_done,
        )

        for h in hooks:
            h.remove()
        del model
        gc.collect()
        if use_cuda:
            torch.cuda.empty_cache()

        print("[6/6] Computing paired comparison against trained_BF16 baseline ...", flush=True)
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
            "activation_outlier_diagnostics": calib_summary_clean,
            "evaluation_summaries": eval_summaries,
            "paired_vs_bf16_baseline": paired_diff,
        }
        write_json(out_dir / "w4a8_metrics_summary.json", metrics_summary)
        write_json(
            out_dir / "progress.json",
            {
                "phase": "completed",
                "completed_splits": list(completed_splits),
                "elapsed_seconds": round(time.monotonic() - t_start, 2),
            },
        )

        print("\n================ W4A8 vs BF16 SUMMARY ================")
        print(json.dumps(metrics_summary["completion_loss_check"], ensure_ascii=False, indent=2))
        print(json.dumps(paired_diff, ensure_ascii=False, indent=2))
        print(f"Artifacts saved to: {out_dir}")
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
