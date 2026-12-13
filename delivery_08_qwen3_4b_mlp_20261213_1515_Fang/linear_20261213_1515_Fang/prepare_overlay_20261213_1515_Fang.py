"""Prepare and merge a KV260 linear-kernel overlay offline against a captured boot base."""
import argparse
from decimal import Decimal
import json
from pathlib import Path
import shutil
import subprocess
import sys
from xml.etree import ElementTree

from routed_clock import CLOCKS, require

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/"platform/a1"))
from audit_overlay_files import get, memory, sha

APP = "qwen3-4b-150"
TEMPLATE = ROOT/"platform/local/a11-mlp-20261023-v1"
TEMPLATE_SHA = "eea4d4f5cbf4f0ffca53a2a49ed529e0b95c69807908d7b656dc3616b0e4536b"


def add_200mhz_clock(overlay):
    # Interrupt controller and AXI VIP retain clk_out1. Only the CU uses clk_out5.
    node = "/fragment@0/__overlay__/misc_clk_1"
    cu = get(overlay, "/__symbols__", "w4a8_linear_v1_1", "s")
    parent_fixups = get(overlay, "/__fixups__", "zynqmp_clk", "s").split()
    require(get(overlay, cu, "clocks") == "1" and
            get(overlay, "/__local_fixups__" + cu, "clocks") == "0", "unexpected CU clock fixup")
    return [
        ["fdtput", "-c", overlay, node],
        ["fdtput", "-t", "s", overlay, node, "compatible", "fixed-factor-clock"],
        ["fdtput", "-t", "x", overlay, node, "#clock-cells", "0"],
        ["fdtput", "-t", "x", overlay, node, "phandle", "7"],
        ["fdtput", "-t", "x", overlay, node, "clocks", "ffffffff", "47"],
        ["fdtput", "-t", "u", overlay, node, "clock-mult", "2"],
        ["fdtput", "-t", "u", overlay, node, "clock-div", "1"],
        ["fdtput", "-t", "s", overlay, "/__fixups__", "zynqmp_clk", *parent_fixups, node + ":clocks:0"],
        ["fdtput", "-t", "x", overlay, cu, "clocks", "7"],
    ]


