"""Run one same-board CPU and hybrid observation for each frozen request."""
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
import urllib.request

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
from replay_one import measure
from worker_observation import digest, file_id, identity


def cu_usage(role):
    expected = {'hybrid':'w4a8_mlp:w4a8_mlp_1','linear':'w4a8_linear_v1:w4a8_linear_v1_1'}
    if role not in expected:
        return None
    path, = Path('/sys/class/drm').glob('renderD*/device/kds_custat_raw')
    row, = path.read_text().strip().splitlines()
    slot, cu, name, addr, state, count = row.split(',')
    if int(slot) != 0 or int(cu) != 0 or name != expected[role]:
        raise ValueError('unexpected XRT compute unit: '+row)
    return dict(cu=name, address=addr, state=state, count=int(count), raw=row)


def observe(role, request, index, model, model_file, boot):
    label = f'{index:02d}-{role}'
    output = BASE/'pairs'/label
    output.mkdir()
    wire = request['body'].encode('utf-8')
    if hashlib.sha256(wire).hexdigest() != request['sha256']:
        raise ValueError('frozen request hash mismatch')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    command = [str(BASE/'llama-server'), '-m', model['file'], '--host', '127.0.0.1',
               '--port', str(port), '--offline', '--reasoning', 'off', '-ngl', '0',
               '-t', '4', '-tb', '4', '-np', '1', '-c', '2048', '-b', '128',
               '-ub', '32', '--no-warmup', '--no-repack', '--log-disable', '--alias', 'd11-local']
    env = os.environ.copy()
    env.pop('QWEN3_4B_TRACE_JOBS', None)
    env.pop('QWEN3_4B_DEPLOYMENT', None)
    if role != 'cpu':
        config_path = BASE/'inputs/deployment.json' if role == 'linear' else BASE/'deployment.json'
        env['QWEN3_4B_DEPLOYMENT'] = str(config_path)
    receipt = dict(role=role, case=request['case'], question_id=request['question_id'],
                   turn=request['turn'], request_sha256=request['sha256'], boot_id=boot,
                   model_sha256=model['sha256'], memory_sampling=False, command=command)
    with (output/'stderr').open('xb') as log:
        process = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=log)
        try:
            deadline = time.monotonic()+1200
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=5) as r:
                        if r.status == 200:
                            break
                except OSError:
                    pass
                time.sleep(1)
            else:
                raise RuntimeError('model did not become ready')
            before = identity(process.pid, port)
            if before['model_file'] != model_file or before['trace_jobs']:
                raise ValueError('wrong mapped model or enabled job tracing')
            cfg = before['deployment']
            if role == 'cpu' and cfg is not None:
                raise ValueError('CPU control selected a hardware route')
            if role == 'hybrid' and (not cfg or cfg['fused_layers'] !=
                                     [n for n in range(36) if n not in (6, 16, 34, 35)]):
                raise ValueError('hybrid route differs')
            if role == 'linear' and (not cfg or cfg['selected_projections'] != 96):
                raise ValueError('linear route differs')
            receipt['worker'] = before
            # Use only the existing streaming timer. Startup and identity checks
            # sit outside its interval and no memory sampler runs.
            count_before = cu_usage(role)
            measure(port, wire, receipt)
            if count_before is not None:
                count_after = cu_usage(role)
                calls = count_after['count'] - count_before['count']
                if calls <= 0 or count_after['address'] != count_before['address']:
                    raise RuntimeError('missing request-scoped XRT CU activity')
                receipt['xrt_cu'] = dict(before=count_before, after=count_after, usage_delta=calls)
            if identity(process.pid, port) != before:
                raise RuntimeError('worker identity changed during inference')
            receipt['worker_rechecked'] = True
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
            receipt['server_exit'] = process.wait(timeout=120)
            (output/'observation.json').write_text(json.dumps(receipt, ensure_ascii=False,indent=2)+'\n')
    if receipt['server_exit'] not in (0, 130, -signal.SIGINT):
        raise RuntimeError('model shutdown failed')


def main():
    lease = json.loads(Path('/var/lock/kv260-a1/active/lease.json').read_bytes())
    linear = lease['scope']=='QWEN3_4B_CONCISE_LINEAR_BENCHMARK'
    assert lease['owner']=='A' and (linear or lease['scope']=='QWEN3_4B_FUSED_MODEL')
    assert lease['compute_authorized'] and lease['pid']==os.getppid() and lease['window']==BASE.name
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    cfg = json.loads((BASE/('inputs/deployment.json' if linear else 'deployment.json')).read_bytes())
    assert 'validation_capture' not in cfg and not cfg.get('trace_batches') and cfg['fpga_required']
    model = json.loads((BASE/'model.json').read_bytes())
    path = Path(model['file'])
    pinned = file_id(path)
    assert digest(path) == model['sha256'] == cfg['model_sha256'] and file_id(path) == pinned
    fixture = json.loads((BASE/'paired-requests.json').read_bytes())
    rows = fixture['requests']
    assert len(rows)==12 and len({r['case'] for r in rows})==2 and len({r['sha256'] for r in rows})==12
    assert fixture['threads']==4 and fixture['context']==2048
    (BASE/'pairs').mkdir()
    index = json.loads((BASE/'round.json').read_bytes())['index']
    assert type(index) is int and 1 <= index <= len(rows)
    roles = ('linear',) if linear else (('hybrid',) if '-pairs-200-' in BASE.name else (('cpu','hybrid') if index%2 else ('hybrid','cpu')))
    for role in roles:
        observe(role, rows[index-1], index, model, pinned, boot)
    print(json.dumps(dict(round=index, roles=roles, extra_cpu_rounds=0)))


if __name__ == '__main__':
    main()
