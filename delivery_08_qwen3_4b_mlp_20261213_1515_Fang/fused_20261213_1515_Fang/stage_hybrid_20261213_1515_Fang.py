"""Install the 32-layer candidate using the verified layer-zero installation."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import sys
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[3]
BASE = ROOT / 'evidence/qwen3_4b_A/day01-20261206-111810'
FUSION = BASE / 'fusion-235f8a7c'
sys.path.insert(0, str(BASE))
from stage_model import call, host, opts, ssh
from board_admin import sudo


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def stage(boot):
    if str(uuid.UUID(boot)) != boot:
        raise ValueError('invalid boot ID')
    tag = f'qwen4b-profile-{boot[:8]}-fused-h32-model'
    prior = f'/var/lib/qwen4b-profile-{boot[:8]}-fused-l0-model'
    target = '/var/lib/' + tag
    upload = '/home/ubuntu/kv260-qwen3-4b/' + tag + '-inputs'
    proof_dir = FUSION / ('board-model-' + boot[:8])
    numeric = proof_dir / 'numeric-comparison.json'
    proof = json.loads(numeric.read_bytes())
    if (proof['boot_id'] != boot or proof['scope'] != 'BOARD_FUSED_LAYER0_MODEL'
            or proof['status'] != 'PASS' or proof['sha256']['result.json'] != sha(proof_dir/'result.json')):
        raise ValueError('layer-zero numeric evidence required')
    package = json.loads((FUSION/'layer0-model-package.json').read_bytes())
    archive = FUSION / package['archive']
    if sha(archive) != package['sha256']:
        raise ValueError('layer-zero archive differs')
    with zipfile.ZipFile(archive) as z:
        pins = json.loads(z.read('pins.json'))
    checked = FUSION / 'fused-all-w4-checked'
    full = checked / 'fused_manifest.json'
    if sha(full) != json.loads((checked/'pack-receipt.json').read_bytes())['manifest_sha256']:
        raise ValueError('checked manifest differs')
    manifest = json.loads(full.read_bytes())
    selected = [i for i in range(36) if i not in (6, 16, 34, 35)]
    manifest['layers'] = [e for e in manifest['layers'] if e['layer'] in selected]
    if [e['layer'] for e in manifest['layers']] != selected:
        raise ValueError('missing a selected layer')
    manifest['layer_count'] = len(selected)
    local = FUSION / (tag + '-inputs')
    local.mkdir()
    (local/'weights').mkdir()
    (local/'weights/fused_manifest.json').write_text(json.dumps(manifest, indent=2)+'\n')
    files = {'layer0-numeric.json': numeric}
    for name in ('layer0_window.py', 'model_worker.py'):
        files[name] = Path(__file__).with_name(name)
    for entry in manifest['layers']:
        if not entry['invalid_w4_0x8_checked'] or entry['invalid_w4_0x8_count'] != 0:
            raise ValueError('unverified W4 payload')
        for kind in ('w', 'sw'):
            name = entry[kind+'_file']
            key = 'weights/' + name
            if entry['layer'] == 0:
                if pins[key] != entry[kind+'_sha256']:
                    raise ValueError('layer-zero payload differs')
            else:
                files[key] = checked / name
                if sha(files[key]) != entry[kind+'_sha256']:
                    raise ValueError('changed fused payload: ' + name)
    for name, source in files.items():
        if name.startswith('weights/'):
            os.link(source, local/name)
        else:
            (local/name).write_bytes(source.read_bytes())
    transferred = ['weights/fused_manifest.json', *files]
    pins.update({name: sha(local/name) for name in transferred})
    (local/'pins.json').write_text(json.dumps(pins, indent=2)+'\n')
    pins_digest = sha(local/'pins.json')
    transfer_bytes = sum(p.stat().st_size for p in local.rglob('*') if p.is_file())
    common = f"""from pathlib import Path
import hashlib,json,os,shutil,stat,subprocess
def digest(p):
 h=hashlib.sha256()
 with p.open('rb') as f:
  for block in iter(lambda:f.read(4<<20),b''):h.update(block)
 return h.hexdigest()
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()=={boot!r}
assert 'cma=1300M' in Path('/proc/cmdline').read_text().split()
assert digest(Path('/etc/machine-id'))=='ea4ea714200e50181c4375b385b1e3c4a0f6d199ccb60182d62f86bcf47b64ec'
assert not Path('/var/lock/kv260-a1/active').exists() and not Path('/sys/module/zocl').exists()
assert subprocess.run(['pgrep','-x','llama-server']).returncode==1
prior,upload,dest=map(Path,{[prior,upload,target]!r})
assert digest(prior/'result.json')=={proof['sha256']['result.json']!r}
assert not dest.exists()
"""
    preflight = common + f"""
assert not upload.exists() and shutil.disk_usage(upload.parent).free >= {transfer_bytes}+(256<<20)+(30<<20)
print('Ready for', {transfer_bytes}, 'bytes')
"""
    sudo(tag+'-preflight', 'python3 -I -c ' + shlex.quote(preflight))
    call(tag+'-upload', ['scp', *opts, '-r', str(local), host+':'+upload], limit=1500)
    install = common + f"""
os.umask(0o077)
assert digest(upload/'pins.json')=={pins_digest!r}
pins=json.loads((upload/'pins.json').read_bytes())
incoming=set({transferred!r})
staging=dest.with_suffix('.installing')
staging.mkdir()
for name,pin in pins.items():
 rel=Path(name)
 assert not rel.is_absolute() and '..' not in rel.parts
 target=staging/rel
 target.parent.mkdir(parents=True,exist_ok=True)
 if name in incoming:
  source=upload/rel
  assert source.resolve()==source and stat.S_ISREG(source.lstat().st_mode)
  shutil.copyfile(source,target)
  assert digest(target)==pin
  source.unlink()
 else:
  source=prior/rel
  assert source.resolve()==source and source.stat().st_uid==0 and digest(source)==pin
  os.link(source,target)
shutil.copyfile(upload/'pins.json', staging/'pins.json')
assert digest(staging/'pins.json')=={pins_digest!r}
staging.rename(dest)
print('Installed',len(pins),'pinned files in',dest)
"""
    print(sudo(tag+'-installed', 'python3 -I -c '+shlex.quote(install), limit=900))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('boot')
    stage(parser.parse_args().boot)
