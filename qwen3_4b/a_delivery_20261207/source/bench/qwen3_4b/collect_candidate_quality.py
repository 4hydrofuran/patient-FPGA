"""Join verified candidate responses to the frozen quality rubric for local review."""
import argparse
import json
from pathlib import Path

from quality_batch import SETTINGS, hardware_segment, make_body, require, sha, validate_turns
from replay_one import MODEL_SHA256


def collect(fixtures, results, lock_path, policy_path, deployment_path):
    policy_raw = policy_path.read_bytes()
    policy = json.loads(policy_raw)
    require(sha(lock_path.read_bytes())==policy["quality_lock_sha256"], "unexpected quality lock")
    lock = json.loads(lock_path.read_bytes())
    source = lock["sources"][0]
    gold_raw = Path(source["path"]).read_bytes()
    require(sha(gold_raw)==source["sha256"], "frozen rubric changed")
    golds = {(q["case"],q["question_id"],r["turn"]):r["gold"]
             for q in json.loads(gold_raw.decode("utf-8-sig"))[lock["source_section"]] for r in q["turns"]}
    expected = [(q["case"],q["question"],q["turn"]) for q in lock["quality_turns"]]
    dep = deployment_path.read_bytes()
    require(sha(dep)==policy["deployment_sha256"], "deployment differs from policy")
    config = json.loads(dep)
    require(config["fpga_required"] is True and config["model_sha256"]==MODEL_SHA256 and config["trace_batches"] is True,
            "invalid quality deployment")
    expected_groups = sorted(policy["batch_sha256"])
    require(expected_groups==[f"batch-{i:02d}" for i in range(1,15)], "expected frozen 14-batch inventory")
    reviewed_inputs = []
    for group in expected_groups:
        raw = (fixtures/group/"requests.json").read_bytes()
        require(sha(raw)==policy["batch_sha256"][group], "batch input changed")
        fixture = json.loads(raw)
        validate_turns(fixture)
        directory = results/group
        meta = json.loads((directory/"batch.json").read_bytes())
        worker = meta["worker"]
        require(meta["scope"]=="BOARD_CANDIDATE_QUALITY" and meta["status"]=="BATCH_RECORDED" and meta["arch"]=="aarch64" and
                meta["machine_sha256"]==policy["machine_sha256"] and meta["model_sha256"]==MODEL_SHA256 and
                meta["fixture_sha256"]==sha(raw) and meta["policy_sha256"]==sha(policy_raw) and
                meta["recorded"]==len(fixture["turns"]) and worker["executable_sha256"]==policy["executable_sha256"]
                and worker["deployment"]["sha256"]==sha(dep) and worker["trace_jobs"] is False and worker["settings"]==SETTINGS
                and worker["deployment"]["trace_batches"] is True and
                worker["deployment"]["host_library_sha256"]==config["host_library"]["sha256"] and
                worker["deployment"]["selected_projections"]==len(config["projections"]),
                "batch identity, status, or domain differs from candidate")
        files = sorted(directory.glob("turn-*.json"))
        require([p.name for p in files]==[f"turn-{i+1:02d}.json" for i in range(meta["recorded"])],
                "missing or extra turn receipts")
        history = []
        initial = (0,0,0)
        last_end = 0
        with (directory/"server.log").open("rb") as log:
            for q,file in zip(fixture["turns"],files):
                if q["turn"]==1:
                    history = []
                row = json.loads(file.read_bytes())
                key = q["case"],q["id"],q["turn"]
                require(len(reviewed_inputs)<len(expected) and key==expected[len(reviewed_inputs)] and
                        (row["case"],row["question_id"],row["turn"])==key, "unexpected question order")
                body = make_body(fixture["systems"][q["case"]],history,q["question"])
                wire = json.dumps(body).encode()
                require(row["status"]=="COMPLETED" and row["worker_rechecked"] is True and row["worker"]==worker
                        and row["model_sha256"]==MODEL_SHA256 and row["answer"].strip() and
                        row["finish_reason"] in ("stop","length") and row["request_sha256"]==sha(wire)
                        and row["answer_sha256"]==sha(row["answer"].encode()) and
                        row["history_answer_sha256"]==[sha(m["content"].encode()) for m in history if m["role"]=="assistant"],
                        "stale answer, worker or conversation history")
                require(row["log_offset"]>=last_end and row["log_bytes"]>0, "invalid log interval")
                gap = log.read(row["log_offset"]-last_end)
                require(len(gap)==row["log_offset"]-last_end and b"KV260_LINEAR_BATCH " not in gap,
                        "unattributed graph activity")
                segment = log.read(row["log_bytes"])
                require(len(segment)==row["log_bytes"] and sha(segment)==row["log_sha256"], "log segment changed")
                last_end = log.tell()
                usage, timing = row["usage"],row["timings"]
                require(timing["cache_n"]==usage["prompt_tokens_details"]["cached_tokens"]==0 and
                        (timing["prompt_n"],timing["predicted_n"])==(usage["prompt_tokens"],usage["completion_tokens"])
                        and min(timing["prompt_n"],timing["predicted_n"])>0, "invalid token/cache evidence")
                graph = hardware_segment(config["projections"],segment.decode("utf8",errors="replace").splitlines(),
                                         initial,usage)
                require(graph==row["graph"], "recomputed model counters differ")
                initial = initial[0]+graph["completed_calls"], initial[1]+graph["completed_calls"], initial[2]+graph["graph_publications"]
                history.extend([body["messages"][-1],{"role":"assistant","content":row["answer"]}])
                reviewed_inputs.append(dict(case=key[0],question_id=key[1],turn=key[2],question=q["question"],
                                            answer=row["answer"],answer_sha256=row["answer_sha256"],gold=golds[key],
                                            finish_reason=row["finish_reason"],receipt_sha256=sha(file.read_bytes())))
            require(b"KV260_LINEAR_BATCH " not in log.read(), "extra graph activity after batch")
    require(len(reviewed_inputs)==len(expected)==72,"incomplete candidate result")
    return reviewed_inputs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("fixtures","results","lock_path","policy_path","deployment_path","output"):
        parser.add_argument(name,type=Path)
    args = parser.parse_args()
    output = args.output
    del args.output
    answers = collect(**vars(args))
    with output.open("x",encoding="utf8") as stream:
        for answer in answers:
            stream.write(json.dumps(answer,ensure_ascii=False)+"\n")
