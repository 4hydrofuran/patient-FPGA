"""Bind the frozen CPU fixture inventory and a selected ARM64 candidate before quality testing."""
import argparse
import json
import re
from pathlib import Path

from expected_linear_calls import expected_calls
from quality_batch import MODEL_SHA256, require, sha


def prepare(index, lock, board, release, deployment):
    cfg_raw = deployment.read_bytes()
    cfg = json.loads(cfg_raw)
    package = json.loads(release.read_bytes())
    identity = json.loads(board.read_bytes())
    fixed = json.loads(index.read_bytes())
    require(identity["arch"]=="aarch64" and package["scope"]=="AARCH64_CANDIDATE_RUNTIME",
            "expected verified KV260 inventory and ARM64 runtime manifest")
    require(package["model_sha256"]==cfg["model_sha256"]==MODEL_SHA256 and
            cfg["host_library"]["sha256"]==package["members"]["lib/libqwen3_4b_linear.so"]["sha256"] and
            cfg["fpga_required"] is True and cfg["trace_batches"] is True, "release or routing mismatch")
    require(cfg["projections"], "empty candidate route")
    expected_calls(cfg["projections"],[(1,1)])
    require(fixed["turns"]==72 and sha(lock.read_bytes())==fixed["quality_lock_sha256"] and
            sorted(fixed["batch_sha256"])==[f"batch-{i:02d}" for i in range(1,15)], "invalid quality inventory")
    hashes = [identity["machine_sha256"], package["members"]["bin/llama-server"]["sha256"],
              *fixed["batch_sha256"].values()]
    require(all(re.fullmatch("[0-9a-f]{64}",d) for d in hashes), "invalid artifact fingerprint")
    return dict(fixed,machine_sha256=hashes[0],executable_sha256=hashes[1],deployment_sha256=sha(cfg_raw),
                release_manifest_sha256=sha(release.read_bytes()))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("index","lock","board","release","deployment","output"):
        parser.add_argument(name,type=Path)
    args=parser.parse_args()
    record=prepare(args.index,args.lock,args.board,args.release,args.deployment)
    with args.output.open("x",encoding="utf8") as file:
        json.dump(record,file,indent=2)
