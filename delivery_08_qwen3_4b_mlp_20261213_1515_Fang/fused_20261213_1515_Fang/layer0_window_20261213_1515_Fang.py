"""Original plan 2.2 managed fused sample and model windows."""
import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
from capacity_window import CapacityWindow
from accelerator_release_gate_v2 import require_release
from idle_board_trial import RESTORE, check_loaded, check_removed
from isolated_idle_policy import CENTRAL, DEFAULT, KERNEL, LIBRARIES, MACHINE, digest, trusted_file
from mlp_base import check_topology
import mlp_kernel_gate


def need(ok, why):
    if not ok:
        raise ValueError(why)


def check_reviewed_prefix(gate, boot, raw, reviewed_sha):
    # Sample inspection and transfer occur before this process hashes its inputs.
    # Seed the existing gate with the exact reviewed bytes, then examine every
    # subsequent kernel line under the usual no-action policy.
    rolling = hashlib.sha256()
    end = 0
    for line in raw.splitlines(keepends=True):
        rolling.update(line.encode())
        end += len(line)
        if rolling.hexdigest() == reviewed_sha:
            break
    else:
        raise ValueError('reviewed kernel log no longer prefixes the current log')
    need(gate.observe_action(boot, raw[:end], reviewed_sha, 'none')['allowed'],
         'reviewed kernel baseline rejected')
    delta = gate.observe_action(boot, raw, reviewed_sha, 'none')
    need(delta['allowed'], 'new kernel diagnostics since review: '+str(delta.get('reason')))
    return dict(reviewed_sha256=reviewed_sha, current_sha256=hashlib.sha256(raw.encode()).hexdigest(),
                appended_lines=raw[end:].splitlines(), gate_reason=delta['reason'])


def prepare_fused(boot, raw, link, pins, app, layers, hybrid, formal, model_mode):
    bases = re.findall(r'cma: Reserved 1300 MiB at (0x[0-9a-fA-F]+) on node', raw)
    need(len(bases) == 1, 'CMA base unavailable')
    begin = int(bases[0], 16)
    meta = link['container_metadata']
    need(meta['pointer_argument_ids'] == [0,1,2,3,5,6] and len(meta['xrt_group_ids']) == 6,
         'unexpected fused pointer layout')
    profile = dict(link, boot_id=boot, cma_begin=begin, cma_end_exclusive=begin+(1300<<20),
                   argument_group_ids=dict(zip(map(str, meta['pointer_argument_ids']), meta['xrt_group_ids'])),
                   sample_sha256={Path(n).name:h for n,h in pins.items() if n.startswith('samples/')})
    with (BASE/'reviewed-profile.json').open('x') as f:
        json.dump(profile, f, indent=2)
    if hybrid:
        previous = json.loads((BASE/'layer0-numeric.json').read_bytes())
        need(previous['scope'] == 'BOARD_FUSED_LAYER0_MODEL' and previous['status'] == 'PASS'
             and previous['stats']['bit_mismatches'] == previous['stats']['nonfinite'] == 0
             and previous['stats']['elements'] > 0, 'verified layer-zero model result required')
    if formal:
        proof = json.loads((BASE/'hybrid-numeric.json').read_bytes())
        need(proof['scope'] == 'BOARD_FUSED_HYBRID32_MODEL' and proof['status'] == 'PASS',
             'verified 32-layer model required for web deployment')
    config = dict(layers=layers,
                  profile=dict(file='reviewed-profile.json', sha256=digest(BASE/'reviewed-profile.json')),
                  xclbin=dict(file=app+'.xclbin', sha256=pins[app+'.xclbin']),
                  sidecar=dict(file='sidecar-manifest.json', sha256=pins['sidecar-manifest.json']),
                  weights=dict(file='weights/fused_manifest.json', sha256=pins['weights/fused_manifest.json']))
    with (BASE/'host-config.json').open('x') as f:
        json.dump(config, f, indent=2)
    if model_mode:
        independent = json.loads((BASE/'independent-result.json').read_bytes())
        need(independent['status'] == 'PASS' and independent['scope'] == 'BOARD_FUSED_LAYER0_T1_T8' and
             independent['xclbin_sha256'] == link['xclbin_sha256'], 'independent layer-zero test required')
        from prepare_fused_deployment import prepare
        capture = None
        if not formal:
            capture = BASE/'validation-capture'
            capture.mkdir()
        prepare(BASE/'libqwen3_4b_fused.so', BASE/'host-config.json', BASE/'deployment.json', capture)


