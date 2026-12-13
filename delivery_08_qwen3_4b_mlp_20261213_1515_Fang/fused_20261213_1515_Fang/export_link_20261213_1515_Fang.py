"""Export the official fused-MLP design for the licensed native implementation."""
from pathlib import Path
import argparse
import hashlib
import json
import os
import subprocess

root=Path(__file__).resolve().parents[3]
queue=Path('/home/member-a/kv260-build/ra02-coordinator')
job=json.loads((queue/'active.json').read_bytes())
assert job['owner']=='A' and not job['board_authorized']
assert Path.cwd()==queue/'work'/job['job']
platform=Path('/home/member-a/AMDDesignTools/2026.1/Vitis/base_platforms/kv260_base/kv260_base.xpfm')
xo=root/'hw/linear_B_received/qwen3_4b_fused_235f8a7c/artifacts/w4a8_mlp_4b.xo'
parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--target-mhz',type=int,choices=(150,200),default=150)
target=parser.parse_args().target_mhz
cfg=Path(__file__).with_name(f'link-{target}mhz.cfg')
pins={platform:'563308140b285caf10ee9fd5294fc401b14390fd99267855cabd11e1c6b0f6aa',
      platform.parent/'hw/hw.xsa':'97daf86957a2839965cac39a0a6dc36a4619c96c127ad8fb98b9ca5e960c0630',
      xo:'f91f92b64736fa7c188c7966966e6480b36f096de9c0b50e8e5603c4748d6974'}
for p,h in pins.items():assert hashlib.sha256(p.read_bytes()).hexdigest()==h,p
assert '6511674' in subprocess.check_output(['v++','--version'],text=True)
assert 'XCL_EMULATION_MODE' not in os.environ
argv=['v++','--link','--target','hw','--save-temps','--export_script','--platform',str(platform),
      '--config',str(cfg),'--vivado.synth.jobs','2','--vivado.impl.jobs','2',
      '--output','w4a8_mlp_4b.xclbin',str(xo)]
Path('fused-link-inputs.json').write_text(json.dumps(dict(source_commit='235f8a7ca5f494434d673f160c7e6bb7bb1e433f',
    inputs={str(p):h for p,h in pins.items()},config_sha256=hashlib.sha256(cfg.read_bytes()).hexdigest(),
    target_mhz=target,rtl_cosim='NOT_TESTED',board='NOT_TESTED',argv=argv),indent=2))
raise SystemExit(subprocess.run(argv).returncode)
