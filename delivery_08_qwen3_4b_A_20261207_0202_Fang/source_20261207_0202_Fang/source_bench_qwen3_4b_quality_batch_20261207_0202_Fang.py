"""Replay one frozen quality batch against its exclusive local model worker."""
import argparse
import hashlib
import json
import os
import platform
from pathlib import Path

from replay_one import MODEL_SHA256, measure_worker
from verify_linear_batches import MARKER, verify
from worker_observation import identity

SETTINGS = {"-t":"4","-tb":"4","-np":"1","-ngl":"0","-c":"2048","-b":"128","-ub":"32",
            "--reasoning":"off","--alias":"d11-local","--no-repack":True,"--no-warmup":True,"--offline":True}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def make_body(system, history, question):
    messages = [{"role":"system", "content":system}, *history, {"role":"user","content":question}]
    return dict(model="d11-local", messages=messages, stream=True, stream_options={"include_usage":True},
                temperature=0, seed=42, max_tokens=96, repeat_penalty=1.1, cache_prompt=False)


def validate_turns(fixture):
    seen = set()
    prev = None
    for q in fixture["turns"]:
        key = q["case"], q["id"], q["turn"]
        require(q["case"] in fixture["systems"] and q["question"].strip() and type(q["turn"]) is int
                and q["turn"]>0 and key not in seen, "invalid or duplicate question")
        require(q["turn"]==1 or prev==(q["case"],q["id"],q["turn"]-1), "missing conversation prefix")
        seen.add(key)
        prev = key
    require(seen, "empty batch")


def hardware_segment(projections, lines, initial, usage):
    result = verify(projections, lines, initial)
    # Standard one-slot autoregressive inference samples the first output from the prompt.
    decode_count = usage["completion_tokens"]-1
    batches = result["microbatches"]
    require(0<=decode_count<len(batches), "missing prompt or decode microbatches")
    split = len(batches)-decode_count
    require(all(1<=b["rows"]<=32 for b in batches[:split]) and
            sum(b["rows"] for b in batches[:split])==usage["prompt_tokens"] and
            all((b["rows"],b["final_rows"])==(1,1) for b in batches[split:]),
            "logged graph rows differ from the request's prompt and generated tokens")
    return result


def run(args):
    raw = args.fixture.read_bytes()
    policy_raw = args.policy.read_bytes()
    policy = json.loads(policy_raw)
    require(sha(raw)==policy["batch_sha256"][args.fixture.parent.name], "batch differs from frozen CPU input")
    fixture = json.loads(raw)
    validate_turns(fixture)
    pin = json.loads(args.model_pin.read_bytes())
    machine = sha(Path("/etc/machine-id").read_bytes())
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    require(machine==policy["machine_sha256"] and pin["sha256"]==MODEL_SHA256, "wrong machine or model")
    worker = identity(args.pid,args.port)
    require(worker["settings"]==SETTINGS and worker["model_file"]==pin["model_file"]
            and worker["executable_sha256"]==policy["executable_sha256"] and not worker["trace_jobs"],
            "worker differs from benchmark settings or release")
    if args.deployment:
        dep = args.deployment.read_bytes()
        config = json.loads(dep)
        live = worker["deployment"]
        require(platform.machine()=="aarch64" and live and sha(dep)==live["sha256"]==policy["deployment_sha256"]
                and live["trace_batches"] is True and config["model_sha256"]==MODEL_SHA256,
                "candidate worker or deployment differs")
        projections = config["projections"]
    else:
        require(args.rehearse_cpu and worker["deployment"] is None, "CPU rehearsal needs a CPU worker")
        projections = None
    args.output.mkdir(exist_ok=False)
    def save(name, row):
        file = args.output/name
        tmp = file.with_suffix(".tmp")
        tmp.write_text(json.dumps(row,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
        tmp.replace(file)
    run_info = dict(scope="BOARD_CANDIDATE_QUALITY" if projections else "CPU_QUALITY_REHEARSAL",
                    machine_sha256=machine,arch=platform.machine(),boot_id=boot,worker=worker,model_sha256=MODEL_SHA256,
                    fixture_sha256=sha(raw),policy_sha256=sha(policy_raw),recorded=0,status="RUNNING")
    save("batch.json",run_info)
    try:
        with args.log.open("rb") as log:
            def check_log():
                require(os.path.samestat(os.fstat(log.fileno()), Path(f"/proc/{args.pid}/fd/2").stat()),
                        "log does not belong to worker stderr")
            check_log()
            require(not any(MARKER.encode() in line for line in log), "expected fresh model worker")
            initial = (0,0,0)
            history = []
            for i,q in enumerate(fixture["turns"]):
                if q["turn"]==1:
                    history = []
                body = make_body(fixture["systems"][q["case"]],history,q["question"])
                wire = json.dumps(body).encode()  # Same serialization as the frozen CPU worker.
                row = dict(case=q["case"],question_id=q["id"],turn=q["turn"],request_sha256=sha(wire),
                           history_answer_sha256=[sha(m["content"].encode()) for m in history if m["role"]=="assistant"])
                try:
                    start = log.tell()
                    measure_worker(args.pid,args.port,wire,row,pin)
                    require(row["worker"]==worker, "model worker changed between requests")
                    check_log()
                    segment = log.read()
                    row.update(log_offset=start,log_bytes=len(segment),log_sha256=sha(segment))
                    lines = segment.decode("utf8",errors="replace").splitlines()
                    if projections:
                        graph = hardware_segment(projections,lines,initial,row["usage"])
                        row["graph"] = graph
                        initial = (initial[0]+graph["completed_calls"],initial[1]+graph["completed_calls"],
                                   initial[2]+graph["graph_publications"])
                    else:
                        require(not any(MARKER in ln for ln in lines), "unexpected candidate records in CPU rehearsal")
                    row.update(status="COMPLETED",answer_sha256=sha(row["answer"].encode()))
                except BaseException as exc:
                    row.update(status="FAILED",error=repr(exc))
                    raise
                finally:
                    save(f"turn-{i+1:02d}.json",row)
                history.extend([body["messages"][-1],{"role":"assistant","content":row["answer"]}])
                run_info["recorded"] += 1
                save("batch.json",run_info)
        run_info["status"] = "BATCH_RECORDED"
    except BaseException as exc:
        run_info.update(status="FAILED",error=repr(exc))
        raise
    finally:
        save("batch.json",run_info)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("fixture","policy","model_pin","log","output"):
        parser.add_argument(name,type=Path)
    parser.add_argument("--pid",type=int,required=True)
    parser.add_argument("--port",type=int,required=True)
    role = parser.add_mutually_exclusive_group(required=True)
    role.add_argument("--deployment",type=Path)
    role.add_argument("--rehearse-cpu",action="store_true")
    run(parser.parse_args())
