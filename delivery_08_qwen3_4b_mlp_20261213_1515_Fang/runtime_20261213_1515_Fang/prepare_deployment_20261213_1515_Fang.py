"""Write the KV260 model worker's deployment file from a verified sidecar and an explicit projection list."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "modules/linear_A/qwen3_4b"))
from inspect_sidecar import inspect

GGUF_SHA = "211665111da23202347224374b28666d3edb5429471a19ee15871ddc56397d1a"
CONCISE_GGUF_SHA = "d66732cdc9282138c1d4f1560468459576ef7b554b4f2127e6f329e4e0ed0327"
CONCISE_SIDECAR_SHA = "ec199f8a5c74451a41a6618bb5e5654abd36996f0a2920fb5203218b58848e06"
ABI_SHA = "71e477fd91202ccc723b56cfce804460e60a9ce1a73cf1c7bbc3640e7d717921"


def prepare(library, backend_config, manifest, projections, timeout_ms, destination, trace_batches=False):
    if not 0 < timeout_ms <= 0xffffffff:
        raise ValueError("timeout_ms must fit a positive uint32")
    route = json.loads(projections.read_text(encoding="utf-8-sig"))
    if not isinstance(route, list) or not 1 <= len(route) <= 108:
        raise ValueError("select 1 to 108 projections")
    selected = set()
    for item in route:
        if not isinstance(item, list) or len(item) != 2:
            raise ValueError("expected [layer, projection]")
        layer, op = item
        if type(layer) is not int or not 0 <= layer < 36 or op not in ("gate", "up", "down"):
            raise ValueError(f"invalid projection: {item}")
        if (layer, op) in selected:
            raise ValueError(f"duplicate projection: {item}")
        selected.add((layer, op))
    cfg = json.loads(backend_config.read_text(encoding="utf-8-sig"))
    if (cfg["api_version"] != 1 or cfg["backend_id"] != "QWEN3_4B_LINEAR_V1" or
            cfg["contract_sha256"] != ABI_SHA or cfg["allow_device_access"] is not True or
            cfg["fallback"] != "disabled"):
        raise ValueError("unexpected linear backend policy")

    def descriptor(path, digest=None):
        if digest is None:
            sha = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1 << 20), b""):
                    sha.update(chunk)
            digest = sha.hexdigest()
        name = Path(os.path.relpath(path.resolve(), destination.parent.resolve())).as_posix()
        return {"file": name, "sha256": digest}

    receipt = inspect(manifest)
    sidecar = json.loads(manifest.read_bytes())
    if sidecar.get("scope") == "A_LAYER0_BOARD_FIXTURE" and (
            selected != {(0, op) for op in ("gate","up","down")} or sidecar.get("model_sha256") != GGUF_SHA):
        raise ValueError("layer-0 sidecar requires its exact model and route")
    deployment = {
        "model_sha256": CONCISE_GGUF_SHA if receipt["manifest_sha256"] == CONCISE_SIDECAR_SHA else GGUF_SHA,
        "fpga_required": True, "timeout_ms": timeout_ms, "trace_batches": trace_batches,
        "host_library": descriptor(library), "backend_config": descriptor(backend_config),
        "sidecar": descriptor(manifest, receipt["manifest_sha256"]), "projections": route,
    }
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temp:
        staged = Path(temp.name)
    try:
        staged.write_text(json.dumps(deployment, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.link(staged, destination)
    finally:
        staged.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("library", "backend_config", "manifest", "projections", "destination"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--timeout-ms", type=int, default=30000)
    parser.add_argument("--trace-batches", action="store_true", help="log graph row counts and cumulative host counters")
    args = parser.parse_args()
    prepare(args.library, args.backend_config, args.manifest, args.projections, args.timeout_ms, args.destination,
            args.trace_batches)
