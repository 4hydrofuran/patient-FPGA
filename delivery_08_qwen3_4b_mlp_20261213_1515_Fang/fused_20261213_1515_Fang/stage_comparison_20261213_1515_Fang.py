"""Create immutable input directories for alternating 3-A2 board windows."""
import hashlib
import json
import shlex
import uuid
import zipfile

from stage_hybrid import BASE, FUSION, sudo


def reuse_paired_template(boot, previous_boot):
    for value in (boot, previous_boot):
        assert str(uuid.UUID(value))==value
    tag=f'qwen4b-profile-{boot[:8]}-fused-h32-pairs'
    prior=f'qwen4b-profile-{previous_boot[:8]}-fused-h32-pairs'
    code=f"""import os,json
from pathlib import Path
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()=={boot!r}
assert not Path('/var/lock/kv260-a1/active').exists() and not Path('/sys/module/zocl').exists()
src=Path('/var/lib/{prior}')
dst=Path('/var/lib/{tag}')
tmp=dst.with_suffix('.installing')
assert not dst.exists() and src.resolve()==src and src.stat().st_uid==0
os.umask(0o077)
tmp.mkdir()
for n in [*json.loads((src/'pins.json').read_bytes()),'pins.json']:
 p=src/n
 assert p.resolve()==p and src in p.parents and p.stat().st_uid==0 and not p.stat().st_mode&0o022
 target=tmp/n
 target.parent.mkdir(parents=True,exist_ok=True)
 os.link(p,target)
tmp.rename(dst)
print(dst)"""
    sudo(tag+'-installed','python3 -I -c '+shlex.quote(code))


