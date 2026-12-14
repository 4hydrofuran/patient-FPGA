#!/usr/bin/env python3
"""Build complete 28-layer Qwen3-1.7B fused W4A8 MLP weight pack + Layer-0 golden samples.

Matches `work/mlp_fusion_1p7b/pack_fused_weights.py` and `w4a8_mlp.cpp` bit-for-bit:
- Source: `Mokuyou06/jetson-patient-qwen3-1p7b-v2-concise-tl-20261213` @ `3fde3382fe550837c8daee89e84d58da69c4b7ea`
  (`artifacts/merged_bf16`, 28 layers, hidden=2048, ffn=6144).
- Per-projection W4A8 (`SP_W4A8_128x32_V1`):
  - gate/up: N=6144, K=2048 (16 groups) -> w=6,291,456 B, sw=393,216 B
  - down:    N=2048, K=6144 (48 groups) -> w=6,291,456 B, sw=393,216 B
  - 0x8 reserved nibble explicitly forbidden and verified == 0 on every byte.
- 3-in-1 fused layer files (`gate -> up -> down`):
  - `layerXX_mlp_fused.w.bin`:  18,874,368 B (18.000 MiB)
  - `layerXX_mlp_fused.sw.bin`:  1,179,648 B ( 1.125 MiB)
  - Total per layer:            20,054,016 B (19.125 MiB)
  - All 28 layers:             561,512,448 B (535.500 MiB)
  - Recommended 24/28 offload (skip L1, L2, L3, L27): 459.000 MiB
- Also generates real Layer-0 golden verification fixtures for T=1 and T=8 using exact
  hardware accumulation order (`w4a8_mlp.cpp` + `mlp_postprocess.cpp`), and optionally mirrors
  the same-source `Q4_K_M` GGUF and provenance files to the target HF org repository.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
import time
from pathlib import Path
from typing import Any

import numpy as np

SOURCE_REPO = "Mokuyou06/jetson-patient-qwen3-1p7b-v2-concise-tl-20261213"
SOURCE_REV = "3fde3382fe550837c8daee89e84d58da69c4b7ea"
SOURCE_SUBFOLDER = "artifacts/merged_bf16"
SOURCE_GGUF_REL = "artifacts/gguf/qwen3_1p7b_v2_concise_tl_20261213_Q4_K_M.gguf"
EXPECTED_GGUF_SHA256 = "df86bc44bdfe52ccd07b3ad9c536d28b97a1bece8be78f0022ea0329b718bf4c"

NUM_LAYERS = 28
MODEL_WIDTH = 2048
HIDDEN_WIDTH = 6144
TILE_N = 32
GROUP_K = 128
PROJ_ORDER = ("gate", "up", "down")
PROJ_W_BYTES = MODEL_WIDTH * HIDDEN_WIDTH // 2  # 6,291,456
PROJ_SW_BYTES = MODEL_WIDTH * (HIDDEN_WIDTH // GROUP_K) * 4  # 393,216 (same for 6144x2048 & 2048x6144)
FUSED_W_BYTES = PROJ_W_BYTES * 3  # 18,874,368
FUSED_SW_BYTES = PROJ_SW_BYTES * 3  # 1,179,648
TOTAL_28L_BYTES = NUM_LAYERS * (FUSED_W_BYTES + FUSED_SW_BYTES)  # 561,512,448

RECOMMENDED_SKIP_LAYERS = [1, 2, 3, 27]
RECOMMENDED_OFFLOAD_LAYERS = [i for i in range(NUM_LAYERS) if i not in RECOMMENDED_SKIP_LAYERS]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(16 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pack_weights_w4a8(w_fp32: np.ndarray) -> tuple[bytes, bytes, dict[str, int]]:
    """Exact SP_W4A8_128x32_V1 packing matching quant/export_w4a8/core.py bit-for-bit."""
    if w_fp32.dtype != np.dtype("float32") or w_fp32.ndim != 2 or not np.isfinite(w_fp32).all():
        raise ValueError("Expected finite FP32 2D tensor")
    n, k = int(w_fp32.shape[0]), int(w_fp32.shape[1])
    if n % TILE_N != 0 or k % GROUP_K != 0:
        raise ValueError(f"Unaligned shape ({n}, {k})")
    g = k // GROUP_K
    groups = w_fp32.reshape(n, g, GROUP_K)
    maxima = np.max(np.abs(groups), axis=2)
    zero_groups = int(np.sum(maxima == 0))

    with np.errstate(under="ignore", over="raise", invalid="raise", divide="raise"):
        sw = np.divide(maxima, np.float32(7), dtype=np.float32)
        sw[maxima == 0] = np.float32(1)
        if not np.isfinite(sw).all() or not (sw > 0).all():
            raise ValueError("FP32 weight scale underflow/nonpositive")
        q = np.clip(np.rint(np.divide(groups, sw[:, :, None], dtype=np.float32)), -7, 7).astype(np.int8)

    if np.any(q == -8):
        raise RuntimeError("Illegal -8 (0x8) code before packing")

    lanes = q.reshape(n // TILE_N, TILE_N, g, GROUP_K).transpose(0, 2, 3, 1)
    bits = lanes.astype(np.uint8) & np.uint8(15)
    packed = (bits[:, :, :, 0::2] | (bits[:, :, :, 1::2] << np.uint8(4))).copy()

    # Byte-level 0x8 check matching hardware & pack_fused_weights.py
    low_nib = packed & np.uint8(0x0F)
    high_nib = (packed >> np.uint8(4)) & np.uint8(0x0F)
    bad = int(np.sum((low_nib == 8) | (high_nib == 8)))
    if bad != 0:
        raise RuntimeError(f"Found {bad} illegal 0x8 nibbles after packing")

    scales = sw.reshape(n // TILE_N, TILE_N, g).transpose(0, 2, 1).copy().astype("<f4")
    return packed.tobytes(), scales.tobytes(), {"zero_groups": zero_groups, "invalid_w4_0x8": 0}


def unpack_w4_proj(w_bytes: bytes, sw_bytes: bytes, n: int, k: int) -> tuple[np.ndarray, np.ndarray]:
    """Decode packed [N_tile32][G][128][16] bytes back to signed int8 [N_tile32, G, 128, 32] and FP32 scales."""
    g = k // GROUP_K
    packed = np.frombuffer(w_bytes, dtype=np.uint8).reshape(n // TILE_N, g, GROUP_K, 16)
    low = (packed & np.uint8(0x0F)).astype(np.int8)
    high = ((packed >> np.uint8(4)) & np.uint8(0x0F)).astype(np.int8)
    low = np.where(low >= 8, low - 16, low)
    high = np.where(high >= 8, high - 16, high)
    q = np.empty((n // TILE_N, g, GROUP_K, TILE_N), dtype=np.int8)
    q[:, :, :, 0::2] = low
    q[:, :, :, 1::2] = high
    sw = np.frombuffer(sw_bytes, dtype="<f4").reshape(n // TILE_N, g, TILE_N)
    return q, sw


def hw_exact_linear(w_bytes: bytes, sw_bytes: bytes, x_i8: np.ndarray, sx_f32: np.ndarray, n: int, k: int) -> np.ndarray:
    """Exact hardware accumulation order from w4a8_mlp.cpp:
    For each group g=0..G-1 in increasing order: totals += (FP32(int32_dot) * sw) * sx.
    """
    t = int(x_i8.shape[0])
    g = k // GROUP_K
    q_w, sw = unpack_w4_proj(w_bytes, sw_bytes, n, k)  # q_w: [Nt, G, 128, 32], sw: [Nt, G, 32]
    nt = n // TILE_N
    totals = np.zeros((t, nt, TILE_N), dtype=np.float32)
    for gi in range(g):
        x_blk = x_i8[:, gi * GROUP_K : (gi + 1) * GROUP_K].astype(np.int32)  # [T, 128]
        w_blk = q_w[:, gi, :, :].astype(np.int32)  # [Nt, 128, 32]
        # int32 dot product per tile & lane -> [T, Nt, 32]
        dots = np.einsum("tk,nkl->tnl", x_blk, w_blk, optimize=True).astype(np.int32)
        term = np.multiply(
            np.multiply(dots.astype(np.float32), sw[:, gi, :][None, :, :], dtype=np.float32),
            sx_f32[:, None, None],
            dtype=np.float32,
        )
        totals = np.add(totals, term, dtype=np.float32)
    return totals.reshape(t, n)


def hw_exact_fused_mlp(
    fused_w: bytes,
    fused_sw: bytes,
    x_i8: np.ndarray,
    sx_f32: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Exact hardware reference for w4a8_mlp_1p7b (gate -> up -> SwiGLU -> A8 quant -> down)."""
    w_gate = fused_w[0:PROJ_W_BYTES]
    w_up = fused_w[PROJ_W_BYTES : PROJ_W_BYTES * 2]
    w_down = fused_w[PROJ_W_BYTES * 2 : FUSED_W_BYTES]
    sw_gate = fused_sw[0:PROJ_SW_BYTES]
    sw_up = fused_sw[PROJ_SW_BYTES : PROJ_SW_BYTES * 2]
    sw_down = fused_sw[PROJ_SW_BYTES * 2 : FUSED_SW_BYTES]

    gate_out = hw_exact_linear(w_gate, sw_gate, x_i8, sx_f32, HIDDEN_WIDTH, MODEL_WIDTH)
    up_out = hw_exact_linear(w_up, sw_up, x_i8, sx_f32, HIDDEN_WIDTH, MODEL_WIDTH)

    # Exact FP32 SwiGLU matching mlp_postprocess.cpp
    neg_g = np.negative(gate_out, dtype=np.float32)
    silu = np.divide(gate_out, np.add(np.float32(1.0), np.exp(neg_g, dtype=np.float32), dtype=np.float32), dtype=np.float32)
    prod = np.multiply(silu, up_out, dtype=np.float32)
    if not np.isfinite(prod).all():
        raise RuntimeError("Non-finite SwiGLU in golden fixture")

    # Exact FP32 row A8 quantization matching mlp_postprocess.cpp (ties-to-even, clamp [-127, 127])
    absmax = np.max(np.abs(prod), axis=1).astype(np.float32)
    s_mid = np.where(absmax == 0.0, np.float32(1.0), np.divide(absmax, np.float32(127.0), dtype=np.float32)).astype(np.float32)
    normed = np.divide(prod, s_mid[:, None], dtype=np.float32)
    q_mid = np.clip(np.rint(normed), -127.0, 127.0).astype(np.int8)

    down_out = hw_exact_linear(w_down, sw_down, q_mid, s_mid, MODEL_WIDTH, HIDDEN_WIDTH)
    return down_out.astype("<f4"), q_mid, s_mid.astype("<f4")


