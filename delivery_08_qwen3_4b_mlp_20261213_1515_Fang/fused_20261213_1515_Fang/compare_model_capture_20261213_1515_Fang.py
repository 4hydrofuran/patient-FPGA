"""Verify the first fused model tile with the project's scalar reference on WSL."""
import argparse
import hashlib
import json
import subprocess
from pathlib import Path


def sha(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def compare(directory, fusion, target_mhz=150):
    board = json.loads((directory / "result.json").read_bytes())
    candidates = {"BOARD_FUSED_LAYER0_MODEL": [0], "BOARD_FUSED_HYBRID32_MODEL":
                  [n for n in range(36) if n not in (6, 16, 34, 35)]}
    if (board["status"] != "INFERENCE_COMPLETE_NUMERIC_CHECK_PENDING"
            or board["scope"] not in candidates or board["worker_exit"] != 0
            or not board["default_restored"] or not board["lease_released"]):
        raise ValueError("a completed layer-zero inference receipt is required")
    response = json.loads((directory / "model-response.json").read_bytes())
    if response != board["model_result"] or response["layers"] != candidates[board["scope"]]:
        raise ValueError("worker and manager receipts differ")
    package = json.loads((fusion / "layer0-model-package.json").read_bytes())
    link = json.loads((fusion / f"firmware-{target_mhz}/link-result.json").read_bytes())
    if (response["model"] != package["gguf_uploaded_separately"]
            or board["xclbin_sha256"] != link["xclbin_sha256"]):
        raise ValueError("model or firmware differs from the layer-zero deployment")
    capture = directory / "validation-capture"
    tile = json.loads((capture / "tile.json").read_bytes())
    count = tile["tokens"]
    if (tile["layer"] != 0 or type(count) is not int or not 1 <= count <= 8
            or tile["scope"] != "FIRST_SUCCESSFUL_MODEL_FUSED_TILE"):
        raise ValueError("invalid layer-zero tile metadata")
    weights = fusion / "fused-layer0"
    manifest = json.loads((weights / "fused_manifest.json").read_bytes())
    entry, = manifest["layers"]
    inputs = [weights / entry[k + "_file"] for k in ("w", "sw")]
    pins = [sha(p) for p in inputs]
    if entry["layer"] != 0 or pins != [entry["w_sha256"], entry["sw_sha256"]]:
        raise ValueError("reference weight hashes differ")
    for name, size in (("input.int8.bin", 2560), ("input_scales.fp32.bin", 4),
                       ("output.fp32.bin", 2560 * 4)):
        path = capture / name
        if path.stat().st_size != count * size:
            raise ValueError("wrong tile file length: " + name)
        inputs.append(path)
    evidence = json.loads((fusion / "model-runtime-validation/reference-tool-check.json").read_bytes())
    reference = ["wsl", "-d", "KV260-A-2204", "-u", "member-a", "--",
                 "/home/member-a/kv260-build/qwen4b-fused-reference/compare-tile"]
    if evidence["exit_code"] != 0 or evidence["command"][:len(reference)] != reference:
        raise ValueError("missing validated WSL reference")

    def wsl(path):
        absolute = path.resolve()
        return "/mnt/" + absolute.drive[0].lower() + "/" + "/".join(absolute.parts[1:])

    expected = directory / "reference-output.fp32.bin"
    receipt = directory / "numeric-comparison.json"
    if receipt.exists() or expected.exists():
        raise FileExistsError("use a new comparison directory to preserve previous results")
    command = reference + [wsl(p) for p in inputs] + [str(count), wsl(expected)]
    proc = subprocess.run(command, capture_output=True, text=True)
    stats = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {}
    passed = (proc.returncode == 0 and stats == dict(tokens=count, elements=count * 2560,
              bit_mismatches=0, nonfinite=0, max_abs_error=0) and sha(expected) == sha(inputs[-1]))
    result = dict(status="PASS" if passed else "FAIL", scope=board["scope"], boot_id=board["boot_id"],
                  command=command, exit_code=proc.returncode, stats=stats, stderr=proc.stderr,
                  sha256={p.name: sha(p) for p in [directory / "result.json", capture / "tile.json", *inputs]},
                  reference_output_sha256=sha(expected) if expected.exists() else None)
    receipt.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result))
    return 0 if passed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board_directory", type=Path)
    parser.add_argument("fusion_directory", type=Path)
    args = parser.parse_args()
    raise SystemExit(compare(args.board_directory, args.fusion_directory))
