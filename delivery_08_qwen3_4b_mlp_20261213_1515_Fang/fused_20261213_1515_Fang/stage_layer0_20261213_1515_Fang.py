"""Stage the verified layer-zero package after the user powers on the board."""
from pathlib import Path
import hashlib
import json
import re
import shlex
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[3]
BASE = ROOT/'evidence/qwen3_4b_A/day01-20261206-111810'
sys.path.insert(0, str(BASE))
from stage_model import call, host, opts, ssh
from board_admin import sudo


def main(boot, model=False, target_mhz=150):
    if not re.fullmatch(r'[0-9a-f-]{36}', boot):
        raise ValueError('invalid boot ID')
    fusion = BASE/'fusion-235f8a7c'
    if target_mhz==200 and model:
        raise ValueError('the 200 MHz package contains independent samples only')
    label = 'v2' if target_mhz==150 else '200'
    receipt = json.loads((fusion/('layer0-model-package.json' if model else f'layer0-resident-package-{label}.json')).read_bytes())
    archive = fusion/receipt['archive']
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != receipt['sha256']:
        raise ValueError('package changed')
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        if len(set(names)) != len(names) or any(n.startswith('/') or '..' in Path(n).parts for n in names):
            raise ValueError('invalid archive members')
        pins_sha = hashlib.sha256(z.read('pins.json')).hexdigest()
    tag = 'qwen4b-profile-'+boot[:8]+'-fused-l0'+('-model' if model else '')
    if target_mhz == 200:
        tag += '-200'
    target = '/var/lib/'+tag
    remote = '/home/ubuntu/kv260-qwen3-4b/'+tag+'.zip'
    old = json.loads((BASE/'board-after-cold-02.json').read_bytes())
    identity = json.loads(ssh(tag+'-identity', 'python3 -I -c '+shlex.quote((BASE/'board_readonly.py').read_text())))
    if not (identity['boot_id'] == boot and identity['machine_sha256'] == old['machine_sha256'] and
            identity['kernel'] == old['kernel'] and 'cma=1300M' in identity['boot_args'] and
            not identity['lease_present'] and not identity['zocl']):
        raise ValueError('board must be idle on the reviewed boot; resolve prior-boot lease first')
    ssh(tag+'-dest', 'test ! -e '+remote+' && test ! -e '+target)
    call(tag+'-upload', ['scp', *opts, str(archive), host+':'+remote])
    code = f'''from pathlib import Path
import hashlib,json,os,zipfile
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()=={boot!r}
dest=Path({target!r})
os.umask(0o077)
with open({remote!r},'rb') as stream:
 h=hashlib.sha256()
 for block in iter(lambda:stream.read(4<<20),b''):h.update(block)
 assert h.hexdigest()=={digest!r}
 with zipfile.ZipFile(stream) as z:
  assert z.namelist()=={names!r}
  raw=z.read('pins.json')
  assert hashlib.sha256(raw).hexdigest()=={pins_sha!r}
  pins=json.loads(raw)
  assert set(pins)==set(z.namelist())-{{'pins.json'}}
  staged=dest.with_suffix('.installing')
  staged.mkdir(mode=0o700)
  for name,pin in pins.items():
   data=z.read(name)
   assert hashlib.sha256(data).hexdigest()==pin
   file=staged/name
   file.parent.mkdir(parents=True,exist_ok=True)
   file.write_bytes(data)
  (staged/'pins.json').write_bytes(raw)
  (staged/{'llama-server' if model else 'fused-samples-a53'!r}).chmod(0o700)
  staged.rename(dest)
print('fused layer-zero package installed')
'''
    print(sudo(tag+'-installed', 'python3 -I -c '+shlex.quote(code), limit=600))


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('boot')
    parser.add_argument('--model', action='store_true')
    parser.add_argument('--target-mhz',type=int,choices=(150,200),default=150)
    args = parser.parse_args()
    main(args.boot, args.model, args.target_mhz)