def run(boot, reviewed_log, mode='samples'):
    need(mode in ('samples', 'samples200', 'model', 'model200', 'hybrid32', 'hybrid200', 'web', 'offline', 'paired', 'linear', 'paired200'), 'unknown fused task')
    model_mode = mode not in ('samples','samples200')
    linear = mode == 'linear'
    timed = mode in ('paired', 'linear', 'paired200')
    formal = mode in ('web','offline') or timed
    hybrid = mode in ('hybrid32', 'hybrid200') or formal
    layers = [n for n in range(36) if n not in (6, 16, 34, 35)] if hybrid else [0]
    need(os.geteuid() == 0 and os.uname().release == KERNEL and digest('/etc/machine-id') == MACHINE,
         'wrong execution host')
    need(Path('/proc/sys/kernel/random/boot_id').read_text().strip() == boot and
         'cma=1300M' in Path('/proc/cmdline').read_text().split(), 'wrong cold boot')
    suffix = {'samples': 'l0', 'samples200':'l0-200', 'model': 'l0-model', 'model200':'l0-model-200', 'hybrid32': 'h32-model', 'hybrid200':'h32-model-200',
              'web': 'h32-web', 'offline':'h32-offline', 'paired': 'h32-pairs', 'paired200':'h32-pairs-200', 'linear': 'multi32'}[mode]
    expected_name = f'qwen4b-profile-{boot[:8]}-fused-{suffix}'
    if linear:
        expected_name = f'qwen4b-profile-{boot[:8]}-linear-multi32'
    if timed:
        index = json.loads((BASE/'round.json').read_bytes())['index']
        need(type(index) is int and 1 <= index <= 12, 'invalid paired round')
        expected_name += f'-p{index:02d}'
    need(BASE.name == expected_name, 'wrong fused window')
    pins = json.loads((BASE/'pins.json').read_bytes())
    trusted_file(BASE)
    for name, expected in pins.items():
        trusted_file(BASE/name)
        need(digest(BASE/name) == expected, 'staged input differs: '+name)
        if (timed or mode == 'hybrid200') and name.startswith(('weights/layer','inputs/layer')) and name.endswith('.bin'):
            # The preload copies the sidecar to resident BOs before the HTTP
            # timer. Keeping another clean copy from this hash pass consumes CMA.
            with (BASE/name).open('rb') as sidecar:
                os.posix_fadvise(sidecar.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    if mode=='offline':
        from offline_sessions import network_state
        policy = json.loads((BASE/'offline-policy.json').read_bytes())
        need(boot != policy['previous_boot'] and policy['machine_sha256']==MACHINE, 'offline boot did not change')
        network_state()
    for path, expected in LIBRARIES.items():
        need(digest(path) == expected, 'XRT library differs')
    for name, expected in RESTORE.items():
        need(digest(Path('/lib/firmware/xilinx')/DEFAULT/name) == expected, 'default firmware differs')
    link = json.loads((BASE/'link-result.json').read_bytes())
    fused_clock = 200 if mode in ('samples200', 'model200', 'hybrid200', 'paired200') else 150
    clock, source_xo, app = (
        (200, 'ca261cec82e730fe1822e0c09bea321d304af3d796c394a0cfaf7cd031f8136f', 'qwen3-4b-200')
        if linear else
        (fused_clock, 'f91f92b64736fa7c188c7966966e6480b36f096de9c0b50e8e5603c4748d6974',
         f'qwen3-4b-fused-{fused_clock}'))
    need(link['status'] == 'TIMING_AND_ROUTING_VERIFIED' and link['target_mhz'] == clock
         and link['routed']['timing_and_routing_met'] and link['source_xo_sha256'] == source_xo,
         'unreviewed implementation')
    if not linear:
        # Keep the action-scoped gate aligned with the actual CU symbol.
        mlp_kernel_gate.TEST_PROPERTIES = tuple(
            '/__symbols__/w4a8_mlp_1' if symbol == '/__symbols__/w4a8_linear_v1_1' else symbol
            for symbol in mlp_kernel_gate.TEST_PROPERTIES)
    binaries = (app+'.bit.bin', app+'.dtbo', 'shell.json')
    package = json.loads((BASE/'manifest.json').read_bytes())
    need(package['link_review_sha256'] == pins['link-result.json'] and
         package['files']['runtime/'+app+'.xclbin'] == pins[app+'.xclbin'] == link['xclbin_sha256'],
         'container/firmware mismatch')
    for name in binaries:
        need(package['files']['firmware/'+app+'/'+name] == pins[name], 'firmware mismatch')
    need(not (CENTRAL/'active').exists() and not Path('/sys/module/zocl').exists(), 'board occupied')
    need(subprocess.run(['pgrep', '-x', 'llama-server']).returncode == 1, 'model worker active')
    p = CapacityWindow(boot, BASE.name)
    need(not os.path.lexists(p.target) and not (CENTRAL/'history'/p.package).exists(), 'window already used')
    for name in binaries[:2]:
        need(not os.path.lexists(Path('/lib/firmware')/name), 'firmware name occupied')
    raw = subprocess.check_output(['dmesg', '--raw']).decode()
    review = check_reviewed_prefix(p.kernel_gate, boot, raw, reviewed_log)
    with (BASE/'preflight-review.json').open('x') as stream:
        json.dump(review, stream, indent=2)
    if linear:
        profile = json.loads((BASE/'inputs/profile.json').read_bytes())
        dep = json.loads((BASE/'inputs/deployment.json').read_bytes())
        need(profile['boot_id'] == boot and profile['status'] == 'BOARD_VERIFIED'
             and profile['xclbin_sha256'] == link['xclbin_sha256'], 'unverified linear board profile')
        need(dep['projections'] == [[i, op] for i in layers for op in ('gate', 'up', 'down')]
             and dep['fpga_required'] and not dep['trace_batches'], 'incorrect linear benchmark route')
    else:
        prepare_fused(boot, raw, link, pins, app, layers, hybrid, formal, model_mode)
    before = p.snapshot('initial')
    need(before['overlays'] == {DEFAULT+'_image_1':'applied'} and not before['device_holders'] and
         subprocess.getoutput('systemctl is-active gdm.service') == 'active', 'unexpected initial state')
    scope = 'QWEN3_4B_FUSED_MODEL' if model_mode else 'QWEN3_4B_FUSED_LAYER0'
    p.take(scope='QWEN3_4B_CONCISE_LINEAR_BENCHMARK' if linear else scope, compute=True)
    try:
        p.service('stop')
        p.no_users(module_loaded=False)
        p.target.mkdir(mode=0o755)
        for name in binaries:
            # Both directories are on the root volume. Repeated benchmark
            # windows can share the same immutable firmware bytes.
            if timed and BASE.stat().st_dev == p.target.stat().st_dev:
                os.link(BASE/name, p.target/name)
            else:
                shutil.copyfile(BASE/name, p.target/name)
            need(digest(p.target/name) == pins[name], 'firmware staging mismatch')
        p.remove(DEFAULT)
        check_removed(p.snapshot('default_removed'), False)
        p.command(['insmod', str(p.driver)], True)
        check_removed(p.snapshot('driver_unbound'), True)
        need(Path('/sys/module/zocl/srcversion').read_text().strip() == '15F2AC2306CB3CB7257CFCB',
             'unexpected ZOCL driver')
        p.command(['dfx-mgr-client', '-load', p.package], True)
        check_loaded(p.snapshot('fixture_loaded'), p.package)
        p.no_users(module_loaded=True)
        p.guard()
        device_lock = p.held_locks[-1]
        need(os.path.samefile(device_lock.fileno(), '/run/lock/patient-qwen-linear.lock'), 'wrong device lock')
        with (BASE/'outputs.jsonl').open('xb') as output, (BASE/'worker.stderr').open('xb') as errors:
            fcntl.flock(device_lock, fcntl.LOCK_UN)
            try:
                worker_name = {'web':'web_worker.py','offline':'web_worker.py',
                               'paired':'paired_worker.py','paired200':'paired_worker.py','linear':'paired_worker.py'}.get(mode, 'model_worker.py')
                command = ([sys.executable, '-I', str(BASE/worker_name)] if model_mode else
                           [BASE/'fused-samples-a53', BASE/'host-config.json', BASE/'samples'])
                worker = subprocess.run(command,
                                        stdout=output, stderr=errors)
            finally:
                fcntl.flock(device_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        p.guard()
        check_topology(p.snapshot('worker_exited'), p.package)
        scan, refs, allowed = p.observation()
        require_release(scan, refs, allowed, boot_id=boot)
        p.worker = SimpleNamespace(state='RELEASE_PRECHECK_PASSED')
        p.release_checked = True
        p.remove(p.package)
        check_removed(p.snapshot('fixture_removed'), True)
        p.no_users(module_loaded=True)
        p.command(['rmmod', 'zocl'], True)
        check_removed(p.snapshot('driver_removed'), False)
        p.command(['dfx-mgr-client', '-load', DEFAULT], True)
        end = p.snapshot('default_restored')
        need(end['overlays'] == before['overlays'] and end['vart_sha256'] == before['vart_sha256'],
             'default restore mismatch')
        p.service('start')
        need(subprocess.getoutput('systemctl is-active gdm.service') == 'active', 'GDM restore failed')
        p.finish()
    except Exception as error:
        if p.pl_mutation_started:
            p.park(repr(error))
        if p.gdm_isolated:
            p.service('start')
        p.finish()
        raise
    if timed:
        result = dict(status='PAIRED_REQUESTS_COMPLETE' if worker.returncode == 0 else 'FAIL',
                      scope='BOARD_3_A2_LINEAR32' if linear else 'BOARD_3_A2_CPU_HYBRID32', worker_exit=worker.returncode, boot_id=boot,
                      default_restored=True, lease_released=True, extra_cpu_rounds=0)
        with (BASE/'result.json').open('x') as f:
            json.dump(result, f, indent=2)
        return worker.returncode
    if mode in ('web','offline'):
        web = BASE/'web-progress.json'
        report = json.loads(web.read_bytes()) if web.exists() else None
        success = 'OFFLINE_SESSIONS_COMPLETE' if mode=='offline' else 'WEB_TURN_COMPLETE'
        scope = 'BOARD_3_A3_HYBRID32_OFFLINE' if mode=='offline' else 'BOARD_3_A1_HYBRID32_WEB'
        result = dict(status=success if worker.returncode == 0 else 'FAIL',
                      scope=scope, worker_exit=worker.returncode, boot_id=boot,
                      web=report, default_restored=True, lease_released=True, extra_cpu_rounds=0)
        with (BASE/'result.json').open('x') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        return worker.returncode
    if model_mode:
        model_result = json.loads((BASE/'model-response.json').read_bytes()) if (BASE/'model-response.json').is_file() else None
        result = dict(status='INFERENCE_COMPLETE_NUMERIC_CHECK_PENDING' if worker.returncode == 0 else 'FAIL',
                      scope='BOARD_FUSED_HYBRID32_MODEL' if hybrid else 'BOARD_FUSED_LAYER0_MODEL',
                      worker_exit=worker.returncode,boot_id=boot,
                      xclbin_sha256=link['xclbin_sha256'],model_result=model_result,
                      default_restored=True,lease_released=True,extra_cpu_rounds=0)
        with (BASE/'result.json').open('x') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        return worker.returncode
    rows = [json.loads(s) for s in (BASE/'outputs.jsonl').read_text().splitlines()]
    passed = worker.returncode == 0 and len(rows) == 2 and all(
        r['tokens'] == t and r['status'] == 'OK' and r['bit_exact_elements'] == t*2560
        for r,t in zip(rows, (1,8)))
    result = dict(status='PASS' if passed else 'FAIL', scope='BOARD_FUSED_LAYER0_T1_T8',
                  worker_exit=worker.returncode, boot_id=boot, xclbin_sha256=link['xclbin_sha256'],
                  results=rows, target_mhz=clock, default_restored=True, lease_released=True,
                  model_inference=False, extra_cpu_rounds=0)
    with (BASE/'result.json').open('x') as f:
        json.dump(result, f, indent=2)
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(run(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv)>3 else 'samples'))
