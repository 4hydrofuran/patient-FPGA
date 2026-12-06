#!/usr/bin/env python3
"""Upload run_w4a8_fakequant.py to HF and submit a budget-capped 1x L4 HF Job.

Uses only Python standard library so it works directly on Windows without extra packages.
"""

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
DEFAULT_UPLOAD_REPO = "Mokuyou06/jetson-patient-d02-v2-concise-tl-20261206"
DEFAULT_UPLOAD_PREFIX = "artifacts/kv260_w4a8_fakequant_20261206"


def load_hf_token() -> str:
    tok_path = Path.home() / ".cache" / "huggingface" / "token"
    if not tok_path.is_file():
        raise RuntimeError(f"HF token not found at {tok_path}")
    tok = tok_path.read_text(encoding="utf-8").strip()
    if not tok:
        raise RuntimeError("HF token file is empty")
    return tok


def api_request(
    method: str,
    url: str,
    token: str,
    body_bytes: bytes | None = None,
    content_type: str = "application/json",
) -> dict:
    req = urllib.request.Request(
        url,
        data=body_bytes,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": content_type,
            "User-Agent": "kv260-w4a8-submitter/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} from {url}: {body}") from exc


def upload_script_to_hf(repo_id: str, path_in_repo: str, local_path: Path, token: str) -> str:
    """Upload a small text file via HF Hub NDJSON commit API and return commit OID."""
    header = {
        "key": "header",
        "value": {
            "summary": f"Upload {path_in_repo} for KV260 W4A8 fake-quant job",
            "description": "Locked model revision 44528fd50f20d7dad8133ee4bffaf418057b6457 remains untouched.",
        },
    }
    file_op = {
        "key": "file",
        "value": {
            "path": path_in_repo,
            "encoding": "base64",
            "content": base64.b64encode(local_path.read_bytes()).decode("ascii"),
        },
    }
    ndjson = (json.dumps(header) + "\n" + json.dumps(file_op) + "\n").encode("utf-8")
    resp = api_request(
        "POST",
        f"https://huggingface.co/api/models/{repo_id}/commit/main",
        token,
        body_bytes=ndjson,
        content_type="application/x-ndjson",
    )
    return resp.get("commitOid") or resp.get("oid") or "main"


def main() -> None:
    parser = argparse.ArgumentParser(description="Submit KV260 W4A8 fake-quant job to HF Jobs")
    parser.add_argument("--budget-usd", type=float, required=True, help="Hard USD budget ceiling (e.g. 0.90)")
    parser.add_argument("--namespace", default=DEFAULT_NAMESPACE)
    parser.add_argument("--flavor", default="l4x1")
    parser.add_argument("--splits", default="traffic_light_probe,dev,regression")
    parser.add_argument("--w-group-size", type=int, default=128)
    parser.add_argument("--a-mode", default="dynamic_per_token")
    parser.add_argument("--skip-layers", default="")
    parser.add_argument("--skip-down-layers", default="")
    parser.add_argument("--smooth-alpha", type=float, default=0.0)
    parser.add_argument("--calib-samples", type=int, default=256)
    parser.add_argument("--ppl-rows", type=int, default=64)
    parser.add_argument("--upload-repo", default=DEFAULT_UPLOAD_REPO)
    parser.add_argument("--upload-prefix", default=DEFAULT_UPLOAD_PREFIX)
    parser.add_argument("--dry-run", action="store_true", help="Print plan without uploading/submitting")
    args = parser.parse_args()

    if args.budget_usd <= 0 or args.budget_usd > 5.0:
        raise ValueError("--budget-usd must be in (0, 5.0]")

    timeout_secs = max(600, min(int(args.budget_usd / L4_USD_PER_HOUR * 3600 * 0.95), 7200))
    script_path = Path(__file__).resolve().parent / "run_w4a8_fakequant.py"
    script_repo_path = f"{args.upload_prefix}/run_w4a8_fakequant.py"

    extra_args = [
        f"--splits={args.splits}",
        f"--w-group-size={args.w_group_size}",
        f"--a-mode={args.a_mode}",
        f"--calib-samples={args.calib_samples}",
        f"--ppl-rows={args.ppl_rows}",
        f"--smooth-alpha={args.smooth_alpha}",
        f"--upload-repo={args.upload_repo}",
        f"--upload-prefix={args.upload_prefix}",
    ]
    if args.skip_layers:
        extra_args.append(f"--skip-layers={args.skip_layers}")
    if args.skip_down_layers:
        extra_args.append(f"--skip-down-layers={args.skip_down_layers}")

    token = load_hf_token()
    if args.dry_run:
        print(f"[DRY-RUN] Would upload {script_path} -> {args.upload_repo}/{script_repo_path}")
        print(f"[DRY-RUN] Budget USD {args.budget_usd:.2f} -> hard timeout {timeout_secs}s ({timeout_secs/60:.1f} min)")
        return

    commit_oid = upload_script_to_hf(args.upload_repo, script_repo_path, script_path, token)
    print(f"Uploaded script -> {args.upload_repo}/{script_repo_path} (commit {commit_oid})")

    shell_cmd = (
        "set -euo pipefail\n"
        'python -m pip install -q --no-cache-dir "transformers==4.57.1" "huggingface_hub>=0.36.0" "safetensors>=0.6.2" accelerate\n'
        f'python -c "from huggingface_hub import hf_hub_download; import shutil; '
        f'p=hf_hub_download(\'{args.upload_repo}\', \'{script_repo_path}\', revision=\'{commit_oid}\'); '
        f'shutil.copyfile(p, \'/tmp/run_w4a8_fakequant.py\')"\n'
        f"python -u /tmp/run_w4a8_fakequant.py {' '.join(extra_args)}\n"
    )

    payload = {
        "dockerImage": DEFAULT_DOCKER_IMAGE,
        "flavor": args.flavor,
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
        "secrets": {
            "HF_TOKEN": token,
        },
    }

    resp = api_request(
        "POST",
        f"https://huggingface.co/api/jobs/{args.namespace}",
        token,
        body_bytes=json.dumps(payload).encode("utf-8"),
    )
    job_id = resp["id"]
    out_meta = Path(__file__).resolve().parent / "last_submitted_job.json"
    out_meta.write_text(
        json.dumps(
            {
                "job_id": job_id,
                "url": f"https://huggingface.co/jobs/{args.namespace}/{job_id}",
                "namespace": args.namespace,
                "flavor": args.flavor,
                "budget_usd": args.budget_usd,
                "timeout_secs": timeout_secs,
                "script_commit_oid": commit_oid,
                "upload_repo": args.upload_repo,
                "upload_prefix": args.upload_prefix,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"Submitted HF Job: {job_id}")
    print(f"URL: https://huggingface.co/jobs/{args.namespace}/{job_id}")
    print(f"Flavor: {args.flavor} | Hard timeout: {timeout_secs}s (<= USD {args.budget_usd:.2f})")


if __name__ == "__main__":
    main()
