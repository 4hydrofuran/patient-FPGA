"""Check six independent layer-0 fixtures against the selected deployment.

The default PC preflight recomputes every output from the signed packed data.
In a managed board window, --board loads three weights once and runs six jobs.
"""
import argparse
import ctypes as ct
import hashlib
import json
import os
import platform
from pathlib import Path

from check_projection import check, compare, load_fixture, load_library, release, report_of

OPS = ("gate","up","down")
GGUF = "211665111da23202347224374b28666d3edb5429471a19ee15871ddc56397d1a"
CONTRACT = "71e477fd91202ccc723b56cfce804460e60a9ce1a73cf1c7bbc3640e7d717921"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def reference(n,k,t,data):
    import numpy as np

    groups=k//128
    packed=np.frombuffer(data["w"],dtype="u1").reshape(n//32,groups,128,16)
    lanes=np.empty((n//32,groups,128,32),dtype="i1")
    lanes[:,:,:,0::2]=packed & 15
    lanes[:,:,:,1::2]=packed >> 4
    require(not np.any(lanes==8),"reserved W4 code")
    lanes[lanes>7]-=16
    x=np.frombuffer(data["xq"],dtype="i1").reshape(t,groups,128)
    require(not np.any(x==-128),"reserved A8 code")
    sw=np.frombuffer(data["sw"],dtype="<f4").reshape(n//32,groups,32)
    sx=np.frombuffer(data["sx"],dtype="<f4").reshape(t,1,1)
    require(all(np.all(np.isfinite(a) & (a>0)) for a in (sw,sx)),"invalid scale")
    # Keep the INT32 dot product and each ordered FP32 restore/add distinct.
    accum=np.zeros((t,n//32,32),dtype=np.float32)
    for g in range(groups):
        dot=np.einsum("tk,bkl->tbl",x[:,g,:],lanes[:,g,:,:],dtype=np.int32,optimize=False)
        accum+=(dot.astype(np.float32)*sw[:,g,:])*sx
    require(np.all(np.isfinite(accum)),"non-finite projection reference")
    return accum.astype("<f4",copy=False).tobytes()


def checked_bytes(path, descriptor):
    raw = path.read_bytes()
    require(sha(raw) == descriptor["sha256"], "deployment file hash differs: " + path.name)
    return raw


def prepare(deployment,fixtures,check_math):
    cfg=json.loads(deployment.read_bytes())
    require(cfg["model_sha256"]==GGUF and cfg["fpga_required"] is True,"wrong deployment")
    require(all([0,op] in cfg["projections"] for op in OPS),"deployment omits a layer-0 projection")
    lib=deployment.parent/cfg["host_library"]["file"]
    backend=deployment.parent/cfg["backend_config"]["file"]
    checked_bytes(lib,cfg["host_library"])
    checked_bytes(backend,cfg["backend_config"])
    manifest=deployment.parent/cfg["sidecar"]["file"]
    desc=json.loads(checked_bytes(manifest,cfg["sidecar"]))
    require((desc["contract"],desc["group_K"],desc["tile_N"],desc["endian"])==
            ("SP_W4A8_128x32_V1",128,32,"little"),"unexpected W4A8 layout")
    entries=[e for e in desc["entries"] if e["layer"]==0]
    require(len(entries)==3 and {e["op"] for e in entries}==set(OPS),"ambiguous first layer")
    weights={}
    cases={}
    for e in entries:
        op=e["op"]
        shape=(2560,7680) if op=="down" else (7680,2560)
        n,k=shape
        require((e["N"],e["K"],e["Np"],e["Kp"],e["G"],e["bias"])==(n,k,n,k,k//128,None),
                "wrong sidecar dimensions or bias for "+op)
        files=e["files"]
        w,sw=(checked_bytes(manifest.parent/files[name]["file"],files[name]) for name in ("w.bin","sw.bin"))
        weights[op]=(shape,w,sw)
        for t in (1,8):
            n,k,rows,data=load_fixture(fixtures[op,t])
            require((n,k)==shape and rows==t,"fixture shape or T differs")
            require(data.pop("w")==w and data.pop("sw")==sw,"fixture weights differ from "+op+" in sidecar")
            if check_math:
                compare(data["expected_y"],reference(n,k,t,dict(data,w=w,sw=sw)))
            cases[op,t]=data
    return lib,backend,weights,cases


def execute(library, backend, weights, cases, timeout, *, control_test=False):
    lib=load_library(library)
    ctx=ct.c_void_p()
    handles={}
    records=[]
    bit_hash=json.loads(backend.read_bytes())["xclbin_sha256"]
    check(lib.sp_linear_open_v1(os.fsencode(backend),ct.byref(ctx)),"open")
    try:
        initial=report_of(lib,ctx)
        require(initial["execution_kind"]==(None if control_test else "FPGA_REAL"),"wrong execution domain")
        if control_test:
            require(initial["test_domain"]=="CONTROL_TEST_DOUBLE_NOT_FPGA","missing PC transport identifier")
        require(initial["backend_id"]=="QWEN3_4B_LINEAR_V1" and initial["contract_sha256"]==CONTRACT and
                initial["kernel_build_id"]==0xB4040001 and initial["xclbin_sha256"]==bit_hash and
                initial["job_id"]==initial["weight_load_count"]==initial["host_verified_completions"]==0,
                "wrong build, bitstream or starting counters")
        for op in OPS:
            (n,k),w,sw=weights[op]
            h=ct.c_uint64()
            check(lib.sp_linear_load_v1(ctx,n,k,w,len(w),sw,len(sw),ct.byref(h)),op+" load")
            require(h.value and h.value not in handles.values(),"invalid resident weight handle")
            handles[op]=h.value
        for t in (1,8):
            for op in OPS:
                data=cases[op,t]
                x,sx,want=(data[key] for key in ("xq","sx","expected_y"))
                job=len(records)+1
                got=ct.create_string_buffer(len(want))
                check(lib.sp_linear_run_v1(ctx,handles[op],t,x,len(x),sx,len(sx),got,len(want),job,timeout),
                      op+" run")
                report=report_of(lib,ctx)
                require(report["status"]=="READY" and report["output_consumable"] is True and
                        report["job_id"]==job==report["host_verified_completions"] and report["weight_load_count"]==3,
                        "bad completion or unexpected weight reload")
                compare(want,got.raw)
                records.append(dict(op=op,t=t,job_id=job,handle=handles[op],bit_exact_elements=len(want)//4,
                                    xq_sha256=sha(x),sx_sha256=sha(sx),output_sha256=sha(got.raw),report=report))
    finally:
        for handle in reversed(list(handles.values())):
            release(lib.sp_linear_unload_v1(ctx,handle),"unload")
        release(lib.sp_linear_close_v1(ctx),"close")
    return records


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("deployment",type=Path)
    for op in OPS:
        p.add_argument("--"+op,nargs=2,type=Path,metavar=("T1","T8"),required=True)
    p.add_argument("--board",action="store_true",help="run in the verified KV260 window")
    p.add_argument("--timeout-ms",type=int,default=30000)
    args=p.parse_args()
    if not 0<args.timeout_ms<=2**32-1 or (args.board and platform.machine()!="aarch64"):
        p.error("invalid timeout or board architecture")
    fixtures={(op,t):path for op in OPS for t,path in zip((1,8),getattr(args,op))}
    lib,backend,weights,cases=prepare(args.deployment,fixtures,not args.board)
    result=dict(layer=0,fixture_sha256={f"{op}_t{t}":sha(path.read_bytes()) for (op,t),path in fixtures.items()},
                deployment_sha256=sha(args.deployment.read_bytes()),
                weights={op:dict(w_sha256=sha(w),sw_sha256=sha(sw)) for op,(_,w,sw) in weights.items()})
    if args.board:
        result.update(level="BOARD",boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                      machine_sha256=sha(Path("/etc/machine-id").read_bytes()),
                      records=execute(lib,backend,weights,cases,args.timeout_ms))
    else:
        result.update(level="PC_CPU_REFERENCE",bit_exact_elements=sum(len(d["expected_y"])//4 for d in cases.values()),
                      compute_submissions=0)
    print(json.dumps(result,indent=2))
