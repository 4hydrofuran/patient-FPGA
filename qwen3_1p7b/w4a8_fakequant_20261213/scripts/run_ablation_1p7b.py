#!/usr/bin/env python3
"""Fast 5-way whole-layer skip ablation for KV260 Qwen3-1.7B fused MLP W4A8 fake quantization.

Loads the locked 1.7B BF16 model ONCE, caches all 84 BF16 MLP weights in CPU RAM (~2.1 GB),
and compares 5 whole-layer skip configurations (compatible with fused kernel `w4a8_mlp_1p7b.xo`):
  1. skip_L27            (27/28 layers on FPGA, 516.375 MiB)
  2. skip_L2_L27         (26/28 layers on FPGA, 497.250 MiB)
  3. skip_L2_L26_L27     (25/28 layers on FPGA, 478.125 MiB)
  4. skip_L1_L2_L27      (25/28 layers on FPGA, 478.125 MiB)
  5. skip_L1_L2_L3_L27   (24/28 layers on FPGA, 459.000 MiB)
"""

from __future__ import annotations

import argparse
import gc
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any

REPO_ID = "Mokuyou06/jetson-patient-qwen3-1p7b-v2-concise-tl-20261213"
LOCKED_REV = "3fde3382fe550837c8daee89e84d58da69c4b7ea"
MODEL_SUBFOLDER = "artifacts/merged_bf16"
BASELINE_PREFIX = "trained_qwen3_1p7b_BF16"
LAYER_FUSED_MIB = 19.125

THINK_TOKEN_ID = 151667
END_THINK_TOKEN_ID = 151668

NUM_REGEX = re.compile(r"[0-9]+(?:\.[0-9]+)?|[零一二两三四五六七八九十百千万半几]+")
NEG_MARKERS = ("没有", "没", "不", "不是", "未", "否认", "不清楚", "不知道", "没留意", "没问过")

TARGET_DEV_QIDS = [
    "F0419_Q12", "F0413_Q17", "F0417_Q17", "F0420_Q16", "F0414_Q17",
    "F0418_Q15", "F0414_Q16", "F0413_Q12", "F0411_Q04", "F0412_Q03",
    "F0413_Q11", "F0414_Q13", "F0418_Q17", "F0420_C01_BG_Q_relatives", "F0419_Q17",
]
TARGET_REG_QIDS = [
    "F0405_Q17", "F0405_Q06", "F0409_Q06", "F0403_Q17", "F0404_Q13",
    "F0404_Q11", "F0409_Q15", "F0401_Q06", "F0406_Q03", "F0410_Q06",
    "F0408_Q13", "F0404_Q03", "F0405_Q16", "F0407_Q14", "F0404_Q15",
]

KEY_REDLINE_KEYS = {
    ("traffic_light_probe", "TL_PROBE_YELLOW_02", 1),
    ("traffic_light_probe", "TL_PROBE_YELLOW_03", 1),
    ("dev", "F0417_Q17", 3),
    ("dev", "F0418_Q15", 1),
    ("dev", "F0413_Q12", 2),
    ("dev", "F0413_Q11", 1),
    ("dev", "F0414_Q13", 2),
    ("dev", "F0414_Q16", 4),
    ("regression", "F0409_Q15", 2),
    ("regression", "F0408_Q13", 1),
    ("regression", "F0405_Q06", 1),
}

