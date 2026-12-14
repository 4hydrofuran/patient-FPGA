#!/usr/bin/env python3
"""Pack per-projection Qwen3-1.7B W4A8 sidecar files into 3-in-1 fused MLP layers.

Reads lXX_{gate,up,down}.{w,sw}.bin from --input-dir and writes:
  - layerXX_mlp_fused.w.bin   (18,874,368 bytes = 3 x 6,291,456 bytes, gate -> up -> down)
  - layerXX_mlp_fused.sw.bin  ( 1,179,648 bytes = 3 x   393,216 bytes, gate -> up -> down)
  - fused_manifest.json       (layout offsets, byte sizes, SHA-256 checksums, 0x8 validation)
"""

import argparse
import hashlib
import json
from pathlib import Path

PROJ_ORDER = ("gate", "up", "down")
PROJ_W_BYTES = 6_291_456
PROJ_SW_BYTES = 393_216
TOTAL_W_BYTES = PROJ_W_BYTES * 3
TOTAL_SW_BYTES = PROJ_SW_BYTES * 3


def count_invalid_w4_nibbles(data: bytes) -> int:
    # Check both low and high nibbles for reserved W4 code 0x8.
    bad = 0
    for b in data:
        if (b & 0x0F) == 0x08:
            bad += 1
        if ((b >> 4) & 0x0F) == 0x08:
            bad += 1
    return bad


def parse_layers(spec: str) -> list[int]:
    if spec.strip().lower() == "all":
        return list(range(28))
    result = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            lo, hi = part.split("-", 1)
            result.extend(range(int(lo), int(hi) + 1))
        elif part:
            result.append(int(part))
    if not result or min(result)<0 or max(result)>=28:
        raise ValueError("Expected layer IDs 0..27")
    return sorted(set(result))


def pack_layer(in_dir: Path, out_dir: Path, layer: int, check_w4: bool) -> dict:
    w_chunks = []
    sw_chunks = []
    w_sha_src = {}
    sw_sha_src = {}
    invalid_w4 = 0

    for proj in PROJ_ORDER:
        w_path = in_dir / f"l{layer:02d}_{proj}.w.bin"
        sw_path = in_dir / f"l{layer:02d}_{proj}.sw.bin"
        if not w_path.is_file():
            raise FileNotFoundError(f"Missing weight file: {w_path}")
        if not sw_path.is_file():
            raise FileNotFoundError(f"Missing scale file: {sw_path}")

        w_data = w_path.read_bytes()
        sw_data = sw_path.read_bytes()
        if len(w_data) != PROJ_W_BYTES:
            raise ValueError(f"{w_path}: expected {PROJ_W_BYTES} bytes, got {len(w_data)}")
        if len(sw_data) != PROJ_SW_BYTES:
            raise ValueError(f"{sw_path}: expected {PROJ_SW_BYTES} bytes, got {len(sw_data)}")

        if check_w4:
            bad = count_invalid_w4_nibbles(w_data)
            if bad:
                raise ValueError(f"{w_path}: found {bad} illegal W4 reserved code 0x8 nibbles")
            invalid_w4 += bad

        w_sha_src[proj] = hashlib.sha256(w_data).hexdigest()
        sw_sha_src[proj] = hashlib.sha256(sw_data).hexdigest()
        w_chunks.append(w_data)
        sw_chunks.append(sw_data)

    fused_w = b"".join(w_chunks)
    fused_sw = b"".join(sw_chunks)
    assert len(fused_w) == TOTAL_W_BYTES
    assert len(fused_sw) == TOTAL_SW_BYTES

    out_w = out_dir / f"layer{layer:02d}_mlp_fused.w.bin"
    out_sw = out_dir / f"layer{layer:02d}_mlp_fused.sw.bin"
    out_w.write_bytes(fused_w)
    out_sw.write_bytes(fused_sw)

    return {
        "layer": layer,
        "w_file": out_w.name,
        "w_bytes": len(fused_w),
        "w_sha256": hashlib.sha256(fused_w).hexdigest(),
        "sw_file": out_sw.name,
        "sw_bytes": len(fused_sw),
        "sw_sha256": hashlib.sha256(fused_sw).hexdigest(),
        "invalid_w4_0x8_checked": check_w4,
        "invalid_w4_0x8_count": invalid_w4,
        "source_w_sha256": w_sha_src,
        "source_sw_sha256": sw_sha_src,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Concatenate Qwen3-1.7B per-projection W4A8 sidecar files for w4a8_mlp_1p7b.")
    parser.add_argument("--input-dir", required=True, type=Path, help="Directory containing lXX_{gate,up,down}.{w,sw}.bin")
    parser.add_argument("--output-dir", required=True, type=Path, help="Output directory for layerXX_mlp_fused.{w,sw}.bin")
    parser.add_argument("--layers", default="all", help="Layer list, e.g. 'all', '0', '0-27', '0,1,27'")
    parser.add_argument("--skip-w4-check", action="store_true", help="Skip 0x8 reserved nibble scan for faster packing")
    args = parser.parse_args()

    layers = parse_layers(args.layers)
    args.output_dir.mkdir(parents=True, exist_ok=True)

    entries = []
    for layer in layers:
        entry = pack_layer(args.input_dir, args.output_dir, layer, check_w4=not args.skip_w4_check)
        entries.append(entry)
        print(f"[OK] layer {layer:02d}: {entry['w_file']} ({entry['w_bytes']} B), {entry['sw_file']} ({entry['sw_bytes']} B)")

    manifest = {
        "schema": "qwen3_1p7b_mlp_fused_v1",
        "model_width": 2048,
        "hidden_width": 6144,
        "projection_order": list(PROJ_ORDER),
        "weight_offsets_bytes": {
            "gate": 0,
            "up": PROJ_W_BYTES,
            "down": PROJ_W_BYTES * 2,
            "total": TOTAL_W_BYTES,
        },
        "scale_offsets_bytes": {
            "gate": 0,
            "up": PROJ_SW_BYTES,
            "down": PROJ_SW_BYTES * 2,
            "total": TOTAL_SW_BYTES,
        },
        "scale_offsets_elements": {
            "gate": 0,
            "up": 98304,
            "down": 196608,
            "total": 294912,
        },
        "layer_count": len(entries),
        "layers": entries,
    }
    manifest_path = args.output_dir / "fused_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {manifest_path} ({len(entries)} layers)")


if __name__ == "__main__":
    main()
