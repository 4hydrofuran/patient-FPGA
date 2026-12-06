"""Verify a fresh single-worker trace against its pinned deployment and expected microbatches."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import struct

from expected_linear_calls import expected_calls
from verify_linear_batches import MARKER, verify


def check(value, message):
    if not value:
        raise ValueError(message)


def bindings_from_deployment(path):
    config=json.loads(path.read_bytes())
    descriptor=config["sidecar"]
    raw=(path.parent / descriptor["file"]).read_bytes()
    check(hashlib.sha256(raw).hexdigest()==descriptor["sha256"], "sidecar manifest SHA-256 differs")
    route=config["projections"]
    expected_calls(route,[(1,1)])
    entries={(e["layer"],e["op"]):e for e in json.loads(raw)["entries"]}
    return {(layer,op):tuple(entries[layer,op]["files"][name]["sha256"] for name in ("w.bin","sw.bin"))
            for layer,op in route}


def verify_trace(expected, schedule, lines, domain="XRT"):
    check(domain in ("XRT","CONTROL_TEST"),"unknown trace domain")
    expected_calls(list(expected),schedule)
    handles={}
    batch_logs=[]
    returns={}
    offsets={}
    publications=set()
    job_number=0
    for line in lines:
        if "KV260_WEIGHT_BIND " in line:
            handle,layer,op,w,sw=line.split("KV260_WEIGHT_BIND ",1)[1].split()
            key=int(layer),op
            h=int(handle)
            check(not job_number and h>0 and h not in handles and key not in handles.values(),"late or duplicate handle")
            check(expected.get(key)==(w,sw) and all(re.fullmatch("[0-9a-f]{64}",s) for s in (w,sw)),
                  "weight binding differs from manifest")
            handles[h]=key
        elif "KV260_JOB_RETURN " in line:
            origin,job,handle,t,n,k,meta,digest=line.split("KV260_JOB_RETURN ",1)[1].split()
            job,h,t,n,k=map(int,(job,handle,t,n,k))
            check(len(handles)==len(expected) and h in handles,"unbound weight")
            check(origin==domain and job==job_number+1 and 1<=t<=8,"unexpected job domain, order or width")
            check(len(batch_logs)<len(schedule),"unexpected extra job")
            shape=(2560,7680) if handles[h][1]=="down" else (7680,2560)
            check((n,k)==shape and re.fullmatch("[0-9a-f]{64}",digest),"wrong shape or output hash")
            check(re.fullmatch("[0-9a-f]{80}",meta),"invalid raw metadata")
            fields=struct.unpack("<IIQIIQQ",bytes.fromhex(meta))
            check(fields==(0x57344138,0xB4040001,job,0,1,1,n*k//2),"kernel metadata mismatch")
            returns[job]=(h,t,digest)
            job_number=job
        elif "KV260_JOB_PUBLISH " in line:
            job,handle,layer,op,offset,t,total,digest=line.split("KV260_JOB_PUBLISH ",1)[1].split()
            job,h,layer,offset,t,total=map(int,(job,handle,layer,offset,t,total))
            key=layer,op
            check(handles.get(h)==key and returns.get(job)==(h,t,digest),"graph tile differs from returned BO")
            batch=len(batch_logs)
            check(batch<len(schedule),"unexpected extra publication")
            rows=schedule[batch][int(layer==35)]
            prior,prior_job=offsets.get(key,(0,0))
            if offset==0:
                count=(rows+7)//8
                check(all(j in returns and returns[j][0]==h for j in range(job,job+count)),
                      "graph publication preceded complete projection readback")
            check(total==rows and offset==prior and t==min(8,rows-offset) and job>prior_job,
                  "published row range or job order differs")
            check(key not in publications,"duplicate graph projection")
            del returns[job]
            offsets[key]=(offset+t,job)
            if offset+t==rows:
                publications.add(key)
        elif MARKER in line:
            batch=len(batch_logs)
            check(batch<len(schedule),"unexpected microbatch")
            required={key for key in expected if key[0]!=35 or schedule[batch][1]>0}
            check(not returns and publications==required and set(offsets)==required,"incomplete microbatch")
            batch_logs.append(line)
            offsets.clear()
            publications.clear()
    check(len(handles)==len(expected) and len(batch_logs)==len(schedule) and not returns and not offsets,
          "truncated execution")
    summary=verify(list(expected),batch_logs)
    actual=[[row["rows"],row["final_rows"]] for row in summary["microbatches"]]
    check(actual==[list(pair) for pair in schedule] and summary["completed_calls"]==job_number,
          "model counters differ from expected schedule")
    return dict(scope="JOB_METADATA_AND_GRAPH_DESTINATION_BYTES",trace_domain=domain,
                weight_bindings=len(handles),microbatches=len(schedule),verified_job_receipts=job_number,
                published_projections=summary["graph_publications"],hardware_global_count=None)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deployment",type=Path)
    parser.add_argument("schedule",type=Path,help="independently expected [input_rows, final_rows] pairs")
    parser.add_argument("log",type=Path)
    parser.add_argument("--domain", choices=("XRT","CONTROL_TEST"), default="XRT")
    args=parser.parse_args()
    with args.log.open(encoding="utf-8",errors="replace") as records:
        print(json.dumps(verify_trace(bindings_from_deployment(args.deployment),
                                      json.loads(args.schedule.read_bytes()),records,args.domain),indent=2))