def stage_linear(boot):
    if str(uuid.UUID(boot)) != boot:
        raise ValueError('invalid boot ID')
    result = json.loads((FUSION/('board-capacity-'+boot[:8])/'result.json').read_bytes())
    profile = result['board_profile']
    if (result['boot_id'] != boot or result['worker_exit'] != 0 or not result['lease_released']
            or not result['default_restored'] or profile['layers_in_trial'] != 36
            or profile['boot_id'] != boot or profile['status'] != 'BOARD_VERIFIED'):
        raise ValueError('current-boot 200 MHz capacity profile required')
    tag = 'qwen4b-profile-'+boot[:8]
    fused = '/var/lib/'+tag+'-fused-h32-pairs'
    old = '/var/lib/qwen4b-profile-58c3c739-200-multi36'
    target = '/var/lib/'+tag+'-linear-multi32'
    with zipfile.ZipFile(BASE/'qwen4b-profile-200-multi36.zip') as z:
        old_pins = json.loads(z.read('pins.json'))
        timeout = json.loads(z.read('inputs/deployment.json'))['timeout_ms']
    old_files = ['link-result.json','manifest.json','qwen3-4b-200.xclbin','qwen3-4b-200.dtbo',
                 'qwen3-4b-200.bit.bin','shell.json','inputs/config.json','inputs/source.json',
                 'inputs/libqwen3_4b_linear.so']
    old_pins = {n:old_pins[n] for n in old_files}
    # Reuse original per-matrix hashes to verify the slices of each shared file.
    source = FUSION/'gguf-intake/manifest.json'
    sidecar_pin = hashlib.sha256(source.read_bytes()).hexdigest()
    assert sidecar_pin == 'ec199f8a5c74451a41a6618bb5e5654abd36996f0a2920fb5203218b58848e06'
    code = f"""from pathlib import Path
import json,hashlib,os,stat
def digest(p):
 h=hashlib.sha256()
 with p.open('rb') as f:
  for block in iter(lambda:f.read(4<<20),b''):h.update(block)
 return h.hexdigest()
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()=={boot!r}
assert not Path('/var/lock/kv260-a1/active').exists() and not Path('/sys/module/zocl').exists()
os.umask(0o077)
fused,old,dest=map(Path,{[fused,old,target]!r})
assert not dest.exists()
staged=dest.with_suffix('.installing')
staged.mkdir()
pins={{}}
def link(source,name,expected):
 assert source.resolve()==source and source.stat().st_uid==0 and not source.stat().st_mode & 0o022
 assert digest(source)==expected
 p=staged/name
 p.parent.mkdir(parents=True,exist_ok=True)
 os.link(source,p)
 pins[name]=expected
def save(name,value):
 p=staged/name
 p.write_text(json.dumps(value,indent=2)+'\\n')
 pins[name]=digest(p)
fused_pins=json.loads((fused/'pins.json').read_bytes())
common=['capacity_window.py','zocl.refcount.ko','layer0_window.py','paired_worker.py',
        'paired-requests.json','llama-server','model.json','replay_one.py','worker_observation.py']
for name,pin in fused_pins.items():
 if name in common or name.startswith('support/'):link(fused/name,name,pin)
 elif name.startswith('weights/layer') and name.endswith('.bin'):
  link(fused/name,'inputs/'+Path(name).name,pin)
assert all(n in pins for n in common)
for name,pin in {old_pins!r}.items():link(old/name,name,pin)
link(fused/'sidecar-manifest.json','inputs/manifest.json',{sidecar_pin!r})
save('inputs/profile.json',{profile!r})
cfg=json.loads((staged/'inputs/config.json').read_bytes())
assert cfg['xclbin_sha256']=={profile['xclbin_sha256']!r}==pins['qwen3-4b-200.xclbin']
selected=[[i,op] for i in range(36) if i not in (6,16,34,35) for op in ('gate','up','down')]
def descriptor(name):return dict(file=name,sha256=pins['inputs/'+name])
save('inputs/deployment.json',dict(backend='QWEN3_4B_LINEAR_V1',fpga_required=True,
 model_sha256=json.loads((staged/'model.json').read_bytes())['sha256'], weight_storage='gate_up_down',
 projections=selected,timeout_ms={timeout!r},trace_batches=False,sidecar=descriptor('manifest.json'),
 host_library=descriptor('libqwen3_4b_linear.so'),backend_config=descriptor('config.json')))
(staged/'pins.json').write_text(json.dumps(pins,indent=2)+'\\n')
staged.rename(dest)
print(digest(dest/'pins.json'),dest)"""
    print(sudo(tag+'-linear32-inputs', 'python3 -I -c '+shlex.quote(code), limit=600))


def stage_round(boot, mode, index):
    if str(uuid.UUID(boot)) != boot or mode not in ('paired','linear') or not 1 <= index <= 12:
        raise ValueError('invalid window')
    suffix = 'fused-h32-pairs' if mode=='paired' else 'linear-multi32'
    template = f'qwen4b-profile-{boot[:8]}-{suffix}'
    label = template+f'-p{index:02d}'
    code = f"""import os,json,hashlib,stat
from pathlib import Path
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()=={boot!r}
assert not Path('/var/lock/kv260-a1/active').exists() and not Path('/sys/module/zocl').exists()
base=Path('/var/lib/{template}')
dest=Path('/var/lib/{label}')
assert not dest.exists()
os.umask(0o077)
staged=dest.with_suffix('.installing')
staged.mkdir()
pins=json.loads((base/'pins.json').read_bytes())
for n in pins:
 p=base/n
 assert p.resolve()==p and p.stat().st_uid==0 and not p.stat().st_mode & 0o022
 target=staged/n
 target.parent.mkdir(parents=True,exist_ok=True)
 os.link(p,target)
raw=json.dumps({{'index':{index}}}).encode()
(staged/'round.json').write_bytes(raw)
pins['round.json']=hashlib.sha256(raw).hexdigest()
(staged/'pins.json').write_text(json.dumps(pins,indent=2)+'\\n')
staged.rename(dest)
print(dest)"""
    print(sudo(label+'-installed','python3 -I -c '+shlex.quote(code),limit=120))
