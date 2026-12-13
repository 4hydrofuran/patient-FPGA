"""Time one frozen request against a locally managed backend."""
import argparse
import hashlib
import http.client
import json
import math
import platform
import time
from pathlib import Path

from worker_observation import MemoryWindow, identity

MODEL_SHA256 = "211665111da23202347224374b28666d3edb5429471a19ee15871ddc56397d1a"


def measure_worker(pid, port, wire, receipt, pin):
    before = identity(pid,port)
    if before["model_file"] != pin["model_file"] or pin["sha256"] != MODEL_SHA256:
        raise ValueError("worker is not mapping the verified step-364 model")
    if before["trace_jobs"]:
        raise ValueError("per-job diagnostic hashing is enabled during timed replay")
    receipt.update(worker=before, model_sha256=pin["sha256"])
    with MemoryWindow(pid) as memory:
        measure(port,wire,receipt)
    receipt["memory_samples"]=memory.samples
    if identity(pid,port) != before:
        raise ValueError("worker identity or listening socket changed during request")
    receipt["worker_rechecked"]=True


def measure(port, wire, receipt):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=2400)
    pieces = []
    usage = timings = reason = first = None
    done = False
    started = time.monotonic_ns()
    receipt["start_monotonic_ns"] = started
    try:
        client.request("POST", "/v1/chat/completions", wire, {"Content-Type":"application/json"})
        response = client.getresponse()
        if response.status != 200:
            raise ValueError(f"HTTP {response.status}")
        for line in response:
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                ended = time.monotonic_ns()
                done = True
                break
            event = json.loads(data)
            if "error" in event:
                raise ValueError("server returned a stream error")
            usage = event.get("usage") or usage
            timings = event.get("timings") or timings
            for choice in event.get("choices", []):
                content = choice.get("delta", {}).get("content") or ""
                if content:
                    if first is None:
                        first = time.monotonic_ns()
                    pieces.append(content)
                reason = choice.get("finish_reason") or reason
    finally:
        client.close()
        receipt.update(answer="".join(pieces),usage=usage,timings=timings,finish_reason=reason)
    if not done or first is None or not receipt["answer"].strip() or reason not in ("stop","length"):
        raise ValueError("incomplete generation")
    if timings["cache_n"] != 0 or usage["prompt_tokens_details"]["cached_tokens"] != 0:
        raise ValueError("prompt cache was used")
    if timings["prompt_n"] != usage["prompt_tokens"] or timings["predicted_n"] != usage["completion_tokens"]:
        raise ValueError("server counters disagree")
    if min(usage["prompt_tokens"],usage["completion_tokens"])<=0:
        raise ValueError("empty token count")
    for name in ("prompt_per_second","predicted_per_second"):
        if not math.isfinite(timings[name]) or timings[name] <= 0:
            raise ValueError("invalid token timing")
    receipt.update(end_monotonic_ns=ended,ttft_s=(first-started)/1e9,end_to_end_s=(ended-started)/1e9)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture",type=Path)
    parser.add_argument("index",type=int,help="zero-based position in the frozen fixture")
    parser.add_argument("port",type=int)
    parser.add_argument("output",type=Path)
    parser.add_argument("--worker-pid",type=int,help="PID of the measured llama-server")
    parser.add_argument("--model-pin",type=Path,help="GGUF fingerprint produced before the benchmark")
    args=parser.parse_args()
    if (args.worker_pid is None) != (args.model_pin is None):
        parser.error("--worker-pid and --model-pin must be used together")
    raw=args.fixture.read_bytes()
    inputs=json.loads(raw)["requests"]
    if not 0<=args.index<len(inputs):
        parser.error("invalid request index")
    request=inputs[args.index]
    wire=request["body"].encode()
    if hashlib.sha256(wire).hexdigest()!=request["sha256"] or json.loads(wire)["cache_prompt"] is not False:
        raise ValueError("request differs from the fixed uncached input")
    receipt=dict(scope="LOCAL_HTTP_CLIENT_OBSERVATION",fixture_sha256=hashlib.sha256(raw).hexdigest(),
                 machine_sha256=hashlib.sha256(Path("/etc/machine-id").read_bytes()).hexdigest(),
                 boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),arch=platform.machine(),
                 index=args.index,case=request["case"],question_id=request["question_id"],turn=request["turn"],
                 body_sha256=request["sha256"])
    # A failed or interrupted attempt retains its own output path.
    with args.output.open("x",encoding="utf-8") as f:
        try:
            if args.worker_pid is None:
                measure(args.port,wire,receipt)
            else:
                measure_worker(args.worker_pid,args.port,wire,receipt,json.loads(args.model_pin.read_bytes()))
            receipt["status"]="COMPLETED"
        except BaseException as exc:
            receipt.update(status="FAILED",error=repr(exc))
            raise
        finally:
            json.dump(receipt,f,indent=2,ensure_ascii=False)


if __name__=="__main__":
    main()