def read_bf16_tensor(shard_path: Path, tensor_name: str, expected_shape: tuple[int, int]) -> tuple[np.ndarray, str]:
    with shard_path.open("rb") as f:
        hl = struct.unpack("<Q", f.read(8))[0]
        header = json.loads(f.read(hl).decode("utf-8"))
        meta = header[tensor_name]
        if meta["dtype"] != "BF16" or tuple(meta["shape"]) != expected_shape:
            raise ValueError(f"Mismatch on {tensor_name}: {meta}")
        off0, off1 = int(meta["data_offsets"][0]), int(meta["data_offsets"][1])
        f.seek(8 + hl + off0)
        raw = f.read(off1 - off0)
    t_sha = sha256_bytes(raw)
    fp32 = (np.frombuffer(raw, dtype="<u2").astype("<u4") << np.uint32(16)).view("<f4").reshape(expected_shape)
    return fp32, t_sha


def generate_layer0_fixtures(fused_w: bytes, fused_sw: bytes, out_dir: Path) -> dict[str, Any]:
    """Generate deterministic real-Layer-0 golden verification fixtures for T=1 and T=8."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(20261214)

    # Generate realistic bounded INT8 inputs (T=8, last row all zeros to test zero-row edge case too!)
    x_full = rng.integers(-90, 91, size=(8, MODEL_WIDTH), dtype=np.int8)
    x_full[7, :] = 0
    sx_full = np.array([0.015625, 0.0234375, 0.03125, 0.01953125, 0.02734375, 0.01171875, 0.03515625, 1.0], dtype="<f4")

    cases_meta: dict[str, Any] = {}
    for t in (1, 8):
        x_t = x_full[:t].copy()
        sx_t = sx_full[:t].copy()
        y_t, q_mid_t, s_mid_t = hw_exact_fused_mlp(fused_w, fused_sw, x_t, sx_t)

        in_name = f"layer00_t{t}_input.bin"
        sc_name = f"layer00_t{t}_input_scales.bin"
        out_name = f"layer00_t{t}_expected_output.bin"
        mid_name = f"layer00_t{t}_mid_q_a8.bin"
        mid_s_name = f"layer00_t{t}_mid_scales.bin"

        (out_dir / in_name).write_bytes(x_t.tobytes())
        (out_dir / sc_name).write_bytes(sx_t.tobytes())
        (out_dir / out_name).write_bytes(y_t.tobytes())
        (out_dir / mid_name).write_bytes(q_mid_t.tobytes())
        (out_dir / mid_s_name).write_bytes(s_mid_t.tobytes())

        cases_meta[f"t{t}"] = {
            "token_count": t,
            "layer": 0,
            "zero_row_included": bool(t == 8),
            "expected_status": 0,
            "files": {
                "input": {"file": in_name, "dtype": "int8", "shape": [t, MODEL_WIDTH], "bytes": x_t.nbytes, "sha256": sha256_file(out_dir / in_name)},
                "input_scales": {"file": sc_name, "dtype": "float32_le", "shape": [t], "bytes": sx_t.nbytes, "sha256": sha256_file(out_dir / sc_name)},
                "expected_output": {"file": out_name, "dtype": "float32_le", "shape": [t, MODEL_WIDTH], "bytes": y_t.nbytes, "sha256": sha256_file(out_dir / out_name)},
                "mid_q_a8": {"file": mid_name, "dtype": "int8", "shape": [t, HIDDEN_WIDTH], "bytes": q_mid_t.nbytes, "sha256": sha256_file(out_dir / mid_name)},
                "mid_scales": {"file": mid_s_name, "dtype": "float32_le", "shape": [t], "bytes": s_mid_t.nbytes, "sha256": sha256_file(out_dir / mid_s_name)},
            },
            "output_absmax": float(np.max(np.abs(y_t))),
            "output_first8_row0": [round(float(v), 6) for v in y_t[0, :8]],
        }
        print(f"[fixture] Generated Layer-0 T={t}: output_absmax={cases_meta[f't{t}']['output_absmax']:.4f}", flush=True)

    manifest = {
        "schema": "qwen3_1p7b_layer0_golden_v1",
        "contract": "SP_W4A8_128x32_V1",
        "layer": 0,
        "layer0_fused_w_sha256": sha256_bytes(fused_w),
        "layer0_fused_sw_sha256": sha256_bytes(fused_sw),
        "tolerance_note": "Host/board fp32 output should match expected_output bit-for-bit (or <=1e-5 if host/kernel FP ordering differs).",
        "cases": cases_meta,
    }
    (out_dir / "verify_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def run_self_test() -> None:
    rng = np.random.default_rng(123)
    w_g = rng.normal(0.0, 0.05, size=(HIDDEN_WIDTH, MODEL_WIDTH)).astype(np.float32)
    w_u = rng.normal(0.0, 0.05, size=(HIDDEN_WIDTH, MODEL_WIDTH)).astype(np.float32)
    w_d = rng.normal(0.0, 0.05, size=(MODEL_WIDTH, HIDDEN_WIDTH)).astype(np.float32)
    pw_g, ps_g, _ = pack_weights_w4a8(w_g)
    pw_u, ps_u, _ = pack_weights_w4a8(w_u)
    pw_d, ps_d, _ = pack_weights_w4a8(w_d)
    assert len(pw_g) == PROJ_W_BYTES and len(ps_g) == PROJ_SW_BYTES
    assert len(pw_d) == PROJ_W_BYTES and len(ps_d) == PROJ_SW_BYTES
    fused_w = pw_g + pw_u + pw_d
    fused_sw = ps_g + ps_u + ps_d
    assert len(fused_w) == FUSED_W_BYTES and len(fused_sw) == FUSED_SW_BYTES
    x = rng.integers(-64, 65, size=(2, MODEL_WIDTH), dtype=np.int8)
    sx = np.array([0.02, 0.03], dtype="<f4")
    y, qm, sm = hw_exact_fused_mlp(fused_w, fused_sw, x, sx)
    assert y.shape == (2, MODEL_WIDTH) and np.isfinite(y).all()
    assert qm.shape == (2, HIDDEN_WIDTH) and sm.shape == (2,)
    print(f"[SELF-TEST OK] 1.7B fused layer w={len(fused_w):,} B, sw={len(fused_sw):,} B, 28L={TOTAL_28L_BYTES/1024/1024:.2f} MiB, golden y_absmax={float(np.max(np.abs(y))):.4f}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build & upload Qwen3-1.7B 28L fused W4A8 weight pack + Layer-0 golden fixtures")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--work-dir", type=Path, default=Path("/tmp/kv260_1p7b_pack_work"))
    parser.add_argument("--out-dir", type=Path, default=Path("/tmp/kv260_1p7b_fused_bundle"))
    parser.add_argument("--upload-repo", default="", help="Target HF repo (e.g. JetsonPatient/kv260-qwen3-1p7b-w4a8-fused-20261214)")
    parser.add_argument("--include-gguf", action="store_true", help="Also mirror same-source Q4_K_M GGUF + provenance into gguf/")
    args = parser.parse_args()

    if args.self_test:
        run_self_test()
        return

    from huggingface_hub import HfApi, hf_hub_download, snapshot_download

    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    token = os.environ["HF_TOKEN"]
    t0 = time.monotonic()

    print(f"[1/4] Downloading locked 1.7B BF16 from {SOURCE_REPO}@{SOURCE_REV[:10]} ...", flush=True)
    src_root = Path(
        snapshot_download(
            repo_id=SOURCE_REPO,
            revision=SOURCE_REV,
            token=token,
            local_dir=str(args.work_dir),
            allow_patterns=[f"{SOURCE_SUBFOLDER}/*"],
        )
    )
    model_dir = src_root / SOURCE_SUBFOLDER
    cfg = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))
    idx = json.loads((model_dir / "model.safetensors.index.json").read_text(encoding="utf-8"))
    assert cfg["num_hidden_layers"] == NUM_LAYERS and cfg["hidden_size"] == MODEL_WIDTH and cfg["intermediate_size"] == HIDDEN_WIDTH
    weight_map = idx["weight_map"]

    fused_dir = args.out_dir / "fused_weights"
    fused_dir.mkdir(parents=True, exist_ok=True)
    fixture_dir = args.out_dir / "layer0_verify"

    print(f"[2/4] Packing all {NUM_LAYERS} fused MLP layers (84 projections -> 56 fused files) ...", flush=True)
    layer_entries: list[dict[str, Any]] = []
    layer0_fused_w = b""
    layer0_fused_sw = b""

    for layer in range(NUM_LAYERS):
        w_chunks = []
        sw_chunks = []
        src_w_sha = {}
        src_sw_sha = {}
        src_tensor_sha = {}

        for proj in PROJ_ORDER:
            tname = f"model.layers.{layer}.mlp.{proj}_proj.weight"
            shard = weight_map[tname]
            shape_nk = (MODEL_WIDTH, HIDDEN_WIDTH) if proj == "down" else (HIDDEN_WIDTH, MODEL_WIDTH)
            w_fp32, t_sha = read_bf16_tensor(model_dir / shard, tname, shape_nk)
            pw, ps, _ = pack_weights_w4a8(w_fp32)
            assert len(pw) == PROJ_W_BYTES and len(ps) == PROJ_SW_BYTES
            w_chunks.append(pw)
            sw_chunks.append(ps)
            src_w_sha[proj] = sha256_bytes(pw)
            src_sw_sha[proj] = sha256_bytes(ps)
            src_tensor_sha[proj] = t_sha
            del w_fp32

        fused_w = b"".join(w_chunks)
        fused_sw = b"".join(sw_chunks)
        assert len(fused_w) == FUSED_W_BYTES and len(fused_sw) == FUSED_SW_BYTES

        out_w = fused_dir / f"layer{layer:02d}_mlp_fused.w.bin"
        out_sw = fused_dir / f"layer{layer:02d}_mlp_fused.sw.bin"
        out_w.write_bytes(fused_w)
        out_sw.write_bytes(fused_sw)

        if layer == 0:
            layer0_fused_w = fused_w
            layer0_fused_sw = fused_sw

        layer_entries.append(
            {
                "layer": layer,
                "recommended_fpga_offload": layer not in RECOMMENDED_SKIP_LAYERS,
                "w_file": out_w.name,
                "w_bytes": len(fused_w),
                "w_sha256": sha256_bytes(fused_w),
                "sw_file": out_sw.name,
                "sw_bytes": len(fused_sw),
                "sw_sha256": sha256_bytes(fused_sw),
                "invalid_w4_0x8_checked": True,
                "invalid_w4_0x8_count": 0,
                "source_w_sha256": src_w_sha,
                "source_sw_sha256": src_sw_sha,
                "source_bf16_tensor_sha256": src_tensor_sha,
            }
        )
        del w_chunks, sw_chunks, fused_w, fused_sw
        if (layer + 1) % 7 == 0:
            print(f"      Packed {layer + 1}/{NUM_LAYERS} layers ({time.monotonic() - t0:.1f}s)", flush=True)

    manifest = {
        "schema": "qwen3_1p7b_mlp_fused_v1",
        "contract": "SP_W4A8_128x32_V1",
        "source_repo": SOURCE_REPO,
        "source_revision": SOURCE_REV,
        "source_subfolder": SOURCE_SUBFOLDER,
        "model_width": MODEL_WIDTH,
        "hidden_width": HIDDEN_WIDTH,
        "projection_order": list(PROJ_ORDER),
        "weight_offsets_bytes": {
            "gate": 0,
            "up": PROJ_W_BYTES,
            "down": PROJ_W_BYTES * 2,
            "total": FUSED_W_BYTES,
        },
        "scale_offsets_bytes": {
            "gate": 0,
            "up": PROJ_SW_BYTES,
            "down": PROJ_SW_BYTES * 2,
            "total": FUSED_SW_BYTES,
        },
        "scale_offsets_elements": {
            "gate": 0,
            "up": 98304,
            "down": 196608,
            "total": 294912,
        },
        "layer_count": len(layer_entries),
        "total_payload_bytes": TOTAL_28L_BYTES,
        "recommended_deployment": {
            "policy": "skip_L1_L2_L3_L27",
            "offload_layers": RECOMMENDED_OFFLOAD_LAYERS,
            "skip_layers_cpu": RECOMMENDED_SKIP_LAYERS,
            "offload_layer_count": len(RECOMMENDED_OFFLOAD_LAYERS),
            "offload_payload_mib": round(len(RECOMMENDED_OFFLOAD_LAYERS) * 19.125, 3),
            "note": "All 28 layers are exported. Offloading L0 & L4..L26 (24/28 = 459.0 MiB) avoids L2 (17,664) & L27 (2,528) outliers and ensures w4a8_mlp_1p7b.xo runs safely without re-synthesis.",
        },
        "layers": layer_entries,
    }
    mf_path = fused_dir / "fused_manifest.json"
    mf_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"      Wrote {mf_path} (sha256={sha256_file(mf_path)})", flush=True)

    print("[3/4] Generating real Layer-0 golden verification fixtures (T=1 & T=8) ...", flush=True)
    generate_layer0_fixtures(layer0_fused_w, layer0_fused_sw, fixture_dir)

    if args.include_gguf:
        print("[3b/4] Mirroring same-source Q4_K_M GGUF and export provenance ...", flush=True)
        gguf_dir = args.out_dir / "gguf"
        gguf_dir.mkdir(parents=True, exist_ok=True)
        for rel, dst_name in (
            (SOURCE_GGUF_REL, "qwen3_1p7b_v2_concise_tl_20261213_Q4_K_M.gguf"),
            ("artifacts/quantization_summary.json", "quantization_summary.json"),
            ("artifacts/completion.json", "completion.json"),
        ):
            p = hf_hub_download(repo_id=SOURCE_REPO, filename=rel, revision=SOURCE_REV, token=token)
            shutil.copyfile(p, gguf_dir / dst_name)
        g_sha = sha256_file(gguf_dir / "qwen3_1p7b_v2_concise_tl_20261213_Q4_K_M.gguf")
        assert g_sha == EXPECTED_GGUF_SHA256, f"GGUF SHA mismatch: {g_sha} != {EXPECTED_GGUF_SHA256}"
        print(f"      Verified same-source Q4_K_M GGUF SHA-256: {g_sha}", flush=True)

    summary = {
        "status": "completed",
        "source_repo": SOURCE_REPO,
        "source_revision": SOURCE_REV,
        "fused_layers": NUM_LAYERS,
        "total_fused_payload_bytes": TOTAL_28L_BYTES,
        "total_fused_payload_mib": round(TOTAL_28L_BYTES / 1024 / 1024, 3),
        "recommended_offload_layers": RECOMMENDED_OFFLOAD_LAYERS,
        "recommended_skip_layers": RECOMMENDED_SKIP_LAYERS,
        "recommended_offload_mib": 459.0,
        "fused_manifest_sha256": sha256_file(mf_path),
        "layer0_verify_manifest_sha256": sha256_file(fixture_dir / "verify_manifest.json"),
        "gguf_included": bool(args.include_gguf),
        "gguf_sha256": EXPECTED_GGUF_SHA256 if args.include_gguf else None,
        "elapsed_seconds": round(time.monotonic() - t0, 2),
    }
    (args.out_dir / "bundle_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)

    if args.upload_repo:
        print(f"[4/4] Uploading complete 1.7B bundle to {args.upload_repo} ...", flush=True)
        info = HfApi(token=token).upload_folder(
            repo_id=args.upload_repo,
            folder_path=str(args.out_dir),
            path_in_repo=".",
            commit_message="Upload Qwen3-1.7B 28-layer fused W4A8 weights, Layer-0 golden fixtures, and same-source Q4_K_M GGUF",
        )
        print("[UPLOAD DONE]", info.commit_url, flush=True)


if __name__ == "__main__":
    main()
