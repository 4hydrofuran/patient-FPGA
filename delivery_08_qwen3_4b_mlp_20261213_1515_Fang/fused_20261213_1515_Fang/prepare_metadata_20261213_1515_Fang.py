"""Check generated container metadata before bitstream completion; not deployable."""
from pathlib import Path
import sys,json,subprocess,hashlib
root=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(root/'platform/qwen3_4b/linear'))
from container_metadata import inspect
src=root/'local/q4f1/link/int'
out=root/'evidence/qwen3_4b_A/day01-20261206-111810/fusion-235f8a7c/metadata-preflight'
out.mkdir()
def call(cmd,label):
 with (out/(label+'.log')).open('xb') as f:subprocess.run(cmd,stdout=f,stderr=subprocess.STDOUT,check=True)
call(['cf2sw','-a',str(src/'address_map.xml'),'-sdsl',str(src/'sdsl.dat'),'-xclbin',str(src/'xclbin_orig.xml'),'-rtd',str(out/'kernel.rtd'),'-o',str(out/'kernel.xml')],'cf2sw')
container=out/'metadata-only.xclbin'
call(['xclbinutil','--target','hw','--add-section',':JSON:'+str(out/'kernel.rtd'),'--add-section','EMBEDDED_METADATA:RAW:'+str(out/'kernel.xml'),'--output',str(container)],'pack')
hwh=root/'local/q4f1/link/vivado/vpl/prj/prj.gen/sources_1/bd/MPSoC_ext_platform/hw_handoff/MPSoC_ext_platform.hwh'
xo=root/'hw/linear_B_received/qwen3_4b_fused_235f8a7c/artifacts/w4a8_mlp_4b.xo'
result=inspect(container,xo,hwh,out/'audit','w4a8_mlp')
result.update(scope='GENERATED_METADATA_PREFLIGHT_ONLY',deployable=False,board='NOT_TESTED',bitstream_present=False)
(out/'result.json').write_text(json.dumps(result,indent=2))
print(json.dumps(result))
