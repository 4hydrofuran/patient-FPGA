"""Read CU clock, route, timing and resource evidence from one routed Vivado project."""
import argparse
import hashlib
import json
from pathlib import Path
import re
from xml.etree import ElementTree


CLOCKS = {150:("clk_out1",149998500), 200:("clk_out5",199998000)}
FIELDS = ("WNS_ns","TNS_ns","setup_failed","setup_total","WHS_ns","THS_ns","hold_failed","hold_total",
          "WPWS_ns","TPWS_ns","pulse_failed","pulse_total")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def parse_row(line):
    values = line.split()
    require(len(values)==len(FIELDS), "incomplete routed timing row")
    return {key:(float(v) if key.endswith("_ns") else int(v)) for key,v in zip(FIELDS,values)}


def clock_facts(hwh, reports, target, cu_instance="w4a8_linear_v1_1"):
    require(cu_instance in ("w4a8_linear_v1_1", "w4a8_mlp_1"), "unexpected compute unit")
    paths = [hwh, *(reports/name for name in ("timing.rpt","route_status.rpt","utilization.rpt"))]
    raw = [p.read_bytes() for p in paths]
    clock,hz = CLOCKS[target]
    cells = [m for m in ElementTree.fromstring(raw[0]).iter("MODULE") if m.get("INSTANCE")==cu_instance]
    require(len(cells)==1, "expected one W4A8 compute unit")
    pins = [p for p in cells[0].iter("PORT") if p.get("NAME")=="ap_clk"]
    require(len(pins)==1 and pins[0].get("SIGNAME")=="clk_wiz_0_"+clock and
            pins[0].get("CLKFREQUENCY")==str(hz), "CU ap_clk differs from the selected platform clock")
    timing,route,util = (s.decode("utf8") for s in raw[1:])
    design_part = timing.split("| Design Timing Summary",1)[1].split("| Clock Summary",1)[0]
    overall = parse_row(design_part.split("WNS(ns)",1)[1].splitlines()[2])
    clocks = timing.split("| Clock Summary",1)[1].split("| Intra Clock Table",1)[0]
    routed_name = clock+"_MPSoC_ext_platform_clk_wiz_0_0"
    pattern = r"^\s*"+re.escape(routed_name)+r"\s+\{[^}]+\}\s+([\d.]+)\s+([\d.]+)\s*$"
    matches = re.findall(pattern,clocks,re.M)
    require(len(matches)==1,"missing or ambiguous routed clock waveform")
    period,frequency = map(float,matches[0])
    require(abs(period-1e9/hz)<.001 and abs(frequency-target)<.004, "routed waveform differs from platform")
    intra = timing.split("| Intra Clock Table",1)[1].split("| Inter Clock Table",1)[0]
    rows = [s.split(maxsplit=1)[1] for s in intra.splitlines() if s.split()[:1]==[routed_name]]
    require(len(rows)==1,"missing intra-clock path summary")
    local = parse_row(rows[0])
    checks = dict((k,int(v)) for k,v in re.findall(r"checking ([a-z_]+) \((\d+)\)",timing))
    def number(label):
        found=re.findall(re.escape(label)+r"\.*\s*:\s*(\d+)",route)
        require(len(found)==1,"missing or duplicate route metric "+label)
        return int(found[0])
    routed, total, errors = (number(k) for k in ("of fully routed nets","of routable nets","of nets with routing errors"))
    table = [[v.strip() for v in s.split("|")[1:-1]] for s in util.splitlines() if s.startswith("|")]
    header = next(row for row in table if row[:2]==["Instance","Module"])
    require({"Total LUTs","FFs","DSP Blocks","RAMB36","RAMB18","URAM"}<=set(header[2:]), "incomplete resource columns")
    resources = {}
    for cell in ("MPSoC_ext_platform_wrapper",cu_instance):
        matches = [r for r in table if r and r[0]==cell]
        require(len(matches)==1 and len(matches[0])==len(header), "missing utilization for "+cell)
        resources[cell]=dict(zip(header[2:], map(int,matches[0][2:])))
    fits = (all(r[k]>=0 for r in (local,overall) for k in ("WNS_ns","WHS_ns","WPWS_ns")) and
            all(r[k]==0 for r in (local,overall) for k in ("TNS_ns","THS_ns","TPWS_ns","setup_failed","hold_failed","pulse_failed")) and
            all(r[k]>0 for r in (local,overall) for k in ("setup_total","hold_total","pulse_total")) and
            checks.get("unconstrained_internal_endpoints")==checks.get("no_clock")==0 and routed==total>0 and errors==0)
    return dict(scope="ROUTED_PROJECT_CLOCK_TIMING_RESOURCES",target_mhz=target,cu_pin=pins[0].attrib,
                routed_clock=routed_name,period_ns=period,reported_frequency_mhz=frequency,design_timing=overall,
                clock_timing=local,check_timing=checks,routable_nets=total,fully_routed_nets=routed,routing_errors=errors,
                utilization=resources,timing_and_routing_met=fits,board_measured_frequency_mhz=None,
                sha256={p.name:hashlib.sha256(data).hexdigest() for p,data in zip(paths,raw)})


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("hwh",type=Path)
    parser.add_argument("reports",type=Path)
    parser.add_argument("--target-mhz",type=int,choices=CLOCKS,required=True)
    parser.add_argument("--cu-instance", choices=("w4a8_linear_v1_1", "w4a8_mlp_1"), default="w4a8_linear_v1_1")
    args=parser.parse_args()
    result=clock_facts(args.hwh,args.reports,args.target_mhz,args.cu_instance)
    print(json.dumps(result,indent=2))
    if not result["timing_and_routing_met"]:
        raise SystemExit(1)
