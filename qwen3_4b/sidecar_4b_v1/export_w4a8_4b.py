#!/usr/bin/env python3
"""Export all 36 layers / 108 MLP matrices of pruned Qwen3-4B (FFN7680) to A_W4A8_SIDECAR_V1.

Matches the exact bit-level packing contract `SP_W4A8_128x32_V1` from `quant/export_w4a8/core.py`:
- Pure Python + NumPy, streaming one BF16 tensor at a time from safetensors (low RAM).
- Lossless BF16 -> FP32 promotion, FP32 absmax / 7.0 (zero-group scale = 1.0),
  nearest-ties-to-even (`np.rint`), clamped to [-7, 7], explicit 0x8 nibble ban check.
- Weight layout: [N_tile32][K_group128][k_in_group][16_lane_pairs]; even_lane_low_nibble.
- Scale layout:  [N_tile32][K_group128][lane32], little-endian float32.
- Emits 216 binary files (`l00_gate.w.bin` / `l00_gate.sw.bin` .. `l35_down.w.bin` / `l35_down.sw.bin`)
  plus `manifest.json` (`schema: A_W4A8_SIDECAR_V1`), totaling 1,128,038,400 payload bytes (1,075.78 MiB).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

DEFAULT_SOURCE_REPO = "Mokuyou06/jetson-patient-d02-v2-concise-tl-20261206"
DEFAULT_SOURCE_REV = "44528fd50f20d7dad8133ee4bffaf418057b6457"
DEFAULT_SOURCE_SUBFOLDER = "artifacts/merged_bf16"
CONTRACT_SHA256 = "83bd402b39350710d8689d50f79296e9625e9c75ccb0ecee145f08067c4ee3b6"
EXPECTED_LAYERS = 36
EXPECTED_HIDDEN = 2560
EXPECTED_FFN = 7680
EXPECTED_MATRICES = 108
EXPECTED_W_BYTES = EXPECTED_HIDDEN * EXPECTED_FFN // 2  # 9,830,400
EXPECTED_SW_BYTES = EXPECTED_HIDDEN * (EXPECTED_FFN // 128) * 4  # 614,400 (same for 7680x2560 and 2560x7680)
EXPECTED_TOTAL_BYTES = EXPECTED_MATRICES * (EXPECTED_W_BYTES + EXPECTED_SW_BYTES)  # 1,128,038,400
MAX_DIM_4B = 8192

RECOMMENDED_CPU_FALLBACK_IDS = [
    "l06_down",
    "l16_down",
    "l34_down",
    "l35_gate",
    "l35_up",
    "l35_down",
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def padded_shape(n: int, k: int) -> tuple[int, int]:
    if type(n) is not int or type(k) is not int or not (1 <= n <= MAX_DIM_4B) or not (1 <= k <= MAX_DIM_4B):
        raise ValueError(f"N/K must be integers in 1..{MAX_DIM_4B}, got ({n}, {k})")
    return (n + 31) // 32 * 32, (k + 127) // 128 * 128


def pack_weights_w4a8(w: np.ndarray) -> tuple[bytes, bytes, dict[str, int]]:
    """Vectorized SP_W4A8_128x32_V1 packing matching quant/export_w4a8/core.py bit-for-bit."""
    if not isinstance(w, np.ndarray) or w.dtype != np.dtype("float32") or w.ndim != 2 or not np.isfinite(w).all():
        raise ValueError("finite FP32 2D matrix required; no implicit narrowing")

    n, k = int(w.shape[0]), int(w.shape[1])
    npad, kpad = padded_shape(n, k)
    g = kpad // 128

    if npad == n and kpad == k:
        p = w
    else:
        p = np.zeros((npad, kpad), dtype=np.float32)
        p[:n, :k] = w

    groups = p.reshape(npad, g, 128)
    maxima = np.max(np.abs(groups), axis=2)
    zero_groups = int(np.sum(maxima == 0))

    with np.errstate(under="ignore", over="raise", invalid="raise", divide="raise"):
        sw = np.divide(maxima, np.float32(7), dtype=np.float32)
        sw[maxima == 0] = np.float32(1)
        if not np.isfinite(sw).all() or not (sw > 0).all():
            raise ValueError("FP32 weight scale underflow/nonpositive; do not clamp to epsilon")
        q = np.clip(np.rint(np.divide(groups, sw[:, :, None], dtype=np.float32)), -7, 7).astype(np.int8)

    # Explicit verification that forbidden code -8 (nibble 0x8) is never produced
    if np.any(q == -8):
        raise RuntimeError("Forbidden signed-4 code -8 (0x8) encountered before packing")

    lanes = q.reshape(npad // 32, 32, g, 128).transpose(0, 2, 3, 1)
    bits = lanes.astype(np.uint8) & np.uint8(15)
    packed = (bits[:, :, :, 0::2] | (bits[:, :, :, 1::2] << np.uint8(4))).copy()

    # Byte-level 0x8 scan directly on packed output (matching hardware contains_invalid_w4)
    low_nib = packed & np.uint8(0x0F)
    high_nib = (packed >> np.uint8(4)) & np.uint8(0x0F)
    invalid_nibbles = int(np.sum((low_nib == 8) | (high_nib == 8)))
    if invalid_nibbles != 0:
        raise RuntimeError(f"Packed weight buffer contains {invalid_nibbles} forbidden 0x8 nibbles")

    scales = sw.reshape(npad // 32, 32, g).transpose(0, 2, 1).copy().astype("<f4")
    return packed.tobytes(), scales.tobytes(), {"zero_groups": zero_groups, "invalid_nibbles_0x8": 0}


def read_bf16_tensor_from_safetensors(
    shard_path: Path, tensor_name: str, expected_shape: tuple[int, int]
) -> tuple[np.ndarray, str, list[int], int]:
    """Stream one BF16 tensor directly from a safetensors shard without loading the whole file."""
    with shard_path.open("rb") as f:
        header_len = struct.unpack("<Q", f.read(8))[0]
        header = json.loads(f.read(header_len).decode("utf-8"))
        if tensor_name not in header:
            raise KeyError(f"Tensor {tensor_name} not found in {shard_path.name}")
        meta = header[tensor_name]
        if meta["dtype"] != "BF16":
            raise ValueError(f"Expected BF16 for {tensor_name}, got {meta['dtype']}")
        if tuple(meta["shape"]) != expected_shape:
            raise ValueError(f"Expected shape {expected_shape} for {tensor_name}, got {meta['shape']}")
        off0, off1 = int(meta["data_offsets"][0]), int(meta["data_offsets"][1])
        abs_offset = 8 + header_len + off0
        nbytes = off1 - off0
        expected_bytes = expected_shape[0] * expected_shape[1] * 2
        if nbytes != expected_bytes:
            raise ValueError(f"Byte length mismatch for {tensor_name}: {nbytes} != {expected_bytes}")
        f.seek(abs_offset)
        raw = f.read(nbytes)
        if len(raw) != nbytes:
            raise IOError(f"Short read for {tensor_name}: {len(raw)} != {nbytes}")

    tensor_sha = hashlib.sha256(raw).hexdigest()
    fp32 = (np.frombuffer(raw, dtype="<u2").astype("<u4") << np.uint32(16)).view("<f4").reshape(expected_shape)
    return fp32, tensor_sha, [off0, off1], abs_offset


def run_self_test(orig_core_path: Path | None = None) -> None:
    rng = np.random.default_rng(20261206)
    # Test both small matrix (against original core.py if present) and 4B full shapes
    w_small = rng.normal(0.0, 0.25, size=(256, 512)).astype(np.float32)
    w_small[0, :128] = 0.0
    w_small[31, 256:384] = 0.0
    packed, scales, stats = pack_weights_w4a8(w_small)
    assert len(packed) == 256 * 512 // 2
    assert len(scales) == 256 * (512 // 128) * 4
    assert stats["zero_groups"] == 2
    assert stats["invalid_nibbles_0x8"] == 0

    if orig_core_path and orig_core_path.is_file():
        import importlib.util

        spec = importlib.util.spec_from_file_location("orig_core", orig_core_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        ref_w, ref_sw = mod.weights(w_small)
        assert packed == ref_w, "Packed W4 bytes differ from original quant/export_w4a8/core.py!"
        assert scales == ref_sw, "Packed FP32 scales differ from original quant/export_w4a8/core.py!"
        print("[SELF-TEST OK] Bit-exact match against original D:/KV260-A10/project/quant/export_w4a8/core.py!")

    # Verify 4B gate/up and down exact byte counts
    for label, shape_nk in [("gate_up_4b", (EXPECTED_FFN, EXPECTED_HIDDEN)), ("down_4b", (EXPECTED_HIDDEN, EXPECTED_FFN))]:
        w4b = rng.normal(0.0, 0.05, size=shape_nk).astype(np.float32)
        pw, ps, st = pack_weights_w4a8(w4b)
        assert len(pw) == EXPECTED_W_BYTES, f"{label} w.bin size mismatch: {len(pw)}"
        assert len(ps) == EXPECTED_SW_BYTES, f"{label} sw.bin size mismatch: {len(ps)}"
        assert st["invalid_nibbles_0x8"] == 0
        del w4b, pw, ps

    print(
        f"[SELF-TEST OK] 4B shapes (7680x2560 & 2560x7680) verified: "
        f"w.bin={EXPECTED_W_BYTES:,} B, sw.bin={EXPECTED_SW_BYTES:,} B, "
        f"108-matrix total={EXPECTED_TOTAL_BYTES:,} B ({EXPECTED_TOTAL_BYTES/1024/1024:.2f} MiB)"
    )


def export_sidecar(
    model_dir: Path,
    output_dir: Path,
    source_repo: str,
    source_revision: str,
    source_subfolder: str,
) -> dict[str, Any]:
    t0 = time.monotonic()
    output_dir.mkdir(parents=True, exist_ok=True)

    cfg_path = model_dir / "config.json"
    idx_path = model_dir / "model.safetensors.index.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    idx = json.loads(idx_path.read_text(encoding="utf-8"))

    if cfg.get("model_type") != "qwen3":
        raise ValueError(f"Expected model_type=qwen3, got {cfg.get('model_type')}")
    if cfg.get("num_hidden_layers") != EXPECTED_LAYERS:
        raise ValueError(f"Expected {EXPECTED_LAYERS} layers, got {cfg.get('num_hidden_layers')}")
    if cfg.get("hidden_size") != EXPECTED_HIDDEN or cfg.get("intermediate_size") != EXPECTED_FFN:
        raise ValueError(
            f"Expected hidden={EXPECTED_HIDDEN}, intermediate={EXPECTED_FFN}, "
            f"got {cfg.get('hidden_size')}, {cfg.get('intermediate_size')}"
        )

    weight_map: dict[str, str] = idx["weight_map"]

    # Precompute source shard SHA-256 once per shard (only 3 files)
    shard_names = sorted({weight_map[f"model.layers.{l}.mlp.{op}_proj.weight"] for l in range(EXPECTED_LAYERS) for op in ("gate", "up", "down")})
    print(f"[1/3] Hashing {len(shard_names)} source BF16 safetensors shards ...", flush=True)
    shard_shas = {name: sha256_file(model_dir / name) for name in shard_names}
    config_sha = sha256_file(cfg_path)
    index_sha = sha256_file(idx_path)

    print(f"[2/3] Packing {EXPECTED_MATRICES} MLP matrices to {output_dir} ...", flush=True)
    entries: list[dict[str, Any]] = []
    total_zero_groups = 0

    for layer in range(EXPECTED_LAYERS):
        for op in ("gate", "up", "down"):
            tensor_name = f"model.layers.{layer}.mlp.{op}_proj.weight"
            shard_name = weight_map[tensor_name]
            expected_shape = (EXPECTED_HIDDEN, EXPECTED_FFN) if op == "down" else (EXPECTED_FFN, EXPECTED_HIDDEN)
            w_fp32, tensor_sha, data_offsets, abs_offset = read_bf16_tensor_from_safetensors(
                model_dir / shard_name, tensor_name, expected_shape
            )
            packed, scales, stats = pack_weights_w4a8(w_fp32)
            total_zero_groups += stats["zero_groups"]

            prefix = f"l{layer:02d}_{op}"
            files_meta: dict[str, Any] = {}
            for suffix, raw_bytes, dtype_str in (
                ("w.bin", packed, "uint8_packed_signed4"),
                ("sw.bin", scales, "float32_le"),
            ):
                fname = f"{prefix}.{suffix}"
                fpath = output_dir / fname
                fpath.write_bytes(raw_bytes)
                files_meta[suffix] = {
                    "file": fname,
                    "bytes": len(raw_bytes),
                    "sha256": hashlib.sha256(raw_bytes).hexdigest(),
                    "dtype": dtype_str,
                }

            n, k = expected_shape
            entries.append(
                {
                    "id": prefix,
                    "layer": layer,
                    "op": op,
                    "N": n,
                    "K": k,
                    "Np": n,
                    "Kp": k,
                    "G": k // 128,
                    "source_tensor": tensor_name,
                    "source_tensor_sha256": tensor_sha,
                    "source_file": shard_name,
                    "source_file_sha256": shard_shas[shard_name],
                    "source_dtype": "BF16",
                    "source_shape_NK": [n, k],
                    "data_offsets": data_offsets,
                    "absolute_offset": abs_offset,
                    "orientation": "Y=X@W.T; contiguous source [N,K]; no transpose",
                    "bias": None,
                    "padding_weight_code": 0,
                    "padding_scale": 1,
                    "recommended_cpu_fallback": prefix in RECOMMENDED_CPU_FALLBACK_IDS,
                    "files": files_meta,
                }
            )
            del w_fp32, packed, scales

        if (layer + 1) % 6 == 0 or layer == EXPECTED_LAYERS - 1:
            print(
                f"      Layer {layer + 1:2d}/{EXPECTED_LAYERS} done ({(layer + 1) * 3:3d}/{EXPECTED_MATRICES} matrices, {time.monotonic() - t0:.1f}s)",
                flush=True,
            )

    total_bytes = sum(f["bytes"] for e in entries for f in e["files"].values())
    if len(entries) != EXPECTED_MATRICES or total_bytes != EXPECTED_TOTAL_BYTES:
        raise ValueError(f"Unexpected export size: entries={len(entries)}, bytes={total_bytes} != {EXPECTED_TOTAL_BYTES}")

    print("[3/3] Writing manifest.json and verifying SHA-256 ...", flush=True)
    producer_sha = sha256_file(Path(__file__).resolve())
    manifest = {
        "schema": "A_W4A8_SIDECAR_V1",
        "contract": "SP_W4A8_128x32_V1",
        "contract_sha256": CONTRACT_SHA256,
        "model": f"{source_repo}/{source_subfolder}",
        "model_architecture": "Qwen3ForCausalLM",
        "num_hidden_layers": EXPECTED_LAYERS,
        "hidden_size": EXPECTED_HIDDEN,
        "intermediate_size": EXPECTED_FFN,
        "source_repo": source_repo,
        "source_revision": source_revision,
        "source_subfolder": source_subfolder,
        "source_config_sha256": config_sha,
        "source_index_sha256": index_sha,
        "source_shard_sha256": shard_shas,
        "endian": "little",
        "weight_layout": "[N_tile32][K_group128][k_in_group][16_lane_pairs]; even_lane_low_nibble",
        "scale_layout": "[N_tile32][K_group128][lane32]",
        "precision": "BF16 losslessly promoted FP32; FP32 absmax/7 and w/scale; ties-to-even; FP32 scale underflow/nonfinite rejected; no epsilon/FTZ",
        "W_range": [-7, 7],
        "A_range": [-127, 127],
        "group_K": 128,
        "tile_N": 32,
        "zero_group_scale": 1,
        "invalid_w4_code_0x8_count": 0,
        "total_zero_groups": total_zero_groups,
        "matrix_count": len(entries),
        "payload_bytes": total_bytes,
        "binary_header_bytes": 0,
        "binary_alignment_bytes": 0,
        "recommended_cpu_fallback_config": {
            "name": "skip_down_6_16_34_L35full",
            "cpu_fallback_ids": RECOMMENDED_CPU_FALLBACK_IDS,
            "fpga_matrix_count": EXPECTED_MATRICES - len(RECOMMENDED_CPU_FALLBACK_IDS),
            "fpga_payload_bytes": (EXPECTED_MATRICES - len(RECOMMENDED_CPU_FALLBACK_IDS)) * (EXPECTED_W_BYTES + EXPECTED_SW_BYTES),
            "note": "All 108 matrices are physically exported. Routing the 6 outlier matrices to CPU avoids person/drug mix-up redline and saves 59.77 MiB CMA.",
        },
        "bridge_porting_note": "Each 4B .w.bin is 9,830,400 bytes (9.375 MiB), exceeding the 0.8B 8 MiB hash guard in bridge.cpp; bump that guard to >= 16 MiB on A-side.",
        "entries": entries,
        "producer": {"export_w4a8_4b.py": producer_sha},
        "numpy": np.__version__,
        "license": "apache-2.0",
        "embedding_head": "Not exported; original shared embedding/head preserved in runtime",
        "runtime_download": False,
    }
    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = {
        "status": "completed",
        "matrices": len(entries),
        "payload_bytes": total_bytes,
        "payload_mib": round(total_bytes / 1024 / 1024, 3),
        "manifest_bytes": manifest_path.stat().st_size,
        "manifest_sha256": sha256_file(manifest_path),
        "invalid_w4_code_0x8_count": 0,
        "total_zero_groups": total_zero_groups,
        "elapsed_seconds": round(time.monotonic() - t0, 2),
    }
    (output_dir / "export_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Export Qwen3-4B (FFN7680) BF16 safetensors to A_W4A8_SIDECAR_V1")
    parser.add_argument("--self-test", action="store_true", help="Run bit-exact packing self-test and exit")
    parser.add_argument("--orig-core", type=Path, default=None, help="Optional path to original 0.8B core.py for bit-exact comparison")
    parser.add_argument("--model-dir", type=Path, default=None, help="Local directory containing merged_bf16 safetensors")
    parser.add_argument("--source-repo", default=DEFAULT_SOURCE_REPO)
    parser.add_argument("--source-revision", default=DEFAULT_SOURCE_REV)
    parser.add_argument("--source-subfolder", default=DEFAULT_SOURCE_SUBFOLDER)
    parser.add_argument("--download-dir", type=Path, default=Path("/tmp/kv260_bf16_src"))
    parser.add_argument("--output-dir", type=Path, default=Path("/tmp/kv260_w4a8_sidecar_4b_v1"))
    parser.add_argument("--upload-repo", default="", help="Optional HF repo to upload the 1.05 GiB sidecar")
    parser.add_argument("--upload-prefix", default="artifacts/kv260_w4a8_sidecar_4b_v1")
    args = parser.parse_args()

    if args.self_test:
        run_self_test(args.orig_core)
        return

    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_HUB_TOKEN")

    if args.model_dir is not None:
        model_dir = args.model_dir
    else:
        from huggingface_hub import snapshot_download

        print(f"[0/3] Downloading {args.source_repo}@{args.source_revision[:10]} ({args.source_subfolder}) ...", flush=True)
        root = Path(
            snapshot_download(
                repo_id=args.source_repo,
                revision=args.source_revision,
                token=token,
                local_dir=str(args.download_dir),
                allow_patterns=[f"{args.source_subfolder}/*"],
            )
        )
        model_dir = root / args.source_subfolder

    export_sidecar(
        model_dir=model_dir,
        output_dir=args.output_dir,
        source_repo=args.source_repo,
        source_revision=args.source_revision,
        source_subfolder=args.source_subfolder,
    )

    if args.upload_repo:
        from huggingface_hub import HfApi

        print(f"[upload] Uploading 108-matrix sidecar (1.05 GiB) to {args.upload_repo}/{args.upload_prefix} ...", flush=True)
        HfApi(token=token).upload_folder(
            repo_id=args.upload_repo,
            folder_path=str(args.output_dir),
            path_in_repo=args.upload_prefix,
            commit_message="Upload KV260 Qwen3-4B (FFN7680) 108-matrix A_W4A8_SIDECAR_V1 weights & manifest",
        )
        print("[upload] Done.", flush=True)


if __name__ == "__main__":
    main()
