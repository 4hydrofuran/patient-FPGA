"""Collect the disconnected four-session run with temperature, OOM and CU evidence."""
import json
from pathlib import Path
import threading
import time

from offline_sessions import network_state, replay, save
from paired_worker import cu_usage
from quality_batch import SETTINGS
from stability_sample import sample_stream
from worker_observation import digest, file_id, identity, listener, start_ticks


def run_offline(base, web, model_pid, model_port, gateway_pid, web_port):
    dest = base/'offline'
    dest.mkdir(mode=0o700)
    policy = json.loads((base/'offline-policy.json').read_bytes())
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    if boot == policy['previous_boot'] or digest(Path('/etc/machine-id')) != policy['machine_sha256']:
        raise ValueError('offline trial requires the same board after a new boot')
    fixture = base/'offline-requests.json'
    if digest(fixture) != policy['requests_sha256']:
        raise ValueError('changed offline questions')
    gateway = Path('/proc')/str(gateway_pid)
    worker = identity(model_pid, model_port)
    model = json.loads((base/'model.json').read_bytes())
    node = digest(gateway/'exe')
    gateway_id = start_ticks(gateway), listener(gateway, web_port)
    if (node != policy['node_sha256'] or digest(web/'d11_20261126_0235_Fang/text_gateway.mjs') != policy['gateway_sha256']
            or worker['executable_sha256'] != policy['server_sha256'] or worker['settings'] != SETTINGS
            or model['sha256'] != policy['model_sha256'] or worker['model_file'] != file_id(Path(model['file']))
            or worker['trace_jobs'] or worker['deployment']['trace_batches']
            or worker['deployment']['sha256'] != digest(base/'deployment.json')):
        raise ValueError('offline service identity differs')
    ready, stop = threading.Event(), threading.Event()
    failures = []
    def monitor():
        try:
            with (dest/'thermal.jsonl').open('x') as stream:
                sample_stream(None, 30, stream, stop, ready, lambda:{'network':network_state()}, include_memory=False)
        except Exception as exc:
            failures.append(str(exc))
            ready.set()
    thread = threading.Thread(target=monitor)
    thread.start()
    count = None
    def before_turn():
        nonlocal count
        if failures or not thread.is_alive():
            raise RuntimeError('offline monitoring stopped: '+str(failures))
        network_state()
        count = cu_usage('hybrid')
    def after_turn(directory, turn, record):
        current = cu_usage('hybrid')
        delta = current['count'] - count['count']
        if (delta <= 0 or current['address'] != count['address'] or worker != identity(model_pid, model_port)
                or gateway_id != (start_ticks(gateway), listener(gateway, web_port))):
            raise ValueError('missing FPGA activity or changed offline worker')
        save(directory/f'hardware-{turn:02d}.json',dict(cu=current['cu'],calls=delta,network=network_state()))
    try:
        if not ready.wait(30) or failures:
            raise RuntimeError('offline monitor unavailable: '+str(failures))
        start = time.monotonic_ns()
        sessions = replay(web_port, json.loads(fixture.read_bytes()), dest, after_turn, before_turn)
        end = time.monotonic_ns()
    finally:
        stop.set()
        thread.join(timeout=40)
    if failures or thread.is_alive():
        raise RuntimeError('offline monitor did not finish normally: '+str(failures))
    first,*samples,last = [json.loads(s) for s in (dest/'thermal.jsonl').read_bytes().splitlines()]
    if (len(sessions)!=4 or first['boot_id']!=boot or last['boot_id']!=boot
            or len(samples)!=last['samples'] or len(samples)<2
            or not samples[0]['monotonic_ns']<=start<=end<=samples[-1]['monotonic_ns']
            or samples[0]['oom_kill_total']!=samples[-1]['oom_kill_total']):
        raise ValueError('offline monitoring interval or OOM count differs')
    peaks={name:max(s['temp_millidegrees'][name] for s in samples) for name in samples[0]['temp_millidegrees']}
    result=dict(status='TWELVE_TURNS_SAVED_AND_REVIEWED',boot_id=boot,previous_boot=policy['previous_boot'],
                sessions=sessions,completed_turns=12,network_end=network_state(),peak_millidegrees=peaks,
                oom_kills=0,thermal_limits_review='PENDING',memory_sampling=False)
    save(dest/'run.json',result)
    return result
