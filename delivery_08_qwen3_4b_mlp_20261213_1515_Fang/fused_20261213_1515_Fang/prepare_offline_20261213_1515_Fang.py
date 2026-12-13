"""Prepare the four-session offline driver using the reviewed web and model inputs."""
import argparse
import hashlib
import json
from pathlib import Path
import shlex
import uuid
import zipfile

from stage_hybrid import BASE, FUSION, ROOT, call, host, opts, sha, sudo


def prepare(boot, web_boot=None):
    web_boot = web_boot or boot
    for value in (boot, web_boot):
        if str(uuid.UUID(value)) != value:
            raise ValueError('invalid source boot')
    web_result = FUSION/('board-web-'+web_boot[:8])/'result.json'
    proof = json.loads(web_result.read_bytes())
    assert proof['boot_id']==web_boot and proof['status']=='WEB_TURN_COMPLETE' and proof['lease_released']
    web_manifest = BASE/'text-web-v3/manifest.json'
    web_delivery = json.loads((BASE/'text-web-v3-delivery.json').read_bytes())
    assert sha(web_manifest)==web_delivery['manifest_sha256']
    web = json.loads(web_manifest.read_bytes())
    files = {p.name:p.read_bytes() for p in
             [Path(__file__).with_name(name+'.py') for name in
              ('web_worker','offline_replay','paired_worker','layer0_window','activate_offline')]}
    for name in ('offline_sessions','quality_batch','stability_sample','worker_observation','replay_one',
                 'expected_linear_calls','verify_linear_batches'):
        path = ROOT/'bench/qwen3_4b'/(name+'.py')
        files[path.name] = path.read_bytes()
    files['offline-requests.json'] = (BASE/'cpu-quality/requests.json').read_bytes()
    files['start-production.sh'] = (ROOT/'runtime/qwen3_4b/start-production.sh').read_bytes()
    def digest(raw):
        return hashlib.sha256(raw).hexdigest()
    requests_sha=digest(files['offline-requests.json'])
    assert requests_sha=='2b54e3c2c8aec5471e5ad9948064ee4e7c22645883420d8e7ec0f5b1dc2c15fc'
    policy=dict(previous_boot=boot, web_boot=web_boot, machine_sha256='ea4ea714200e50181c4375b385b1e3c4a0f6d199ccb60182d62f86bcf47b64ec',
                node_sha256=web['runtime/node'], gateway_sha256=web['d11_20261126_0235_Fang/text_gateway.mjs'],
                web_manifest_sha256=sha(web_manifest), requests_sha256=requests_sha, web_result_sha256=sha(web_result),
                model_sha256=proof['web']['gguf_sha256'],server_sha256=sha(FUSION/'linear-concise-runtime/llama-server-a53'))
    files['offline-policy.json']=json.dumps(policy,indent=2).encode()
    files['offline-pins.json']=json.dumps({n:digest(v) for n,v in files.items()},indent=2).encode()
    out=FUSION/('offline-driver-'+boot[:8]+'.zip')
    with zipfile.ZipFile(out,'x',zipfile.ZIP_DEFLATED) as archive:
        for n,v in files.items():
            archive.writestr(n,v)
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None and all(archive.read(n)==v for n,v in files.items())
    (out.with_suffix('.json')).write_text(json.dumps(dict(archive=out.name,sha256=sha(out),policy=policy,
                    offline_pins_sha256=digest(files['offline-pins.json']),board='NOT_TESTED'),indent=2)+'\n')
    print(out)


def install(boot):
    if str(uuid.UUID(boot)) != boot:
        raise ValueError('invalid source boot')
    archive = FUSION/('offline-driver-'+boot[:8]+'.zip')
    receipt = json.loads(archive.with_suffix('.json').read_bytes())
    assert sha(archive)==receipt['sha256'] and receipt['policy']['previous_boot']==boot
    tag='qwen4b-offline-driver-'+boot[:8]
    remote='/home/ubuntu/kv260-qwen3-4b/'+tag+'-'+receipt['sha256'][:12]+'.zip'
    command=f"""from pathlib import Path
import hashlib,json,os,zipfile
def sha(raw):return hashlib.sha256(raw).hexdigest()
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()=={boot!r}
assert sha(Path('/etc/machine-id').read_bytes())=={receipt['policy']['machine_sha256']!r}
assert not Path('/var/lock/kv260-a1/active').exists() and not Path('/sys/module/zocl').exists()
p=Path({remote!r})
assert sha(p.read_bytes())=={receipt['sha256']!r}
dest=Path('/var/lib/{tag}')
os.umask(0o077)
assert not dest.exists()
tmp=dest.with_suffix('.installing')
tmp.mkdir()
with zipfile.ZipFile(p) as z:
 raw=z.read('offline-pins.json')
 assert sha(raw)=={receipt['offline_pins_sha256']!r}
 pins=json.loads(raw)
 assert len(z.namelist())==len(pins)+1 and set(z.namelist())==set(pins)|{{'offline-pins.json'}}
 for n,h in pins.items():
  data=z.read(n)
  assert Path(n).name==n and sha(data)==h
  (tmp/n).write_bytes(data)
 (tmp/'offline-pins.json').write_bytes(raw)
tmp.rename(dest)
print(dest)"""
    call(tag+'-upload',['scp',*opts,str(archive),host+':'+remote],limit=120)
    print(sudo(tag+'-installed','python3 -I -c '+shlex.quote(command),limit=120))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source_boot')
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument('--install',action='store_true')
    mode.add_argument('--web-boot',help='boot that produced the completed web turn')
    args=parser.parse_args()
    if args.install:
        install(args.source_boot)
    else:
        prepare(args.source_boot,args.web_boot)
