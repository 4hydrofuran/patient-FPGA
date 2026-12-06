"""Define paired run order and summarize same-board latency observations."""
import argparse
import csv
import hashlib
import json
import math
import re
import statistics
import sys
from pathlib import Path

from replay_one import MODEL_SHA256


def schedule(requests):
    for name, roles in (("cpu_repeat",("cpu_1","cpu_2")), ("batch_1",("cpu","candidate")),
                        ("batch_2",("candidate","cpu"))):
        for i,row in enumerate(requests):
            for role in (roles if i%2==0 else roles[::-1]):
                yield name,i,role,row["sha256"],f"{name}-{i:02d}-{role}.json"


def worker_metrics(record, policy, role, fixture):
    w = record["worker"]
    candidate = role == "candidate"
    exe = policy["candidate_executable_sha256" if candidate else "cpu_executable_sha256"]
    if (record["machine_sha256"]!=policy["machine_sha256"] or record["model_sha256"]!=MODEL_SHA256
            or not re.fullmatch("[0-9a-f]{64}",exe) or w["executable_sha256"]!=exe
            or record["worker_rechecked"] is not True or w["trace_jobs"] is not False
            or any(type(w[k])!=int or w[k]<=0 for k in ("pid","port","start_ticks","socket_inode"))):
        raise ValueError("worker, machine or model identity differs from the benchmark")
    cfg = w["deployment"]
    model=w["model_file"]
    if (model["size"]!=2154443712 or any(type(model[k])!=int or model[k]<0
            for k in ("device","inode","mtime_ns","ctime_ns"))):
        raise ValueError("invalid mapped GGUF file identity")
    if (not record["answer"].strip() or record["finish_reason"] not in ("stop","length")
            or record["usage"]["total_tokens"]!=record["usage"]["prompt_tokens"]+record["usage"]["completion_tokens"]):
        raise ValueError("incomplete model response")
    if candidate:
        pin=policy["candidate_deployment_sha256"]
        if not re.fullmatch("[0-9a-f]{64}",pin) or not cfg or cfg["sha256"]!=pin:
            raise ValueError("candidate deployment does not match the selected release")
    elif cfg is not None:
        raise ValueError("CPU observation came from a candidate worker")
    settings=w["settings"]
    for flag,val in (("-t",fixture["threads"]),("-tb",fixture["threads"]),("-c",fixture["context"]),
                     ("-ngl",0),("-np",1),("--reasoning","off"),("--alias","d11-local")):
        if settings[flag] != str(val):
            raise ValueError("worker configuration differs for "+flag)
    if not all(settings.get(k) is True for k in ("--offline","--no-warmup","--no-repack")):
        raise ValueError("worker startup flags differ")
    points=record["memory_samples"]
    times=[p["monotonic_ns"] for p in points]
    if (len(points)<2 or times!=sorted(set(times)) or times[0]>record["start_monotonic_ns"]
            or times[-1]<record["end_monotonic_ns"]):
        raise ValueError("memory samples do not bracket the request")
    for p in points:
        if any(type(p[k])!=int or p[k]<0 for k in ("model_rss_kib","model_lifetime_hwm_kib",
                "system_occupied_kib","system_unavailable_kib","cma_free_kib")):
            raise ValueError("missing board memory observation")
    t=record["timings"]
    if any(not math.isfinite(t[k]) or t[k]<=0 for k in ("prompt_ms","prompt_per_second","predicted_ms","predicted_per_second")):
        raise ValueError("invalid model timings")
    return dict(ttft_s=record["ttft_s"],prefill_s=t["prompt_ms"]/1000,prefill_tok_s=t["prompt_per_second"],
                decode_s=t["predicted_ms"]/1000,decode_tok_s=t["predicted_per_second"],e2e_s=record["end_to_end_s"],
                prompt_tokens=t["prompt_n"],output_tokens=t["predicted_n"],memory_samples=len(points),
                longest_sample_gap_s=max(b-a for a,b in zip(times,times[1:]))/1e9,
                peak_sampled_rss_kib=max(p["model_rss_kib"] for p in points),
                peak_sampled_system_occupied_kib=max(p["system_occupied_kib"] for p in points),
                peak_sampled_system_unavailable_kib=max(p["system_unavailable_kib"] for p in points),
                min_sampled_cma_free_kib=min(p["cma_free_kib"] for p in points))


