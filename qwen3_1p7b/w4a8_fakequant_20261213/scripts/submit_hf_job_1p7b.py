#!/usr/bin/env python3
"""Upload run_w4a8_fakequant_1p7b.py to HF and submit a budget-capped 1x L4 HF Job."""

from __future__ import annotations

import argparse
import base64
import json
import urllib.error
import urllib.request
from pathlib import Path

L4_USD_PER_HOUR = 0.80
DEFAULT_NAMESPACE = "Mokuyou06"
DEFAULT_DOCKER_IMAGE = "pytorch/pytorch:2.6.0-cuda12.4-cudnn9-devel"
DEFAULT_REPO = "Mokuyou06/jetson-patient-qwen3-1p7b-v2-concise-tl-20261213"
DEFAULT_UPLOAD_PREFIX = "artifacts/kv260_w4a8_fakequant_1p7b_20261213"


def load_hf_token() -> str:
    tok_path = Path.home() / ".cache" / "huggingface" / "token"
    if not tok_path.is_file():
        raise RuntimeError(f"HF token not found at {tok_path}")
    return tok_path.read_text(encoding="utf-8").strip()


def api_request(method: str, url: str, token: str, body: bytes | None = None, ctype: str = "application/json") -> dict:
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": ctype, "User-Agent": "kv260-1p7b-w4a8/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from {url}: {exc.read().decode('utf-8', errors='replace')}") from exc


def upload_script(repo_id: str, path_in_repo: str, local_path: Path, token: str) -> str:
    ndjson = (
        json.dumps(
            {
                "key": "header",
                "value": {
                    "summary": f"Upload {path_in_repo} for Qwen3-1.7B W4A8 fake-quant job",
                    "description": "Pinned source model revision 3fde3382fe550837c8daee89e84d58da69c4b7ea untouched.",
                },
            }
        )
        + "\n"
        + json.dumps(
            {
                "key": "file",
                "value": {
                    "path": path_in_repo,
                    "encoding": "base64",
                    "content": base64.b64encode(local_path.read_bytes()).decode("ascii"),
                },
            }
        )
        + "\n"
    ).encode("utf-8")
    resp = api_request("POST", f"https://huggingface.co/api/models/{repo_id}/commit/main", token, ndjson, "application/x-ndjson")
    return resp.get("commitOid") or resp.get("oid") or "main"


def main() -> None:
    parser = argparse.ArgumentParser(description="Submit Qwen3-1.7B W4A8 fake-quant job to HF Jobs (1x L4)")
    parser.add_argument("--budget-usd", type=float, required=True, help="Hard USD budget cap (e.g. 0.60)")
    parser.add_argument("--skip-layers", default="", help="Whole-layer indices to skip (e.g. 0,27)")
    parser.add_argument("--calib-samples", type=int, default=256)
    parser.add_argument("--output-err-samples", type=int, default=32)
    parser.add_argument("--ppl-rows", type=int, default=64)
    parser.add_argument("--upload-repo", default=DEFAULT_REPO)
    parser.add_argument("--upload-prefix", default=DEFAULT_UPLOAD_PREFIX)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.budget_usd <= 0 or args.budget_usd > 3.0:
        raise ValueError("--budget-usd must be in (0, 3.0]")

    timeout_secs = max(600, min(int(args.budget_usd / L4_USD_PER_HOUR * 3600 * 0.95), 5400))
    script_path = Path(__file__).resolve().parent / "run_w4a8_fakequant_1p7b.py"
    script_repo_path = f"{args.upload_prefix}/run_w4a8_fakequant_1p7b.py"

    extra_args = [
        f"--calib-samples={args.calib_samples}",
        f"--output-err-samples={args.output_err_samples}",
        f"--ppl-rows={args.ppl_rows}",
        f"--upload-repo={args.upload_repo}",
        f"--upload-prefix={args.upload_prefix}",
    ]
    if args.skip_layers:
        extra_args.append(f"--skip-layers={args.skip_layers}")

    token = load_hf_token()
    if args.dry_run:
        print(f"[DRY-RUN] Would upload {script_path} -> {args.upload_repo}/{script_repo_path}")
        print(f"[DRY-RUN] Budget USD {args.budget_usd:.2f} -> hard timeout {timeout_secs}s ({timeout_secs/60:.1f} min)")
        return

    oid = upload_script(args.upload_repo, script_repo_path, script_path, token)
    print(f"Uploaded script -> {args.upload_repo}/{script_repo_path} (commit {oid})")

    shell_cmd = (
        "set -euo pipefail\n"
        'python -m pip install -q --no-cache-dir "transformers==4.57.1" "huggingface_hub>=0.36.0" "safetensors>=0.6.2" accelerate\n'
        f'python -c "from huggingface_hub import hf_hub_download; import shutil; '
        f'p=hf_hub_download(\'{args.upload_repo}\', \'{script_repo_path}\', revision=\'{oid}\'); '
        f'shutil.copyfile(p, \'/tmp/run_w4a8_fakequant_1p7b.py\')"\n'
        "python -u /tmp/run_w4a8_fakequant_1p7b.py --self-test\n"
        f"python -u /tmp/run_w4a8_fakequant_1p7b.py {' '.join(extra_args)}\n"
    )

    payload = {
        "dockerImage": DEFAULT_DOCKER_IMAGE,
        "flavor": "l4x1",
        "timeout": timeout_secs,
        "command": ["bash", "-lc", shell_cmd],
        "environment": {
            "DO_NOT_TRACK": "1",
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "HF_HUB_DISABLE_XET": "1",
            "PYTHONUNBUFFERED": "1",
            "TOKENIZERS_PARALLELISM": "false",
            "W4A8_BUDGET_USD": f"{args.budget_usd:.2f}",
        },
        "secrets": {"HF_TOKEN": token},
    }
    resp = api_request("POST", f"https://huggingface.co/api/jobs/{DEFAULT_NAMESPACE}", token, json.dumps(payload).encode("utf-8"))
    jid = resp["id"]
    print(f"Submitted 1.7B HF Job: {jid}")
    print(f"URL: https://huggingface.co/jobs/{DEFAULT_NAMESPACE}/{jid}")
    print(f"Flavor: l4x1 | Hard timeout: {timeout_secs}s (<= USD {args.budget_usd:.2f})")


if __name__ == "__main__":
    main()
