"""Bind the received concise-tl GGUF to the resident fused host configuration."""
import argparse
import hashlib
import json
import os
from pathlib import Path

GGUF_SHA = "d66732cdc9282138c1d4f1560468459576ef7b554b4f2127e6f329e4e0ed0327"


def prepare(library, backend_config, destination, validation_capture=None):
    cfg = json.loads(backend_config.read_text(encoding="utf-8"))
    layers = cfg["layers"]
    if (not isinstance(layers, list) or not 1 <= len(layers) <= 36 or
            any(type(x) is not int or not 0 <= x < 36 for x in layers) or
            len(set(layers)) != len(layers)):
        raise ValueError("select unique fused layers in range 0..35")

    def pin(path):
        return {"file": Path(os.path.relpath(path.resolve(), destination.parent.resolve())).as_posix(),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    result = {"backend": "QWEN3_4B_FUSED", "model_sha256": GGUF_SHA,
              "fpga_required": True, "layers": layers,
              "host_library": pin(library), "backend_config": pin(backend_config)}
    if validation_capture is not None:
        if not validation_capture.is_dir():
            raise ValueError("create the empty validation capture directory first")
        result["validation_capture"] = Path(os.path.relpath(
            validation_capture.resolve(), destination.parent.resolve())).as_posix()
    with destination.open("x", encoding="utf-8", newline="\n") as output:
        output.write(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("library", "backend_config", "destination"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--validation-capture", type=Path, help="save only the first successful fused tile; omitted for formal inference")
    args = parser.parse_args()
    prepare(args.library, args.backend_config, args.destination, args.validation_capture)
