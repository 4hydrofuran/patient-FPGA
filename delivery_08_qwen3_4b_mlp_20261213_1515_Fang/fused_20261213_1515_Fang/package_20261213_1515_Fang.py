"""Package a completed fused implementation using its routed evidence."""
import argparse
from pathlib import Path
import json
import re
import shlex
import shutil
import sys

root = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(root / "platform/qwen3_4b/linear"))
from link_candidate import digest, bind_bitstream, capture
from container_metadata import inspect
from package_firmware import package
from routed_clock import clock_facts, require

XO_HASH = "f91f92b64736fa7c188c7966966e6480b36f096de9c0b50e8e5603c4748d6974"


def main(target=150):
    src = root / ("local/q4f1" if target == 150 else "local/q4f2")
    run = src / "resume" if (src / "resume/completion.json").is_file() else src
    project = src / "link/vivado/vpl/prj"
    impl = project / "prj.runs/impl_1"
    bit = impl / "MPSoC_ext_platform_wrapper.bit"
    dcp = impl / "MPSoC_ext_platform_wrapper_routed.dcp"
    hwh = project / "prj.gen/sources_1/bd/MPSoC_ext_platform/hw_handoff/MPSoC_ext_platform.hwh"
    done = json.loads((run / "completion.json").read_bytes())
    require(done["exit_code"] == 0 and done["console_sha256"] == digest(run / "console.log"),
            "implementation did not complete")
    require(done["request_sha256"] == digest(run / "request.json"), "implementation request changed")
    route = json.loads((run / "routed-result.json").read_bytes())
    require(all(route[k] == digest(p) for k, p in
                (("bit_sha256", bit), ("dcp_sha256", dcp), ("hwh_sha256", hwh))),
            "audited implementation changed")
    facts = clock_facts(hwh, run / "reports", target, "w4a8_mlp_1")
    require(facts["timing_and_routing_met"], f"{target} MHz timing or routing failed")
    pins = json.loads((src / "fused-link-inputs.json").read_bytes())
    cfg = root / f"platform/qwen3_4b/fused/link-{target}mhz.cfg"
    xo = root / "hw/linear_B_received/qwen3_4b_fused_235f8a7c/artifacts/w4a8_mlp_4b.xo"
    require(digest(xo) == pins["inputs"][str(xo)] == XO_HASH and
            digest(cfg) == pins["config_sha256"], "link input changed")
    base = root / "evidence/qwen3_4b_A/day01-20261206-111810/fusion-235f8a7c"
    folder = base / f"firmware-{target}"
    folder.mkdir()
    work = folder / "sections"
    work.mkdir()
    hw = src / "link/int"
    capture(["cf2sw", "-a", str(hw / "address_map.xml"), "-sdsl", str(hw / "sdsl.dat"),
             "-xclbin", str(hw / "xclbin_orig.xml"), "-rtd", str(work / "kernel.rtd"),
             "-o", str(work / "kernel.xml")], work, "cf2sw.log")
    build = hw / "w4a8_mlp_4b_build.rtd"
    raw = json.loads(build.read_bytes())["build_metadata"]
    gen = raw["xclbin"]["generated_by"]
    opts = shlex.split(gen["options"])
    clock_id = {150:0, 200:4}[target]
    require(pins["target_mhz"] == target and gen["cl"] == "6511674" and str(xo) in opts and
            opts[opts.index("--clock.id") + 1] == f"{clock_id}:w4a8_mlp_1.ap_clk",
            "build metadata refers to another kernel or clock")
    dsa = raw["dsa"]
    vbnv = "_".join(dsa[k] for k in ("vendor", "board_id", "name", "version_major", "version_minor"))
    container = work / f"w4a8_mlp_4b_{target}.xclbin"
    capture(["xclbinutil", "--target", "hw", "--key-value", "SYS:dfx_enable:false",
             "--key-value", "SYS:PlatformVBNV:" + vbnv,
             "--add-section", "BITSTREAM:RAW:" + str(bit),
             "--add-section", ":JSON:" + str(work / "kernel.rtd"),
             "--add-section", "EMBEDDED_METADATA:RAW:" + str(work / "kernel.xml"),
             "--add-section", "BUILD_METADATA:JSON:" + str(build),
             "--output", str(container)], work, "pack.log")
    capture(["xclbinutil", "--input", container, "--info"], work, "info.txt")
    ids = re.findall(r"UUID \(xclbin\):\s*([a-fA-F0-9-]{36})", (work / "info.txt").read_text())
    require(len(ids) == 1 and bind_bitstream(container, bit, work) == route["bit_sha256"],
            "packaged bitstream or UUID mismatch")
    meta = inspect(container, xo, hwh, work / "container", "w4a8_mlp")
    out = folder / "link-result.json"
    out.write_text(json.dumps(dict(
        status="TIMING_AND_ROUTING_VERIFIED", target_mhz=target, routed=facts,
        source_xo_sha256=XO_HASH, configuration_sha256=digest(cfg),
        source_job=json.loads((src / "request.json").read_bytes())["source_job"],
        xclbin_uuid=ids[0], xclbin_sha256=digest(container), container_metadata=meta,
        bit_sha256=digest(bit), dcp_sha256=digest(dcp),
        rtl_cosim="NOT_TESTED_NONBLOCKING_FOR_LINK", board=None), indent=2))
    package(out, container, bit, hwh, base / f"overlay-{target}", folder / "distribution")
    shutil.copyfile(out, folder / "distribution/link-result.json")
    print(out)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target-mhz',type=int,choices=(150,200),default=150)
    main(parser.parse_args().target_mhz)