def summarize(fixture, directory, policy=None):
    raw = fixture.read_bytes()
    identity = hashlib.sha256(raw).hexdigest()
    inputs = json.loads(raw)
    requests = inputs["requests"]
    if len(requests)<10 or len({r["sha256"] for r in requests}) != len(requests):
        raise ValueError("insufficient distinct requests")
    if policy is not None and identity!=policy["fixture_sha256"]:
        raise ValueError("paired fixture differs from the pinned benchmark")
    samples = {}
    board = None
    boot_windows = {}
    prior_end = {}
    token_counts = {}
    settings = None
    model_ids = {}
    for phase,i,role,body_hash,name in schedule(requests):
        r = json.loads((directory/name).read_text(encoding="utf-8"))
        expected = requests[i]
        if (r["status"]!="COMPLETED" or r["arch"]!="aarch64" or r["scope"]!="LOCAL_HTTP_CLIENT_OBSERVATION"
            or r["fixture_sha256"]!=identity or r["index"]!=i or r["body_sha256"]!=body_hash
            or any(r[key]!=expected[key] for key in ("case","question_id","turn"))):
            raise ValueError(f"{name}: request or runtime identity differs")
        if not re.fullmatch(r"[0-9a-f]{64}",r["machine_sha256"]) or not re.fullmatch(
                r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", r["boot_id"]):
            raise ValueError(f"{name}: incomplete machine or boot identity")
        if r["machine_sha256"] != board:
            if board is not None:
                raise ValueError(f"{name}: different board")
            board=r["machine_sha256"]
        boot=r["boot_id"]
        if boot_windows.setdefault(phase,boot)!=boot:
            raise ValueError(f"{phase}: boot changed during paired measurements")
        start,end=r["start_monotonic_ns"],r["end_monotonic_ns"]
        if start < prior_end.get(boot,0) or end<=start:
            raise ValueError(f"{name}: order, overlap or interval error")
        prior_end[boot]=end
        seconds=r["end_to_end_s"]
        if not math.isclose(seconds,(end-start)/1e9) or not 0<r["ttft_s"]<=seconds:
            raise ValueError(f"{name}: invalid timestamps")
        u,t=r["usage"],r["timings"]
        if (t["cache_n"]!=0 or u["prompt_tokens_details"]["cached_tokens"]!=0 or
            t["prompt_n"]!=u["prompt_tokens"] or t["predicted_n"]!=u["completion_tokens"] or
            min(u["prompt_tokens"],u["completion_tokens"])<=0 or token_counts.setdefault(i,u["prompt_tokens"])!=u["prompt_tokens"]):
            raise ValueError(f"{name}: token or cache state differs")
        samples[phase,i,role]=r
        if policy is not None:
            r["measured_metrics"]=worker_metrics(r,policy,role,inputs)
            current=r["worker"]["settings"]
            if settings is not None and settings!=current:
                raise ValueError(f"{name}: worker settings differ across paired measurements")
            settings=current
            model_id=r["worker"]["model_file"]
            if model_ids.setdefault(boot,model_id)!=model_id:
                raise ValueError(f"{name}: mapped GGUF changed within a boot")
    noise=[]
    for i in range(len(requests)):
        a,b=(samples["cpu_repeat",i,role]["end_to_end_s"] for role in ("cpu_1","cpu_2"))
        noise.append(max(a/b,b/a))
    groups={}
    for phase in ("batch_1","batch_2"):
        pairs=[]
        for i,request in enumerate(requests):
            cpu,can=(samples[phase,i,role] for role in ("cpu","candidate"))
            pairs.append(dict(index=i,body_sha256=request["sha256"],cpu_s=cpu["end_to_end_s"],
                              candidate_s=can["end_to_end_s"],ratio=cpu["end_to_end_s"]/can["end_to_end_s"],
                              cpu_output_tokens=cpu["usage"]["completion_tokens"],
                              candidate_output_tokens=can["usage"]["completion_tokens"]))
            if policy is not None:
                pairs[-1].update(cpu_metrics=cpu["measured_metrics"],candidate_metrics=can["measured_metrics"])
        groups[phase]=dict(pairs=pairs,median_ratio=statistics.median(x["ratio"] for x in pairs))
        if policy is not None:
            for role in ("cpu","candidate"):
                m=[p[role+"_metrics"] for p in pairs]
                prompt=sum(x["prompt_tokens"] for x in m)
                output=sum(x["output_tokens"] for x in m)
                groups[phase][role]=dict(requests=len(m),prompt_tokens=prompt,output_tokens=output,
                    median_ttft_s=statistics.median(x["ttft_s"] for x in m),
                    median_end_to_end_s=statistics.median(x["e2e_s"] for x in m),
                    prefill_tok_s=prompt/sum(x["prefill_s"] for x in m),
                    decode_tok_s=output/sum(x["decode_s"] for x in m),
                    peak_sampled_model_rss_kib=max(x["peak_sampled_rss_kib"] for x in m),
                    peak_sampled_system_occupied_kib=max(x["peak_sampled_system_occupied_kib"] for x in m),
                    peak_sampled_system_unavailable_kib=max(x["peak_sampled_system_unavailable_kib"] for x in m),
                    min_sampled_cma_free_kib=min(x["min_sampled_cma_free_kib"] for x in m))
        for i,pair in enumerate(pairs):
            pair["cpu_repeat_ratio"]=noise[i]
            pair["ratio_over_observed_noise"]=pair["ratio"]/noise[i]
        groups[phase]["median_ratio_over_observed_noise"]=statistics.median(
            pair["ratio_over_observed_noise"] for pair in pairs)
    faster=all(g["median_ratio"]>1 for g in groups.values())
    above_noise=all(g["median_ratio_over_observed_noise"]>1 for g in groups.values())
    if policy is None:
        timing_result="CLIENT_OBSERVATIONS_ONLY"
    elif not faster:
        timing_result="REPEATED_SPEEDUP_NOT_SHOWN"
    elif not above_noise:
        timing_result="INCONCLUSIVE_REPEAT_TIMING"
    else:
        timing_result="BOTH_BATCHES_ABOVE_OBSERVED_CPU_REPEAT_VARIATION"
    return dict(scope="WORKER_BOUND_CLIENT_TIMING" if policy is not None else "CLIENT_TIMING_ONLY",
                worker_roles_verified=policy is not None,machine_sha256=board,fixture_sha256=identity,
                cpu_repeat_symmetric_ratios=noise,cpu_repeat_median_symmetric_ratio=statistics.median(noise),
                batches=groups,both_medians_above_one=faster,both_adjusted_medians_above_one=above_noise,
                timing_result=timing_result)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("fixture",type=Path)
    p.add_argument("--results",type=Path)
    p.add_argument("--worker-policy",type=Path,help="board, CPU/candidate executable and deployment hashes")
    a=p.parse_args()
    if a.results:
        policy=json.loads(a.worker_policy.read_bytes()) if a.worker_policy else None
        print(json.dumps(summarize(a.fixture,a.results,policy),indent=2))
    else:
        writer=csv.writer(sys.stdout,lineterminator="\n")
        writer.writerow(("phase","index","backend","request_sha256","receipt"))
        writer.writerows(schedule(json.loads(a.fixture.read_text(encoding="utf-8"))["requests"]))
