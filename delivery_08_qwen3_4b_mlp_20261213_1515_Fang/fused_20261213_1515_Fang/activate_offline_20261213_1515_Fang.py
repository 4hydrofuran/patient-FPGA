"""Start the staged trial from the serial console after the disconnected cold boot."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT))
from offline_sessions import network_state
from worker_observation import digest


def activate(reviewed_sha, pins_sha):
    if os.geteuid()!=0 or os.uname().release!='6.8.12-a10irq2':
        raise ValueError('root and the reviewed KV260 kernel are required')
    os.umask(0o077)
    def trust(path):
        if path.is_symlink() or path.resolve()!=path or path.stat().st_uid or path.stat().st_mode & 0o022:
            raise ValueError('unexpected ownership or writable path: '+str(path))
    trust(ROOT)
    offline_pins = ROOT/'offline-pins.json'
    trust(offline_pins)
    assert digest(offline_pins)==pins_sha
    incoming=json.loads(offline_pins.read_bytes())
    for n,h in incoming.items():
        assert Path(n).name==n
        trust(ROOT/n)
        assert digest(ROOT/n)==h
    policy=json.loads((ROOT/'offline-policy.json').read_bytes())
    boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    prior=policy['previous_boot'][:8]
    assert boot!=policy['previous_boot'] and digest(Path('/etc/machine-id'))==policy['machine_sha256']
    assert 'cma=1300M' in Path('/proc/cmdline').read_text().split()
    network_state()
    assert not Path('/var/lock/kv260-a1/active').exists() and not Path('/sys/module/zocl').exists()
    web=Path('/var/lib/qwen4b-text-web-v3')
    assert digest(web/'manifest.json')==policy['web_manifest_sha256']
    for n,h in json.loads((web/'manifest.json').read_bytes()).items():
        assert digest(web/n)==h
    source=Path('/var/lib/qwen4b-profile-'+prior+'-fused-h32-pairs')
    web_boot=policy.get('web_boot',policy['previous_boot'])
    proof=source.with_name('qwen4b-profile-'+web_boot[:8]+'-fused-h32-web')/'result.json'
    assert digest(proof)==policy['web_result_sha256']
    trust(source)
    trust(source/'pins.json')
    original=json.loads((source/'pins.json').read_bytes())
    assert original['llama-server']==policy['server_sha256']
    tag=f'qwen4b-profile-{boot[:8]}-fused-h32-offline'
    dest=source.with_name(tag)
    tmp=dest.with_suffix('.installing')
    # An existing directory can be inspected after a failed or interrupted run.
    assert not os.path.lexists(dest)
    tmp.mkdir()
    pins=dict(original,**incoming)
    for n,h in pins.items():
        p=(ROOT if n in incoming else source)/n
        trust(p)
        assert digest(p)==h
        target=tmp/n
        target.parent.mkdir(exist_ok=True,parents=True)
        os.link(p,target)
    (tmp/'pins.json').write_text(json.dumps(pins,indent=2))
    # The manager verifies the exact reviewed prefix and checks appended messages.
    baseline=subprocess.check_output(['dmesg','--raw'])
    rolling=hashlib.sha256()
    for line in baseline.splitlines(keepends=True):
        rolling.update(line)
        if rolling.hexdigest()==reviewed_sha:
            break
    else:
        raise ValueError('serial-reviewed boot log does not match the running board')
    tmp.rename(dest)
    subprocess.run(['systemd-run','--unit='+tag,'--property=WorkingDirectory='+str(dest),
                    '/usr/bin/python3','-I',dest/'layer0_window.py',boot,reviewed_sha,'offline'],check=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reviewed_dmesg_sha256')
    parser.add_argument('offline_pins_sha256')
    args=parser.parse_args()
    activate(args.reviewed_dmesg_sha256,args.offline_pins_sha256)
