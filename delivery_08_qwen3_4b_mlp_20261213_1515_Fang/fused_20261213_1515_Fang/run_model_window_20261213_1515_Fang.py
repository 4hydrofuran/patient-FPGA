"""Launch a staged FPGA model window and collect its completed board evidence."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import shlex
import subprocess
import sys
import time
import uuid

from compare_model_capture import compare
from stage_hybrid import BASE, FUSION, sudo

SUPPORT = BASE.parents[2] / 'release/a12_logging_board_20261101_v1/logging-service/ordinary/bundle/control/support'
sys.path.insert(0, str(SUPPORT))
from kernel_log_gate import diagnostics


def reviewed_log(path, boot):
    if path.suffix != '.jsonl':
        return path.read_bytes().decode()
    events = [json.loads(line) for line in path.read_bytes().splitlines()]
    gates = [e for e in events if e['event'] == 'KERNEL_LOG_GATE']
    if not gates or gates[-1]['phase'] != 'after_gdm_start':
        raise ValueError('previous managed window lacks final log review')
    for gate in gates:
        if (gate['boot_id'] != boot or not gate['allowed'] or gate.get('rejected_diagnostics')
                or hashlib.sha256(gate['raw_log'].encode()).hexdigest() != gate['current_sha256']):
            raise ValueError('invalid previous kernel log review')
    return gates[-1]['raw_log']


def run(boot, mode, baseline, index=None):
    if str(uuid.UUID(boot)) != boot:
        raise ValueError('invalid boot ID')
    suffix = {'hybrid32': 'fused-h32-model', 'web': 'fused-h32-web', 'paired':'fused-h32-pairs',
              'linear':'linear-multi32', 'capacity':'200-r1','samples200':'fused-l0-200',
              'model200':'fused-l0-model-200', 'hybrid200':'fused-h32-model-200',
              'paired200':'fused-h32-pairs-200'}[mode]
    tag = f'qwen4b-profile-{boot[:8]}-{suffix}'
    timed = mode in ('paired','linear','paired200')
    if timed:
        if type(index) is not int or not 1 <= index <= 12:
            raise ValueError('specify one frozen request, 1 through 12')
        tag += f'-p{index:02d}'
    root = '/var/lib/' + tag
    directory = FUSION / ('board-' + mode + '-' + boot[:8])
    if timed:
        directory = directory / f'p{index:02d}'
    directory.mkdir(parents=True, exist_ok=True)
    receipt = directory/'launch.json'
    if not receipt.exists():
        raw = sudo(tag+'-preflight-kernel', 'dmesg --raw')
        old = reviewed_log(baseline, boot)
        if not raw.startswith(old) or diagnostics(raw[len(old):]):
            raise ValueError('kernel diagnostics changed since the reviewed boot log')
        digest = hashlib.sha256(raw.encode()).hexdigest()
        (directory/'preflight-dmesg.log').write_bytes(raw.encode())
        worker = f'{root}/layer0_window.py {boot} {digest} {mode}'
        if mode == 'capacity':
            worker = f'{root}/profile_window.py {boot} {digest} 36'
        command = (f'systemd-run --unit={tag} --property=WorkingDirectory={root} '
                   f'/usr/bin/python3 -I {worker}')
        sudo(tag+'-launch', command)
        receipt.write_bytes((BASE/(tag+'-launch.json')).read_bytes())
    check = f'if test -f {root}/result.json; then echo RESULT; else systemctl is-active {tag} || :; fi'
    attempts = 240 if timed else 220
    for i in range(attempts):
        try:
            state = sudo(tag+'-status', check, limit=90).strip()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if i == attempts-1:
                raise
            time.sleep(20)
            continue
        if state == 'RESULT':
            break
        if state != 'active':
            raise RuntimeError('unit ended without result. Inspect its journal and lease: '+tag)
        time.sleep(60 if timed else 20)
    else:
        raise TimeoutError('inspect the running service: '+tag)
    names = ['result.json','outputs.jsonl','lifecycle.jsonl','worker.stderr','preflight-review.json',
             'reviewed-profile.json','host-config.json','deployment.json']
    if timed:
        roles = ('linear',) if mode == 'linear' else (('hybrid',) if mode == 'paired200' else ('cpu','hybrid'))
        names += [f'pairs/{index:02d}-{role}/observation.json' for role in roles]
        names += ['round.json','generation.json']
    elif mode == 'capacity':
        names += ['buffers.jsonl']
    elif mode == 'web':
        names += ['web-progress.json','web-report.json','web-history.html','server-exit.json','server.log','gateway.log']
    elif mode != 'samples200':
        names += ['model-response.json','model.stderr']
        names += ['validation-capture/' + n for n in ('tile.json','input.int8.bin','input_scales.fp32.bin','output.fp32.bin')]
    code = f"""import base64,hashlib,json
from pathlib import Path
root=Path({root!r})
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()=={boot!r}
result={{}}
for name in {names!r}:
 p=root/name
 if p.is_file():
  raw=p.read_bytes()
  result[name]=[hashlib.sha256(raw).hexdigest(),base64.b64encode(raw).decode()]
print(json.dumps(result))"""
    files = json.loads(sudo(tag+'-collected', 'python3 -I -c '+shlex.quote(code), limit=180))
    for name, (digest, encoded) in files.items():
        data = base64.b64decode(encoded, validate=True)
        dest = directory/name
        if name not in names or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError('invalid evidence file: '+name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and dest.read_bytes() != data:
            raise ValueError('previous evidence differs: '+name)
        dest.write_bytes(data)
    result = json.loads((directory/'result.json').read_bytes())
    print(result.get('status', result['worker_exit']), flush=True)
    if result['worker_exit'] != 0:
        print((directory/'worker.stderr').read_text()[-1500:])
        return 1
    if mode == 'web':
        return 0 if result['status'] == 'WEB_TURN_COMPLETE' else 1
    if mode in ('paired', 'paired200'):
        return 0 if result['status'] == 'PAIRED_REQUESTS_COMPLETE' else 1
    if mode in ('capacity','linear'):
        return 0 if result['default_restored'] and result['lease_released'] else 1
    if mode=='samples200':
        return 0 if (result['status']=='PASS' and result['target_mhz']==200 and
                     result['default_restored'] and result['lease_released']) else 1
    return compare(directory, FUSION, target_mhz=200 if mode in ('model200', 'hybrid200') else 150)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('boot')
    parser.add_argument('mode', choices=['hybrid32','web','paired','linear','capacity','samples200','model200','hybrid200','paired200'])
    parser.add_argument('reviewed_boot_log', type=Path)
    parser.add_argument('--index', type=int)
    args = parser.parse_args()
    raise SystemExit(run(args.boot, args.mode, args.reviewed_boot_log,args.index))
