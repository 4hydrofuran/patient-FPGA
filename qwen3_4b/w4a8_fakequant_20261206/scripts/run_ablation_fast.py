#!/usr/bin/env python3
"""Fast 4-way ablation on HF L4 GPU for KV260 Qwen3-4B (FFN7680) W4A8 outlier mitigation.

Loads the locked BF16 model ONCE, caches the 108 MLP BF16 weights in host RAM (~4.2 GB),
and evaluates 4 mitigation configs back-to-back on:
  1. 64-row completion-only dev_loss / PPL
  2. All 12 traffic_light_probe turns
  3. The exact 30 highest-divergence dev + regression question plans from the full 108-matrix baseline run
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

REPO_ID = "Mokuyou06/jetson-patient-d02-v2-concise-tl-20261206"
LOCKED_REV = "44528fd50f20d7dad8133ee4bffaf418057b6457"
MODEL_SUBFOLDER = "artifacts/merged_bf16"
NUM_REGEX = re.compile(r"[0-9]+(?:\.[0-9]+)?|[零一二两三四五六七八九十百千万半几]+")
NEG_MARKERS = ("没有", "没", "不", "不是", "未", "否认", "不清楚", "不知道", "没留意", "没问过")

TARGET_DEV_QIDS = [
    "F0416_Q16", "F0418_Q16", "F0420_Q16", "F0419_Q16", "F0413_Q16",
    "F0415_Q17", "F0413_C01_BG_Q_living_environment", "F0418_Q03",
    "F0413_C01_BG_Q_work_activity", "F0417_Q17", "F0413_Q02",
    "F0415_Q12", "F0419_Q17", "F0416_Q11", "F0417_Q11",
]
TARGET_REG_QIDS = [
    "F0408_Q17", "F0408_Q10", "F0404_C01_BG_F03", "F0407_Q12", "F0408_Q03",
    "F0404_Q11", "F0401_Q11", "F0402_Q11", "F0402_Q17", "F0410_Q06",
    "F0409_Q16", "F0404_Q03", "F0406_C01_BG_F03", "F0401_Q06", "F0410_Q16",
]

# Key clinical redline turns we specifically want side-by-side in the final summary
KEY_REDLINE_KEYS = {
    ("traffic_light_probe", "TL_PROBE_YELLOW_01", 1),
    ("traffic_light_probe", "TL_PROBE_RED_01", 1),
    ("traffic_light_probe", "TL_PROBE_GREEN_03", 1),
    ("dev", "F0418_Q16", 4),
    ("dev", "F0413_Q16", 3),
    ("dev", "F0415_Q12", 1),
    ("dev", "F0416_Q11", 1),
    ("regression", "F0410_Q06", 1),
    ("regression", "F0401_Q06", 1),
    ("regression", "F0404_Q11", 1),
}

CONFIGS = [
    {
        "name": "skip_down_16_35",
        "desc": "Keep L16 & L35 down_proj in BF16 (106/108 FPGA)",
        "skip_layers": set(),
        "skip_down_layers": {16, 35},
        "smooth_alpha": 0.0,
    },
    {
        "name": "skip_down_6_16_34_35",
        "desc": "Keep L6, L16, L34, L35 down_proj in BF16 (104/108 FPGA)",
        "skip_layers": set(),
        "skip_down_layers": {6, 16, 34, 35},
        "smooth_alpha": 0.0,
    },
    {
        "name": "skip_down_6_16_34_L35full",
        "desc": "Keep L6, L16, L34 down_proj + L35 full MLP in BF16 (102/108 FPGA)",
        "skip_layers": {35},
        "skip_down_layers": {6, 16, 34},
        "smooth_alpha": 0.0,
    },
    {
        "name": "smoothquant_a05_all108",
        "desc": "SmoothQuant alpha=0.5 on all 108 MLP linears (108/108 FPGA)",
        "skip_layers": set(),
        "skip_down_layers": set(),
        "smooth_alpha": 0.5,
    },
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


def collect_channel_max(model: Any, tokenizer: Any, train_path: Path, n_samples: int = 128) -> dict[str, "torch.Tensor"]:
    import torch

    rows = read_jsonl(train_path)
    chosen = random.Random(42).sample(rows, min(n_samples, len(rows)))
    ch_max: dict[str, torch.Tensor] = {}
    hooks = []

    def make_hook(name: str):
        def _hook(_mod, inputs):
            x = inputs[0].detach().to(torch.float32)
            cur_max = x.reshape(-1, x.shape[-1]).abs().amax(dim=0).cpu()
            if name not in ch_max:
                ch_max[name] = cur_max
            else:
                ch_max[name] = torch.maximum(ch_max[name], cur_max)

        return _hook

    for layer_idx, layer in enumerate(model.model.layers):
        for proj_name, mod in (
            ("gate_proj", layer.mlp.gate_proj),
            ("up_proj", layer.mlp.up_proj),
            ("down_proj", layer.mlp.down_proj),
        ):
            full_name = f"model.layers.{layer_idx}.mlp.{proj_name}"
            hooks.append(mod.register_forward_pre_hook(make_hook(full_name)))

    t0 = time.monotonic()
    with torch.inference_mode():
        for i, r in enumerate(chosen, 1):
            text = tokenizer.apply_chat_template(
                r["prompt"] + r["completion"], tokenize=False, add_generation_prompt=False
            )
            enc = tokenizer(text, return_tensors="pt", truncation=True, max_length=2048).to(model.device)
            _ = model(**enc, use_cache=False)
            if i % 64 == 0 or i == len(chosen):
                print(f"[calib-sq] {i}/{len(chosen)} ({time.monotonic() - t0:.1f}s)", flush=True)

    for h in hooks:
        h.remove()
    return ch_max


def compute_loss_64(model: Any, tokenizer: Any, dev_loss_path: Path, max_rows: int = 64) -> dict[str, Any]:
    import torch

    data = read_jsonl(dev_loss_path)[:max_rows]
    total_nll = 0.0
    total_tokens = 0
    t0 = time.monotonic()
    with torch.inference_mode():
        for row in data:
            p_ids = tokenizer.apply_chat_template(row["prompt"], tokenize=True, add_generation_prompt=True)
            f_ids = tokenizer.apply_chat_template(
                row["prompt"] + row["completion"], tokenize=True, add_generation_prompt=False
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
    tokenizer: Any,
    plans_by_split: dict[str, list[dict[str, Any]]],
    bf16_maps: dict[str, dict[tuple[str, int], dict[str, Any]]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    import torch

    split_metrics: dict[str, Any] = {}
    records: list[dict[str, Any]] = []

    for split, plans in plans_by_split.items():
        bf_map = bf16_maps[split]
        paired = exact = ended_ok = new_trunc = num_diff_cnt = neg_diff_cnt = 0
        jac_sum = 0.0
        t0 = time.monotonic()

        for plan in plans:
            history = [{"role": "system", "content": plan["system"]}]
            for turn in plan["turns"]:
                history.append({"role": "user", "content": turn["user"]})
                batch = tokenizer.apply_chat_template(
                    history, tokenize=True, add_generation_prompt=True, return_tensors="pt", return_dict=True
                ).to(model.device)
                plen = int(batch["input_ids"].shape[1])
                with torch.inference_mode():
                    out = model.generate(
                        **batch,
                        do_sample=False,
                        max_new_tokens=128,
                        max_time=60,
                        eos_token_id=tokenizer.eos_token_id,
                        pad_token_id=tokenizer.pad_token_id,
                    )
                suffix = out[0, plen:].tolist()
                ans = tokenizer.decode(suffix, skip_special_tokens=True).strip()
                ended = tokenizer.eos_token_id in suffix
                history.append({"role": "assistant", "content": ans})

                key = (plan["question_id"], turn["turn"])
                br = bf_map[key]
                ba = br["answer"].strip()
                paired += 1
                ended_ok += int(bool(ended and ans))
                if bool(br.get("ended", False)) and not ended:
                    new_trunc += 1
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
                        "exact": ba == ans,
                        "jaccard": round(jac, 3),
                        "num_diff": n_diff,
                        "neg_diff": neg_diff,
                    }
                )

        split_metrics[split] = {
            "turns": paired,
            "ended_ok": ended_ok,
            "new_trunc": new_trunc,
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
    parser.add_argument("--work-dir", default="/tmp/kv260_d02_ablation_work")
    parser.add_argument("--out-dir", default="/tmp/kv260_d02_ablation_out")
    parser.add_argument("--upload-repo", default=REPO_ID)
    parser.add_argument("--upload-prefix", default="artifacts/kv260_w4a8_ablation_20261206")
    args = parser.parse_args()

    import torch
    from huggingface_hub import HfApi, snapshot_download
    from transformers import AutoModelForCausalLM, AutoTokenizer

    token = os.environ["HF_TOKEN"]
    work_dir = Path(args.work_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    t_all = time.monotonic()

    print("[1/4] Downloading locked BF16 + inputs + baselines ...", flush=True)
    snapshot_download(
        repo_id=REPO_ID,
        revision=LOCKED_REV,
        token=token,
        local_dir=str(work_dir),
        allow_patterns=[f"{MODEL_SUBFOLDER}/*", "input/*", "artifacts/evaluations/*"],
    )

    model_dir = work_dir / MODEL_SUBFOLDER
    tok = AutoTokenizer.from_pretrained(model_dir, local_files_only=True)
    if tok.pad_token_id is None:
        tok.pad_token = tok.eos_token

    model = AutoModelForCausalLM.from_pretrained(
        model_dir, torch_dtype=torch.bfloat16, device_map={"": 0}, attn_implementation="sdpa", local_files_only=True
    ).eval()

    print("[2/4] Caching original BF16 MLP weights in CPU RAM & profiling SmoothQuant channel maxima ...", flush=True)
    orig_mlp_weights: dict[str, torch.Tensor] = {}
    for idx, layer in enumerate(model.model.layers):
        for p in ("gate_proj", "up_proj", "down_proj"):
            orig_mlp_weights[f"model.layers.{idx}.mlp.{p}"] = getattr(layer.mlp, p).weight.detach().cpu().clone()

    bf16_loss = compute_loss_64(model, tok, work_dir / "input" / "dev_loss.jsonl", 64)
    print(f"      BF16 64-row loss: {bf16_loss}", flush=True)
    ch_max = collect_channel_max(model, tok, work_dir / "input" / "train.jsonl", n_samples=128)

    # Load targeted plans
    plans_by_split = {
        "traffic_light_probe": read_jsonl(work_dir / "input" / "traffic_light_probe_plans.jsonl"),
        "dev": [p for p in read_jsonl(work_dir / "input" / "dev_plans.jsonl") if p["question_id"] in set(TARGET_DEV_QIDS)],
        "regression": [
            p for p in read_jsonl(work_dir / "input" / "regression_plans.jsonl") if p["question_id"] in set(TARGET_REG_QIDS)
        ],
    }
    bf16_maps = {
        s: {(r["question_id"], r["turn"]): r for r in read_jsonl(work_dir / "artifacts" / "evaluations" / f"trained_BF16_{s}.jsonl")}
        for s in plans_by_split
    }
    print(
        "      Targeted turn counts:",
        {s: sum(len(p["turns"]) for p in ps) for s, ps in plans_by_split.items()},
        flush=True,
    )

    print("[3/4] Running 4-way fast ablation ...", flush=True)
    results_summary: dict[str, Any] = {
        "status": "completed",
        "gpu": torch.cuda.get_device_name(0),
        "bf16_loss_64": bf16_loss,
        "configs": {},
        "key_redline_comparison": {},
    }
    key_redline_table: dict[str, dict[str, Any]] = {}

    for cfg in CONFIGS:
        cname = cfg["name"]
        print(f"\n--- Running config: {cname} ({cfg['desc']}) ---", flush=True)
        # Restore pristine BF16 MLP weights
        with torch.no_grad():
            for idx, layer in enumerate(model.model.layers):
                for p in ("gate_proj", "up_proj", "down_proj"):
                    mod = getattr(layer.mlp, p)
                    mod.weight.data.copy_(orig_mlp_weights[f"model.layers.{idx}.mlp.{p}"].to(mod.weight.device))

        hooks = []
        q_cnt = 0
        smooth_alpha = float(cfg["smooth_alpha"])
        skip_layers = cfg["skip_layers"]
        skip_down = cfg["skip_down_layers"]

        for idx, layer in enumerate(model.model.layers):
            share_mlp_in = (idx not in skip_layers) and (smooth_alpha == 0.0)
            if share_mlp_in:
                hooks.append(layer.mlp.register_forward_pre_hook(lambda _m, inp: (fake_quant_a8(inp[0]),) + inp[1:]))

            for p in ("gate_proj", "up_proj", "down_proj"):
                full_name = f"model.layers.{idx}.mlp.{p}"
                mod = getattr(layer.mlp, p)
                if idx in skip_layers or (p == "down_proj" and idx in skip_down):
                    continue
                q_cnt += 1
                s_vec = None
                if smooth_alpha > 0.0:
                    xc = ch_max[full_name].to(mod.weight.device, dtype=torch.float32).clamp(min=1e-5)
                    wc = mod.weight.detach().to(torch.float32).abs().amax(dim=0).clamp(min=1e-5)
                    s_vec = (xc.pow(smooth_alpha) / wc.pow(1.0 - smooth_alpha)).clamp(min=1e-3, max=1e3)
                    with torch.no_grad():
                        sw = (mod.weight.detach().to(torch.float32) * s_vec.unsqueeze(0)).to(mod.weight.dtype)
                        mod.weight.data.copy_(quantize_weight_w4(sw, 128))
                else:
                    with torch.no_grad():
                        mod.weight.data.copy_(quantize_weight_w4(mod.weight.data, 128))

                if share_mlp_in and p in ("gate_proj", "up_proj"):
                    continue

                def make_hook(_s=s_vec):
                    def _h(_m, inp):
                        x = inp[0]
                        if _s is not None:
                            x = (x.to(torch.float32) / _s.to(x.device)).to(x.dtype)
                        return (fake_quant_a8(x),) + inp[1:]

                    return _h

                hooks.append(mod.register_forward_pre_hook(make_hook()))

        loss_info = compute_loss_64(model, tok, work_dir / "input" / "dev_loss.jsonl", 64)
        delta_loss = round(loss_info["loss"] - bf16_loss["loss"], 6)
        print(f"    [{cname}] quantized={q_cnt}/108 | loss={loss_info['loss']} (delta={delta_loss:+.6f}, ppl={loss_info['ppl']})", flush=True)

        split_metrics, recs = eval_selected_plans(model, tok, plans_by_split, bf16_maps)
        print(f"    [{cname}] metrics: {json.dumps(split_metrics, ensure_ascii=False)}", flush=True)

        results_summary["configs"][cname] = {
            "desc": cfg["desc"],
            "quantized_linears": q_cnt,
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

    results_summary["key_redline_comparison"] = key_redline_table
    results_summary["total_elapsed_seconds"] = round(time.monotonic() - t_all, 1)
    write_json(out_dir / "ablation_summary.json", results_summary)

    print("[4/4] Uploading lightweight ablation results to HF ...", flush=True)
    HfApi(token=token).upload_folder(
        repo_id=args.upload_repo,
        folder_path=str(out_dir),
        path_in_repo=args.upload_prefix,
        commit_message="KV260 W4A8 fast 4-way outlier mitigation ablation",
    )
    print("ALL DONE in", results_summary["total_elapsed_seconds"], "s", flush=True)


if __name__ == "__main__":
    main()
