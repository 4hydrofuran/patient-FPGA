"""Run one delivered W4A8 projection and compare all FP32 bits with the independent reference.

The A-side fixture JSON names n, k, t and five files (w, sw, xq, sx, expected_y).
Each file entry has path and sha256. A prepare-only run makes no XRT calls.
"""
import argparse
import ctypes as ct
import hashlib
import json
import signal
import struct
from pathlib import Path


def load_fixture(manifest):
    spec = json.loads(manifest.read_text(encoding="utf-8"))
    n, k, t = (spec[key] for key in ("n", "k", "t"))
    if any(type(v) is not int for v in (n, k, t)) or (n, k) not in ((7680, 2560), (2560, 7680)) or t not in (1, 8):
        raise ValueError("expected a layer-0 gate, up or down projection at T=1 or T=8")
    sizes = dict(w=n*k//2, sw=n*(k//128)*4, xq=t*k, sx=t*4, expected_y=t*n*4)
    arrays = {}
    for name, size in sizes.items():
        entry = spec["files"][name]
        path = manifest.parent / entry["path"]
        if path.stat().st_size != size:
            raise ValueError(f"{name}: expected {size} bytes")
        data = path.read_bytes()
        if len(data) != size or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError(f"{name}: size or digest mismatch")
        arrays[name] = data
    return n, k, t, arrays


def load_library(path):
    lib = ct.CDLL(str(path.resolve()))
    ptr, u32, u64 = ct.c_void_p, ct.c_uint32, ct.c_uint64
    signatures = {
        "open": [ct.c_char_p, ct.POINTER(ptr)],
        "load": [ptr, u32, u32, ptr, u64, ptr, u64, ct.POINTER(u64)],
        "run": [ptr, u64, u32, ptr, u64, ptr, u64, ptr, u64, u64, u32],
        "report": [ptr, ptr, u64, ct.POINTER(u64)],
        "unload": [ptr, u64], "close": [ptr],
    }
    for name, args in signatures.items():
        fn = getattr(lib, "sp_linear_" + name + "_v1")
        fn.argtypes, fn.restype = args, ct.c_int32
    return lib


def check(code, operation):
    if code:
        raise RuntimeError(f"{operation} returned {code}")


def release(code, operation):
    if code:
        print(json.dumps(dict(state="RELEASE_FAILED", operation=operation, code=code)), flush=True)
        while True:
            signal.pause()


def compare(expected, actual):
    if len(expected) != len(actual) or len(actual)%4:
        raise ValueError(f"invalid FP32 byte lengths: expected {len(expected)}, actual {len(actual)}")
    if expected != actual:
        byte = next(i for i, (a,b) in enumerate(zip(expected,actual)) if a != b)
        i = byte // 4
        fmt = struct.Struct("<I")
        raise ValueError(f"element {i}: expected {fmt.unpack_from(expected,4*i)[0]:08x}, actual {fmt.unpack_from(actual,4*i)[0]:08x}")


def report_of(lib,ctx):
    count=ct.c_uint64()
    check(lib.sp_linear_report_v1(ctx,None,0,ct.byref(count)),"report size")
    if not 1<count.value<=1024*1024:
        raise ValueError("invalid report size")
    buf=ct.create_string_buffer(count.value)
    check(lib.sp_linear_report_v1(ctx,buf,len(buf),ct.byref(count)),"report")
    if count.value!=len(buf) or buf.raw[-1:]!=b"\0":
        raise ValueError("inconsistent report length")
    return json.loads(buf.value)


def execute(lib, config, n, k, t, data, timeout):
    ctx = ct.c_void_p()
    handle = ct.c_uint64()
    want = data["expected_y"]
    received = ct.create_string_buffer(len(want))
    check(lib.sp_linear_open_v1(bytes(config), ct.byref(ctx)), "open")
    try:
        w, sw, xq, sx = (data[name] for name in ("w","sw","xq","sx"))
        check(lib.sp_linear_load_v1(ctx,n,k,w,len(w),sw,len(sw),ct.byref(handle)), "load")
        try:
            check(lib.sp_linear_run_v1(ctx,handle,t,xq,len(xq),sx,len(sx),received,len(want),1,timeout), "run")
            report = report_of(lib,ctx)
            print(json.dumps(report), flush=True)
            if (report["kernel_build_id"] != 0xB4040001 or report["execution_kind"] != "FPGA_REAL"
                    or report["job_id"] != 1 or report["output_consumable"] is not True):
                raise ValueError("unexpected accelerator report")
            compare(want,received.raw)
        finally:
            release(lib.sp_linear_unload_v1(ctx,handle), "unload")
    finally:
        release(lib.sp_linear_close_v1(ctx), "close")
    print(json.dumps(dict(level="BOARD", bit_exact_elements=t*n, output_sha256=hashlib.sha256(received.raw).hexdigest())))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture",type=Path)
    parser.add_argument("--library",type=Path)
    parser.add_argument("--config",type=Path)
    parser.add_argument("--timeout-ms",type=int,default=30000)
    args = parser.parse_args()
    if bool(args.library) != bool(args.config) or not 0 < args.timeout_ms <= 2**32-1:
        parser.error("supply both --library and --config to execute, and a positive uint32 timeout")
    n,k,t,data = load_fixture(args.fixture)
    if args.library is None:
        print(json.dumps(dict(state="FIXTURE_VALIDATED", n=n,k=k,t=t,compute_submissions=0)))
        return
    execute(load_library(args.library),args.config,n,k,t,data,args.timeout_ms)


if __name__=="__main__":
    main()
