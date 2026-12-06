"""Inspect the 36-layer 4B weight package using the project's sidecar entries/files format."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np


def verify_inventory(manifest):
    if (manifest["contract"], manifest["endian"], manifest["group_K"], manifest["tile_N"]) != (
            "SP_W4A8_128x32_V1", "little", 128, 32):
        raise ValueError("W4A8 contract, byte order or tile dimensions differ")
    layout = {
        "weight_layout": "[N_tile32][K_group128][k_in_group][16_lane_pairs]; even_lane_low_nibble",
        "scale_layout": "[N_tile32][K_group128][lane32]",
        "W_range": [-7, 7], "A_range": [-127, 127], "zero_group_scale": 1,
        "binary_header_bytes": 0, "binary_alignment_bytes": 0,
    }
    if any(manifest[key] != value for key, value in layout.items()):
        raise ValueError("sidecar packing, ranges or file framing differ")
    layer_count = 1 if manifest.get("scope")=="A_LAYER0_BOARD_FIXTURE" else 36
    expected = {(layer, op) for layer in range(layer_count) for op in ("gate", "up", "down")}
    names = set()
    tensors = set()
    entries = manifest["entries"]
    for entry in entries:
        layer, op = entry["layer"], entry["op"]
        if type(layer) is not int or (layer, op) not in expected:
            raise ValueError(f"duplicate or unexpected projection: {layer}, {op}")
        expected.remove((layer, op))
        n, k = (2560, 7680) if op == "down" else (7680, 2560)
        if (entry["N"], entry["K"], entry["Np"], entry["Kp"], entry["G"]) != (n, k, n, k, k//128):
            raise ValueError(f"shape, padding or scale count differs: {layer}, {op}")
        if entry["bias"] is not None or entry["source_dtype"] != "BF16" or entry["source_shape_NK"] != [n,k]:
            raise ValueError(f"BF16 source geometry differs: {layer}, {op}")
        tensor = entry["source_tensor"]
        suffix = f"layers.{layer}.mlp.{op}_proj.weight"
        if (tensor != suffix and not tensor.endswith("."+suffix)) or tensor in tensors:
            raise ValueError(f"source tensor differs: {layer}, {op}")
        tensors.add(tensor)
        for key, size in (("w.bin", n*k//2), ("sw.bin", n*k//128*4)):
            file = entry["files"][key]
            dtype = "uint8_packed_signed4" if key == "w.bin" else "float32_le"
            if file["dtype"] != dtype:
                raise ValueError(f"payload type differs: {layer}, {op}, {key}")
            name = file["file"]
            canonical = name.casefold()
            if (not name or name in (".","..") or any(c in name for c in "/\\:")
                    or canonical in names or file["bytes"] != size):
                raise ValueError(f"invalid file mapping: {layer}, {op}, {key}")
            names.add(canonical)
    if expected:
        raise ValueError(f"missing {len(expected)} projections")
    return entries


def verify_file(root, file, packed):
    path = root / file["file"]
    if path.is_symlink() or path.resolve().parent != root or not path.is_file():
        raise ValueError(f"expected a regular payload within the package: {path.name}")
    size = file["bytes"]
    with path.open("rb") as stream:
        data = stream.read(size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != file["sha256"]:
        raise ValueError(f"payload length or SHA-256 differs: {path.name}")
    if packed:
        codes = np.frombuffer(data, dtype=np.uint8)
        if np.any((codes & 15) == 8) or np.any((codes >> 4) == 8):
            raise ValueError(f"reserved W4 code: {path.name}")
    else:
        scales = np.frombuffer(data, dtype="<f4")
        if not np.all(np.isfinite(scales)) or np.any(scales <= 0):
            raise ValueError(f"invalid FP32 scale: {path.name}")
    return size


def inspect(path):
    data = path.read_bytes()
    manifest = json.loads(data.decode("utf-8-sig"))
    entries = verify_inventory(manifest)
    total = 0
    for entry in entries:
        total += verify_file(path.resolve().parent, entry["files"]["w.bin"], True)
        total += verify_file(path.resolve().parent, entry["files"]["sw.bin"], False)
    if total != len(entries)*(9830400+614400) or manifest.get("payload_bytes", total) != total:
        raise ValueError("package payload total differs")
    return dict(scope="PAYLOAD_INTEGRITY_AND_INVENTORY", manifest_sha256=hashlib.sha256(data).hexdigest(),
                projections=len(entries), files=len(entries)*2, bytes=total,
                independent_step364_provenance="PENDING", bit_exact_projection="NOT_TESTED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    print(json.dumps(inspect(parser.parse_args().manifest), indent=2))