def prepare(hwh, base, out, target_mhz=150, cu_instance="w4a8_linear_v1_1"):
    require(cu_instance in ("w4a8_linear_v1_1", "w4a8_mlp_1"), "unexpected compute unit")
    fused = cu_instance == "w4a8_mlp_1"
    kernel_name = "w4a8_mlp" if fused else "w4a8_linear_v1"
    compatible = "xlnx,w4a8-mlp-1.0" if fused else "xlnx,w4a8-linear-v1-1.0"
    clock_name, expected_hz = CLOCKS[target_mhz]
    app = f"qwen3-4b-{'fused-' if fused else ''}{target_mhz}"
    template=TEMPLATE/"a11-mlp.dtbo"
    require(sha(template)==TEMPLATE_SHA,"unexpected irq2 overlay template")
    tree=ElementTree.parse(hwh)
    modules={m.get("INSTANCE"):m for m in tree.iter("MODULE")}
    cu=modules[cu_instance]
    hparams=lambda m:{p.get("NAME"):p.get("VALUE") for p in m.findall("./PARAMETERS/PARAMETER")}
    params=hparams(cu)
    intc_params=hparams(modules["axi_intc_0"])
    clock,=[p for p in cu.iter("PORT") if p.get("NAME")=="ap_clk"]
    hz=int(clock.get("CLKFREQUENCY"))
    require(clock.get("SIGNAME")=="clk_wiz_0_"+clock_name and hz==expected_hz and
            cu.get("VLNV")==f"xilinx.com:hls:{kernel_name}:1.0", "wrong CU or kernel clock")
    irq,=[p for p in cu.iter("PORT") if p.get("NAME")=="interrupt"]
    sink,=irq.findall("CONNECTIONS/CONNECTION")
    require((irq.get("SENSITIVITY"),sink.get("INSTANCE"),sink.get("PORT"))==
            ("LEVEL_HIGH","axi_intc_0_intr_1_interrupt_concat","In1"),"unexpected native interrupt path")
    out.mkdir()
    overlay=out/(app+".dtbo")
    shutil.copyfile(template,overlay)
    require(get(overlay,"/fragment@0/__overlay__","firmware-name","s")=="a11-mlp.bit.bin",
            "missing platform firmware property")
    merged=out/"merged-offline.dtb"
    commands=add_200mhz_clock(overlay) if target_mhz==200 else []
    if fused:
        # Keep the existing node address and local phandle fixups; change its CU identity.
        old_path=get(overlay,"/__symbols__","w4a8_linear_v1_1","s")
        commands.extend([
            ["fdtput","-t","s",overlay,"/__symbols__",cu_instance,old_path],
            ["fdtput","-d",overlay,"/__symbols__","w4a8_linear_v1_1"],
            ["fdtput","-t","s",overlay,old_path,"compatible",compatible],
            ["fdtput","-t","s",overlay,old_path,"xlnx,name",cu_instance],
            ["fdtput","-t","s",overlay,old_path,"xlnx,ip-name",kernel_name],
            ["fdtput","-t","s",overlay,old_path,"xlnx,ii",params["II"]],
        ])
        for prop,attr in (("s-axi-control-addr-width","C_S_AXI_CONTROL_ADDR_WIDTH"),
                          ("s-axi-control-data-width","C_S_AXI_CONTROL_DATA_WIDTH"),
                          ("latency","latency"),("machine","machine"),("combinational","combinational")):
            commands.append(["fdtput","-t","u",overlay,old_path,"xlnx,"+prop,str(int(params[attr],0))])
        commands.append(["fdtput","-t","u",overlay,old_path,"xlnx,clk-period",str(int(Decimal(params["clk_period"])*1000000))])
    commands.extend([["fdtput","-t","s",overlay,"/fragment@0/__overlay__","firmware-name",app+".bit.bin"],
              ["fdtoverlay","-i",base,"-o",merged,overlay]])
    for argv in commands:
        subprocess.run(argv,check=True)
    def symbol(name):
        return get(merged,"/__symbols__",name,"s")
    def cells(node, name):
        return [int(x,16) for x in get(merged,node,name).split()]
    cu_path=symbol(cu_instance)
    intc=symbol("axi_intc_0")
    fpga=symbol("fpga_full")
    zocl=symbol("amba")+"/zyxclmm_drm"
    require(memory(base)==memory(merged),"overlay changed RAM, reserved memory or boot arguments")
    require(get(merged,fpga,"firmware-name","s")==app+".bit.bin","unexpected firmware name")
    registers=cells(cu_path,"reg")
    ranges=[r for r in modules["ps_e"].iter("MEMRANGE") if r.get("INSTANCE")==cu.get("INSTANCE")]
    reg,=ranges
    start=int(reg.get("BASEVALUE"),0)
    span=int(reg.get("HIGHVALUE"),0)-start+1
    require(registers==[0,start,0,span] and (start,span)==(0xb0000000,65536),"CU aperture differs")
    require(get(merged,cu_path,"compatible","s")==compatible and
            get(merged,cu_path,"xlnx,name","s")==cu.get("INSTANCE") and
            get(merged,cu_path,"xlnx,ip-name","s")==cu.get("MODTYPE"),"CU identity differs")
    for prop,attr in (("s-axi-control-addr-width","C_S_AXI_CONTROL_ADDR_WIDTH"),
                      ("s-axi-control-data-width","C_S_AXI_CONTROL_DATA_WIDTH"),("latency","latency"),
                      ("machine","machine"),("combinational","combinational")):
        require(cells(cu_path,"xlnx,"+prop)==[int(params[attr],0)],"CU "+prop+" differs")
    require(get(merged,cu_path,"xlnx,ii","s")==params["II"] and
            cells(cu_path,"xlnx,clk-period")==[int(Decimal(params["clk_period"])*1000000)],"CU timing metadata differs")
    fixed=fpga+("/misc_clk_1" if target_mhz==200 else "/misc_clk_0")
    original_clock=cells(fpga+"/misc_clk_0","phandle")
    for name, pin in (("axi_intc_0","s_axi_aclk"), ("axi_vip_pltf","aclk")):
        clk,=[p for p in modules[name].iter("PORT") if p.get("NAME")==pin]
        require(clk.get("CLKFREQUENCY")=="149998500" and cells(symbol(name),"clocks")==original_clock,
                "peripheral clock differs from hardware: "+name)
    source=fpga+"/clocking0"
    rate,=cells(source,"assigned-clock-rates")
    mult,=cells(fixed,"clock-mult")
    div,=cells(fixed,"clock-div")
    require(get(merged,cu_path,"clock-names","s")=="ap_clk" and cells(cu_path,"clocks")==cells(fixed,"phandle")
            and cells(fixed,"clocks")==cells(source,"assigned-clocks") and abs(rate*mult/div-hz)<=2,
            "DT clock source, multiplier or rate differs from HWH")
    ph,=cells(intc,"phandle")
    lines=int(intc_params["C_NUM_INTR_INPUTS"],0)
    require(lines==32 and cells(intc,"xlnx,num-intr-inputs")==[lines] and
            cells(intc,"xlnx,kind-of-intr")==[int(intc_params["C_KIND_OF_INTR"],0)]==[0xfffffffd]
            and cells(intc,"interrupts")==[0,0x59,4] and cells(cu_path,"interrupt-parent")==[ph]
            and cells(cu_path,"interrupts")==[1,4] and get(merged,zocl,"compatible","s")=="xlnx,zocl"
            and cells(zocl,"interrupts-extended")==[v for i in range(lines) for v in (ph,i,4)],
            "CU, interrupt controller or ZOCL mapping differs")
    shell=TEMPLATE/"shell.json"
    require(json.loads(shell.read_bytes())==dict(shell_type="XRT_FLAT",num_pl_slots=1,num_aie_slots=0),
            "expected single-slot XRT shell")
    shutil.copyfile(shell,out/"shell.json")
    result=dict(scope="OFFLINE_OVERLAY_MERGE",board_loaded=False,application=app,base_sha256=sha(base),
                hwh_sha256=sha(hwh),template_sha256=TEMPLATE_SHA,dtbo_sha256=sha(overlay),
                merged_base_sha256=sha(merged),shell_sha256=sha(shell),cu_base=start,cu_span=span,
                cu_irq=[1,4],intc_parent_irq=[0,0x59,4],zocl_irq_lines=lines,hwh_clock_hz=hz,
                fixed_clock_parent_hz=rate,mult=mult,div=div,memory_and_bootargs_identical=True,
                commands=[[str(x) for x in cmd] for cmd in commands])
    (out/"overlay.json").write_text(json.dumps(result,indent=2)+"\n",encoding="utf8")
    return result


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("hwh","base","out"):
        p.add_argument(name,type=Path)
    p.add_argument("--target-mhz",type=int,choices=CLOCKS,default=150)
    p.add_argument("--cu-instance",choices=("w4a8_linear_v1_1","w4a8_mlp_1"),default="w4a8_linear_v1_1")
    a=p.parse_args()
    print(json.dumps(prepare(a.hwh,a.base,a.out,a.target_mhz,a.cu_instance)))
