"""Link a pinned KV260 4B XO in a fresh queue job and inspect its routed checkpoint."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from tempfile import TemporaryDirectory

from routed_clock import CLOCKS, clock_facts, require
from container_metadata import inspect as inspect_container

ROOT = Path(__file__).resolve().parents[3]
XO_HASH = "ca261cec82e730fe1822e0c09bea321d304af3d796c394a0cfaf7cd031f8136f"
XSA_HASH = "97daf86957a2839965cac39a0a6dc36a4619c96c127ad8fb98b9ca5e960c0630"
XPFM_HASH = "563308140b285caf10ee9fd5294fc401b14390fd99267855cabd11e1c6b0f6aa"


def digest(path):
    h=hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda:stream.read(1<<20), b""):
            h.update(chunk)
    return h.hexdigest()


def capture(command,work,log):
    with (work/log).open("x") as f:
        subprocess.run(command,cwd=work,stdout=f,stderr=subprocess.STDOUT,check=True)


def bind_bitstream(xclbin,bit,work):
    with TemporaryDirectory(dir=work) as tmp:
        section=Path(tmp)/"section.bit"
        capture(["xclbinutil","--input",xclbin,"--dump-section","BITSTREAM:RAW:"+str(section)],work,"bit-section.log")
        value=digest(section)
    require(value==digest(bit),"routed bitstream differs from xclbin BITSTREAM section")
    return value


def run(inputs, clock_inputs, target, work, inputs_only):
    pins=json.loads(inputs.read_bytes())
    ref=json.loads(clock_inputs.read_bytes())
    platform=Path(pins["platform"]).resolve()
    xsa=platform.parent/"hw/hw.xsa"
    xo=(ROOT/pins["xo"]).resolve()
    cfg=ROOT/pins["config"] if target==150 else Path(__file__).with_name("link-200mhz.cfg")
    expected={platform:XPFM_HASH, xsa:XSA_HASH,xo:XO_HASH,
              cfg:pins["config_sha256"] if target==150 else ref["config_sha256"]}
    def pinned():
        for file,expected_hash in expected.items():
            require(digest(file)==expected_hash,"input fingerprint changed: "+file.name)
    pinned()
    require(ref["xsa_sha256"]==XSA_HASH and ref["xo_sha256"]==XO_HASH and
            ref["xpfm_sha256"]==XPFM_HASH and pins["xo_sha256"]==XO_HASH,"input baseline mismatch")
    require("XCL_EMULATION_MODE" not in os.environ, "expected hardware link environment")
    version=subprocess.check_output(["v++","--version"],text=True)
    require("6511674" in version and "2026.1" in version,"unexpected Vitis version")
    work=work.resolve()
    work.mkdir(exist_ok=False)
    xclbin=work/"w4a8_4b_v1.xclbin"
    command=["v++","--link","--target","hw","--save-temps","--platform",str(platform),"--config",str(cfg),
             "--vivado.synth.jobs","2","--vivado.impl.jobs","2","--output",str(xclbin),str(xo)]
    record=dict(status="INPUTS_VERIFIED",inputs={str(k):v for k,v in expected.items()},target_mhz=target,
                argv=command,source_xo_sha256=XO_HASH,vitis_version=version,board_result=None)
    def save():
        tmp=work/"link-result.tmp"
        tmp.write_text(json.dumps(record,indent=2)+"\n",encoding="utf8")
        tmp.replace(work/"link-result.json")
    save()
    if inputs_only:return
    try:
        capture(command,work,"link.log")
        pinned()
        dcp_base=work/"_x/link/vivado/vpl/prj"
        impl=dcp_base/"prj.runs/impl_1"
        dcp=impl/"MPSoC_ext_platform_wrapper_routed.dcp"
        hwh=dcp_base/"prj.gen/sources_1/bd/MPSoC_ext_platform/hw_handoff/MPSoC_ext_platform.hwh"
        record.update(xclbin_sha256=digest(xclbin),dcp_sha256=digest(dcp),
                      bit_sha256=bind_bitstream(xclbin,impl/"MPSoC_ext_platform_wrapper.bit",work))
        capture(["xclbinutil","--input",xclbin,"--info"],work,"info.txt")
        info=(work/"info.txt").read_text()
        uuid=re.findall(r"UUID \(xclbin\):\s*([a-fA-F0-9-]{36})",info)
        require(len(uuid)==1,"missing or ambiguous xclbin UUID")
        record["xclbin_uuid"]=uuid[0]
        record["container_metadata"]=inspect_container(xclbin,xo,hwh,work/"container")
        metadata=work/"build-metadata.json"
        capture(["xclbinutil","--input",xclbin,"--dump-section","BUILD_METADATA:JSON:"+str(metadata)],work,"metadata.log")
        generator=json.loads(metadata.read_bytes())["build_metadata"]["xclbin"]["generated_by"]
        require(str(generator["cl"])=="6511674" and str(xo) in shlex.split(generator["options"]),
                "container build metadata differs from linked XO")
        script=ROOT/"platform/qwen35/a07/control/audit_implementation.tcl"
        reports=work/"routed"
        capture(["vivado","-mode","batch","-source",script,"-tclargs",dcp,reports],work,"routed-audit.log")
        record["routed"]=clock_facts(hwh,reports,target)
        record["report_sha256"]={f.name:digest(f) for f in sorted(reports.glob("*.rpt"))}
        require(record["routed"]["timing_and_routing_met"],"timing or routing incomplete")
        record["status"]="TIMING_AND_ROUTING_VERIFIED"
    except BaseException as error:
        record.update(status="FAILED",error=repr(error))
        raise
    finally:
        save()


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("inputs",type=Path)
    p.add_argument("clock_inputs",type=Path)
    p.add_argument("work",type=Path)
    p.add_argument("--target-mhz",type=int,choices=CLOCKS,required=True)
    p.add_argument("--inputs-only",action="store_true")
    args=p.parse_args()
    run(args.inputs,args.clock_inputs,args.target_mhz,args.work,args.inputs_only)
