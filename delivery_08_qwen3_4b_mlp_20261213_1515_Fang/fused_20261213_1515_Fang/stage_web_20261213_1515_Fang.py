"""Stage the text gateway worker alongside the validated hybrid runtime."""
import argparse
import json
from pathlib import Path
import shlex
import shutil
import tempfile
import uuid

from stage_hybrid import BASE, FUSION, ROOT, call, host, opts, sha, sudo


def stage(boot, paired=False):
    if str(uuid.UUID(boot)) != boot:
        raise ValueError('invalid boot ID')
    prefix = f'qwen4b-profile-{boot[:8]}-fused-h32'
    tag = prefix+('-pairs' if paired else '-web')
    candidate = FUSION/(prefix+'-model-inputs')
    proof_dir = FUSION/('board-hybrid32-'+boot[:8])
    proof_file = proof_dir/'numeric-comparison.json'
    proof = json.loads(proof_file.read_bytes())
    if (proof['status'] != 'PASS' or proof['boot_id'] != boot
            or proof['scope'] != 'BOARD_FUSED_HYBRID32_MODEL'
            or proof['sha256']['result.json'] != sha(proof_dir/'result.json')):
        raise ValueError('completed hybrid numeric check required')
    remote = '/home/ubuntu/kv260-qwen3-4b/'+tag+'-inputs'
    pins = json.loads((candidate/'pins.json').read_bytes())
    new = {'layer0_window.py': Path(__file__).with_name('layer0_window.py'),
           'web_worker.py': Path(__file__).with_name('web_worker.py'),
           'start-production.sh': ROOT/'runtime/qwen3_4b/start-production.sh',
           'hybrid-numeric.json': proof_file}
    if paired:
        del new['web_worker.py']
        del new['start-production.sh']
        new['paired_worker.py'] = Path(__file__).with_name('paired_worker.py')
        new['paired-requests.json'] = BASE/'paired-requests.json'
        linear_runtime = FUSION/'linear-concise-runtime'
        if json.loads((linear_runtime/'payload-check.json').read_bytes())['exit_code'] != 0:
            raise ValueError('matched linear payload validation required')
        new['llama-server'] = linear_runtime/'llama-server-a53'
        for name in ('worker_observation.py', 'replay_one.py'):
            new[name] = ROOT/'bench/qwen3_4b'/name
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp)/'inputs'
        local.mkdir()
        for name, path in new.items():
            shutil.copyfile(path, local/name)
            pins[name] = sha(local/name)
        (local/'pins.json').write_text(json.dumps(pins,indent=2)+'\n', encoding='utf-8')
        pin_sha = sha(local/'pins.json')
        call(tag+'-upload',['scp',*opts,'-r',str(local),host+':'+remote],limit=120)
    code = f"""import os,hashlib,json,shutil
from pathlib import Path
def sha(p):
 h=hashlib.sha256()
 with p.open('rb') as f:
  for block in iter(lambda:f.read(4<<20),b''):h.update(block)
 return h.hexdigest()
prior=Path('/var/lib/{prefix}-model')
inputs=Path({remote!r})
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()=={boot!r}
assert not Path('/var/lock/kv260-a1/active').exists() and not Path('/sys/module/zocl').exists()
assert sha(prior/'result.json')=={proof['sha256']['result.json']!r}
assert sha(inputs/'pins.json')=={pin_sha!r}
os.umask(0o077)
dest=Path('/var/lib/{tag}')
assert not dest.exists()
staged=dest.with_suffix('.installing')
staged.mkdir()
for name,digest in json.loads((inputs/'pins.json').read_bytes()).items():
 p=staged/name
 p.parent.mkdir(parents=True,exist_ok=True)
 if name in {list(new)!r}:
  shutil.copyfile(inputs/name,p)
 else:
  source=prior/name
  assert source.resolve()==source and source.stat().st_uid==0
  os.link(source,p)
 assert sha(p)==digest
shutil.copyfile(inputs/'pins.json',staged/'pins.json')
assert sha(staged/'pins.json')=={pin_sha!r}
if {paired!r}:
 (staged/'llama-server').chmod(0o700)
staged.rename(dest)
print('Installed hybrid web window',dest)"""
    print(sudo(tag+'-installed','python3 -I -c '+shlex.quote(code),limit=600))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('boot')
    parser.add_argument('--paired', action='store_true')
    args = parser.parse_args()
    stage(args.boot, args.paired)
