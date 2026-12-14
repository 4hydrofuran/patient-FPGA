"""Archive a clean full C simulation and synthesis from the same source tree."""
import hashlib
import shutil
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

root = Path(sys.argv[1] if len(sys.argv)>1 else "D:/temp/kv260_mlp_1p7b_v1")
sim = Path(sys.argv[2]) if len(sys.argv)>2 else root
simlog = sim/("csim_direct.log" if len(sys.argv)>2 else "csim.log")
here = Path(__file__).resolve().parent
build = root/"hls_build"
reports = here/"reports"
artifacts = here/"artifacts"
for pattern in ("*.cpp","*.hpp","*.cfg"):
    for f in here.glob(pattern):
        if any(f.read_bytes() != (base/"src"/f.name).read_bytes() for base in (root,sim)):
            raise ValueError("Staged source differs: "+f.name)
if b"OVERALL: PASS T=1..8 total_outputs=73728 mismatch=0" not in simlog.read_bytes():
    raise ValueError("Missing full C simulation pass")
xo = build/"w4a8_mlp.xo"
if not xo.exists(): xo = root/"w4a8_mlp.xo"
xml = build/"hls/kernel.xml"
if not xml.exists(): xml=build/"kernel.xml"
def check_interface(data):
    kernel=ET.fromstring(data).find(".//kernel")
    args=[(a.get("name"),int(a.get("offset"),0),int(a.get("size"),0),a.get("port")) for a in kernel.findall(".//arg")]
    expected=list(zip("weights weight_scales input input_scales token_count output status".split(),
                      [0x10,0x1c,0x28,0x34,0x40,0x48,0x54],[8,8,8,8,4,8,8],
                      "M_AXI_GMEM_W M_AXI_GMEM_SW M_AXI_GMEM_X M_AXI_GMEM_X S_AXI_CONTROL M_AXI_GMEM_Y M_AXI_GMEM_Y".split()))
    if args!=expected or kernel.get("name")!="w4a8_mlp" or kernel.get("hwControlProtocol")!="ap_ctrl_hs":
        raise ValueError("Unexpected host interface: "+str(args))
check_interface(xml.read_bytes())
with zipfile.ZipFile(xo) as z:
    if z.testzip() is not None:
        raise ValueError("Corrupted XO")
    names=[n for n in z.namelist() if n.endswith("/kernel.xml") or n=="kernel.xml"]
    if not names:
        raise ValueError("Missing kernel.xml in XO")
    for n in names:
        check_interface(z.read(n))
reports.mkdir(exist_ok=True)
artifacts.mkdir(exist_ok=True)
shutil.copy2(simlog,reports/"csim.log")
for f in [xml, root/"synth.log", *(build/"hls/syn/report").glob("*_csynth.rpt")]:
    shutil.copy2(f,reports/f.name)
out=artifacts/"w4a8_mlp_1p7b.xo"
shutil.copy2(xo,out)
digest=hashlib.sha256(out.read_bytes()).hexdigest()
out.with_suffix(".xo.sha256").write_text(digest+"  "+out.name+"\n",encoding="ascii")
print("Verified kernel interface and archive CRC.",digest)

