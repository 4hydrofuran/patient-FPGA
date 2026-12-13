"""Upload the pinned concise-tl GGUF once after checking board identity and disk space."""
from pathlib import Path
import json
import re
import shlex
import sys

ROOT=Path(__file__).resolve().parents[3]
BASE=ROOT/'evidence/qwen3_4b_A/day01-20261206-111810'
sys.path.insert(0,str(BASE))
from stage_model import call, host, opts, ssh


def main(boot):
    if not re.fullmatch(r'[0-9a-f-]{36}',boot):raise ValueError('invalid boot ID')
    d=BASE/'fusion-235f8a7c'
    received=json.loads((d/'gguf-intake/download.json').read_bytes())
    package=json.loads((d/'layer0-model-package.json').read_bytes())
    model=package['gguf_uploaded_separately']
    source=Path(received['local_file'])
    assert received['sha256']==model['sha256'] and source.stat().st_size==model['bytes']
    archive_bytes=(d/package['archive']).stat().st_size
    remote=model['file']
    preflight=f'''import hashlib,json,shutil
from pathlib import Path
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()=={boot!r}
assert hashlib.sha256(Path('/etc/machine-id').read_bytes()).hexdigest()=='ea4ea714200e50181c4375b385b1e3c4a0f6d199ccb60182d62f86bcf47b64ec'
p=Path({remote!r})
exists=p.is_file()
if exists:
 h=hashlib.sha256()
 with p.open('rb') as f:
  for b in iter(lambda:f.read(4<<20),b''):h.update(b)
 assert p.stat().st_size=={model['bytes']} and h.hexdigest()=={model['sha256']!r}
free=shutil.disk_usage(p.parent).free
needed=(0 if exists else {model['bytes']})+{2*archive_bytes}+(256<<20)
print(json.dumps(dict(existing_verified=exists,free_bytes=free,needed_bytes=needed)))
assert free>=needed,'insufficient free space: review redundant board upload archives before proceeding'
assert not p.with_suffix(p.suffix+'.part').exists(),'prior partial upload requires review'
'''
    state=json.loads(ssh('fusion-gguf-'+boot[:8]+'-space','python3 -I -c '+shlex.quote(preflight),limit=600))
    if not state['existing_verified']:
        call('fusion-gguf-'+boot[:8]+'-upload',['scp',*opts,str(source),host+':'+remote+'.part'],limit=1200)
        finish=f'''import hashlib,json,os
from pathlib import Path
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()=={boot!r}
p=Path({remote!r});part=Path({remote+'.part'!r})
h=hashlib.sha256()
with part.open('rb') as f:
 for b in iter(lambda:f.read(4<<20),b''):h.update(b)
assert part.stat().st_size=={model['bytes']} and h.hexdigest()=={model['sha256']!r}
os.link(part,p);part.unlink()
print(json.dumps(dict(status='BOARD_GGUF_HASH_VERIFIED',file=str(p),sha256=h.hexdigest(),bytes=p.stat().st_size)))
'''
        result=json.loads(ssh('fusion-gguf-'+boot[:8]+'-verified','python3 -I -c '+shlex.quote(finish),limit=600))
    else:
        result=dict(status='EXISTING_BOARD_GGUF_HASH_VERIFIED',**model)
    result['boot_id']=boot
    (d/('board-gguf-'+boot[:8]+'.json')).write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result))


if __name__=='__main__':main(sys.argv[1])