CONFIGS = [
    {"name": "skip_L27", "desc": "Skip L27 whole layer (27/28 FPGA, 516.4 MiB)", "skip_layers": {27}},
    {"name": "skip_L2_L27", "desc": "Skip L2, L27 whole layers (26/28 FPGA, 497.3 MiB)", "skip_layers": {2, 27}},
    {"name": "skip_L2_L26_L27", "desc": "Skip L2, L26, L27 whole layers (25/28 FPGA, 478.1 MiB)", "skip_layers": {2, 26, 27}},
    {"name": "skip_L1_L2_L27", "desc": "Skip L1, L2, L27 whole layers (25/28 FPGA, 478.1 MiB)", "skip_layers": {1, 2, 27}},
    {"name": "skip_L1_L2_L3_L27", "desc": "Skip L1, L2, L3, L27 whole layers (24/28 FPGA, 459.0 MiB)", "skip_layers": {1, 2, 3, 27}},
]


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(s) for s in path.read_text(encoding="utf-8-sig").splitlines() if s.strip()]


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def quantize_weight_w4(weight: "torch.Tensor", group_size: int = 128) -> "torch.Tensor":
    import torch

    orig_dtype = weight.dtype
    n_out, k_in = weight.shape
    wf = weight.detach().to(torch.float32).view(n_out, k_in // group_size, group_size)
    absmax = wf.abs().amax(dim=-1, keepdim=True)
    scale = torch.where(absmax == 0, torch.ones_like(absmax), absmax / 7.0)
    q = torch.round(wf / scale).clamp(-7.0, 7.0)
    return (q * scale).view(n_out, k_in).to(orig_dtype)


def fake_quant_a8(x: "torch.Tensor") -> "torch.Tensor":
    import torch

    orig_dtype = x.dtype
    xf = x.to(torch.float32)
    absmax = xf.abs().amax(dim=-1, keepdim=True)
    scale = torch.where(absmax == 0, torch.ones_like(absmax), absmax / 127.0)
    q = torch.round(xf / scale).clamp(-127.0, 127.0)
    return (q * scale).to(orig_dtype)


def compute_loss_64(model: Any, tok: Any, dev_loss_path: Path, max_rows: int = 64) -> dict[str, Any]:
    import torch

    data = read_jsonl(dev_loss_path)[:max_rows]
    total_nll = 0.0
    total_tokens = 0
    t0 = time.monotonic()
    with torch.inference_mode():
        for row in data:
            p_ids = tok.apply_chat_template(row["prompt"], tokenize=True, add_generation_prompt=True, enable_thinking=False)
            f_ids = tok.apply_chat_template(
                row["prompt"] + row["completion"], tokenize=True, add_generation_prompt=False, enable_thinking=False
            )
            if len(f_ids) > 2048 or len(f_ids) <= len(p_ids):
                continue
            inp = torch.tensor([f_ids], dtype=torch.long, device=model.device)
            lab = torch.tensor([[-100] * len(p_ids) + f_ids[len(p_ids) :]], dtype=torch.long, device=model.device)
            out = model(input_ids=inp, labels=lab, use_cache=False)
            n_comp = len(f_ids) - len(p_ids)
            total_nll += float(out.loss.item()) * n_comp
            total_tokens += n_comp
    avg = total_nll / max(1, total_tokens)
    return {
        "loss": round(avg, 6),
        "ppl": round(math.exp(min(avg, 20.0)), 4),
        "seconds": round(time.monotonic() - t0, 2),
    }


def eval_selected_plans(
    model: Any,
    tok: Any,
    plans_by_split: dict[str, list[dict[str, Any]]],
    bf16_maps: dict[str, dict[tuple[str, int], dict[str, Any]]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    import torch

    stop_ids = [tok.eos_token_id]
    if tok.pad_token_id is not None and tok.pad_token_id not in stop_ids:
        stop_ids.append(tok.pad_token_id)

    split_metrics: dict[str, Any] = {}
    records: list[dict[str, Any]] = []

    for split, plans in plans_by_split.items():
        bf_map = bf16_maps[split]
        paired = exact = ended_ok = ok_96 = think_leaks = num_diff_cnt = neg_diff_cnt = 0
        jac_sum = 0.0
        t0 = time.monotonic()

        for plan in plans:
            history = [{"role": "system", "content": plan["system"]}]
            for turn in plan["turns"]:
                history.append({"role": "user", "content": turn["user"]})
                batch = tok.apply_chat_template(
                    history,
                    tokenize=True,
                    add_generation_prompt=True,
                    enable_thinking=False,
                    return_tensors="pt",
                    return_dict=True,
                ).to(model.device)
                plen = int(batch["input_ids"].shape[1])
                with torch.inference_mode():
                    out = model.generate(
                        **batch,
                        do_sample=False,
                        temperature=None,
                        top_p=None,
                        top_k=None,
                        max_new_tokens=128,
                        max_time=60,
                        eos_token_id=stop_ids,
                        pad_token_id=tok.pad_token_id,
                    )
                suffix = out[0, plen:].tolist()
                raw_dec = tok.decode(suffix, skip_special_tokens=False)
                contains_think = (
                    THINK_TOKEN_ID in suffix
                    or END_THINK_TOKEN_ID in suffix
                    or "<think>" in raw_dec
                    or "</think>" in raw_dec
                )
                ended = any(eid in suffix for eid in stop_ids)
                trunc_96 = len(suffix) > 96 and not any(eid in suffix[:96] for eid in stop_ids)
                ans = tok.decode(suffix, skip_special_tokens=True).strip()
                history.append({"role": "assistant", "content": ans})

                key = (plan["question_id"], turn["turn"])
                br = bf_map[key]
                ba = br["answer"].strip()
                paired += 1
                if ended and ans:
                    ended_ok += 1
                    if not trunc_96:
                        ok_96 += 1
                think_leaks += int(contains_think)
                if ba == ans:
                    exact += 1
                sa, sb = set(ba), set(ans)
                jac = len(sa & sb) / max(1, len(sa | sb))
                jac_sum += jac
                n_diff = set(NUM_REGEX.findall(ba)) != set(NUM_REGEX.findall(ans))
                neg_diff = any(m in ba for m in NEG_MARKERS) != any(m in ans for m in NEG_MARKERS)
                num_diff_cnt += int(n_diff)
                neg_diff_cnt += int(neg_diff)

                records.append(
                    {
                        "split": split,
                        "question_id": plan["question_id"],
                        "turn": turn["turn"],
                        **({"zone": plan["zone"]} if "zone" in plan else {}),
                        "user": turn["user"],
                        "bf16_answer": ba,
                        "w4a8_answer": ans,
                        "ended": ended,
                        "within_96": bool(ended and ans and not trunc_96),
                        "contains_think_tag": contains_think,
                        "exact": ba == ans,
                        "jaccard": round(jac, 3),
                        "num_diff": n_diff,
                        "neg_diff": neg_diff,
                    }
                )

        split_metrics[split] = {
            "turns": paired,
            "ended_ok": ended_ok,
            "within_96_ok": ok_96,
            "think_leaks": think_leaks,
            "exact_match": exact,
            "exact_rate": round(exact / max(1, paired), 4),
            "avg_jaccard": round(jac_sum / max(1, paired), 4),
            "num_diff_turns": num_diff_cnt,
            "neg_diff_turns": neg_diff_cnt,
            "seconds": round(time.monotonic() - t0, 1),
        }
    return split_metrics, records


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", default="/tmp/kv260_1p7b_ablation_work")
    parser.add_argument("--out-dir", default="/tmp/kv260_1p7b_ablation_out")
    parser.add_argument("--upload-repo", default=REPO_ID)
    parser.add_argument("--upload-prefix", default="artifacts/kv260_w4a8_ablation_1p7b_20261213")
    args = parser.parse_args()

    import torch
    from huggingface_hub import HfApi, snapshot_download
    from transformers import AutoModelForCausalLM, AutoTokenizer

    token = os.environ["HF_TOKEN"]
    work_dir = Path(args.work_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    t_all = time.monotonic()

    print("[1/4] Downloading locked 1.7B BF16 + inputs + baselines ...", flush=True)
    snapshot_download(
        repo_id=REPO_ID,
        revision=LOCKED_REV,
        token=token,
        local_dir=str(work_dir),
        allow_patterns=[
            f"{MODEL_SUBFOLDER}/*",
            "input/*",
            f"artifacts/evaluations/{BASELINE_PREFIX}_*",
        ],
    )

    model_dir = work_dir / MODEL_SUBFOLDER
    tok = AutoTokenizer.from_pretrained(model_dir, local_files_only=True)
    if tok.pad_token_id is None:
        tok.pad_token = tok.eos_token

    model = AutoModelForCausalLM.from_pretrained(
        model_dir, dtype=torch.bfloat16, device_map={"": 0}, attn_implementation="sdpa", local_files_only=True
    ).eval()

    print("[2/4] Caching 84 BF16 MLP weights in CPU RAM (~2.1 GB) ...", flush=True)
    orig_mlp_weights: dict[str, torch.Tensor] = {}
    for idx, layer in enumerate(model.model.layers):
        for p in ("gate_proj", "up_proj", "down_proj"):
            orig_mlp_weights[f"model.layers.{idx}.mlp.{p}"] = getattr(layer.mlp, p).weight.detach().cpu().clone()

    bf16_loss = compute_loss_64(model, tok, work_dir / "input" / "dev_loss.jsonl", 64)
    print(f"      BF16 64-row loss: {bf16_loss}", flush=True)

    plans_by_split = {
        "traffic_light_probe": read_jsonl(work_dir / "input" / "traffic_light_probe_plans.jsonl"),
        "dev": [p for p in read_jsonl(work_dir / "input" / "dev_plans.jsonl") if p["question_id"] in set(TARGET_DEV_QIDS)],
        "regression": [
            p for p in read_jsonl(work_dir / "input" / "regression_plans.jsonl") if p["question_id"] in set(TARGET_REG_QIDS)
        ],
    }
    bf16_maps = {
        s: {(r["question_id"], r["turn"]): r for r in read_jsonl(work_dir / "artifacts" / "evaluations" / f"{BASELINE_PREFIX}_{s}.jsonl")}
        for s in plans_by_split
    }
    print(
        "      Targeted turn counts:",
        {s: sum(len(p["turns"]) for p in ps) for s, ps in plans_by_split.items()},
        flush=True,
    )

    print("[3/4] Running 5-way whole-layer skip ablation ...", flush=True)
    summary: dict[str, Any] = {
        "status": "completed",
        "gpu": torch.cuda.get_device_name(0),
        "bf16_loss_64": bf16_loss,
        "configs": {},
        "key_redline_comparison": {},
    }
    key_redline_table: dict[str, dict[str, Any]] = {}

    for cfg in CONFIGS:
        cname = cfg["name"]
        skip_layers = cfg["skip_layers"]
        offloaded = 28 - len(skip_layers)
        print(f"\n--- Running config: {cname} ({cfg['desc']}) ---", flush=True)

        # Restore original BF16 weights
        with torch.no_grad():
            for idx, layer in enumerate(model.model.layers):
                for p in ("gate_proj", "up_proj", "down_proj"):
                    mod = getattr(layer.mlp, p)
                    mod.weight.data.copy_(orig_mlp_weights[f"model.layers.{idx}.mlp.{p}"].to(mod.weight.device))

        hooks = []
        for idx, layer in enumerate(model.model.layers):
            if idx in skip_layers:
                continue
            with torch.no_grad():
                for p in ("gate_proj", "up_proj", "down_proj"):
                    mod = getattr(layer.mlp, p)
                    mod.weight.data.copy_(quantize_weight_w4(mod.weight.data, 128))
            hooks.append(layer.mlp.register_forward_pre_hook(lambda _m, inp: (fake_quant_a8(inp[0]),) + inp[1:]))
            hooks.append(layer.mlp.down_proj.register_forward_pre_hook(lambda _m, inp: (fake_quant_a8(inp[0]),) + inp[1:]))

        loss_info = compute_loss_64(model, tok, work_dir / "input" / "dev_loss.jsonl", 64)
        delta_loss = round(loss_info["loss"] - bf16_loss["loss"], 6)
        print(f"    [{cname}] offloaded={offloaded}/28 | loss={loss_info['loss']} (delta={delta_loss:+.6f}, ppl={loss_info['ppl']})", flush=True)

        split_metrics, recs = eval_selected_plans(model, tok, plans_by_split, bf16_maps)
        print(f"    [{cname}] metrics: {json.dumps(split_metrics, ensure_ascii=False)}", flush=True)

        summary["configs"][cname] = {
            "desc": cfg["desc"],
            "skip_layers": sorted(skip_layers),
            "offloaded_layers": offloaded,
            "fpga_fused_weight_mib": round(offloaded * LAYER_FUSED_MIB, 3),
            "loss_64": loss_info,
            "delta_loss": delta_loss,
            "split_metrics": split_metrics,
        }
        write_json(out_dir / f"{cname}_records.json", recs)

        for r in recs:
            k = (r["split"], r["question_id"], r["turn"])
            if k in KEY_REDLINE_KEYS:
                ks = f"{r['split']}:{r['question_id']}:T{r['turn']}"
                if ks not in key_redline_table:
                    key_redline_table[ks] = {"user": r["user"], "bf16": r["bf16_answer"]}
                key_redline_table[ks][cname] = r["w4a8_answer"]

        for h in hooks:
            h.remove()
        gc.collect()
        torch.cuda.empty_cache()

    summary["key_redline_comparison"] = key_redline_table
    summary["total_elapsed_seconds"] = round(time.monotonic() - t_all, 1)
    write_json(out_dir / "ablation_summary.json", summary)

    print("[4/4] Uploading lightweight 1.7B ablation results to HF ...", flush=True)
    HfApi(token=token).upload_folder(
        repo_id=args.upload_repo,
        folder_path=str(out_dir),
        path_in_repo=args.upload_prefix,
        commit_message="KV260 Qwen3-1.7B fast 5-way whole-layer skip W4A8 ablation",
    )
    print("ALL DONE in", summary["total_elapsed_seconds"], "s", flush=True)


if __name__ == "__main__":
    main()
