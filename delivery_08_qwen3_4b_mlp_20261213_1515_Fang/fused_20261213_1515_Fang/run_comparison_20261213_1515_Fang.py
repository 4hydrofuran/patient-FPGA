"""Run the fixed 12-request crossover, resuming only completed board windows."""
import argparse
import csv
import hashlib
import json
import statistics
import uuid
import subprocess
import sys

from run_model_window import run
from stage_comparison import stage_linear, stage_round, reuse_paired_template
from stage_hybrid import BASE, FUSION
from stage_web import stage

FIXTURE_SHA256 = '22bc14486e81971562dcfbc92f038506345f65c3314c65844f769461ed53207e'
MODEL_SHA256 = 'd66732cdc9282138c1d4f1560468459576ef7b554b4f2127e6f329e4e0ed0327'


def installed(label):
    path = BASE/(label+'.json')
    if not path.exists():
        return False
    if json.loads(path.read_bytes())['exit_code'] != 0:
        raise RuntimeError('inspect previous installation failure: '+str(path))
    return True


def receipt(directory, boot):
    path = directory/'result.json'
    if not path.is_file():
        return None
    result = json.loads(path.read_bytes())
    if (result['boot_id'] != boot or result['worker_exit'] != 0
            or not result['default_restored'] or not result['lease_released']):
        raise RuntimeError('inspect unsuccessful board window: '+str(path))
    return result


def execute(mode, directory, boot, previous, index=None):
    if not receipt(directory, boot):
        if run(boot, mode, previous/'lifecycle.jsonl', index) != 0 or not receipt(directory,boot):
            raise RuntimeError('board window failed: '+str(directory))
    return directory


def save_summary(dest, observations, total):
    fields = ['index','boot_id','case','question_id','turn','role','request_sha256','model_sha256','end_to_end_s',
              'ttft_s','prompt_tokens','completion_tokens','prefill_s','decode_s',
              'prefill_tok_s','decode_tok_s','xrt_cu_usage_delta']
    temp = dest/'observations.tmp'
    with temp.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(observations)
    temp.replace(dest/'observations.csv')
    complete = []
    for i in range(1, total+1):
        rows = {r['role']:r for r in observations if r['index']==i}
        if set(rows) == {'cpu','hybrid','linear'}:
            complete.append({role:rows[role]['end_to_end_s'] for role in rows})
    ratios = {}
    for role in ('hybrid','linear'):
        if complete:
            ratios[role] = dict(aggregate_cpu_over_candidate=sum(r['cpu'] for r in complete) /
                                sum(r[role] for r in complete),
                                median_paired_speedup=statistics.median(r['cpu']/r[role] for r in complete),
                                faster_requests=sum(r[role]<r['cpu'] for r in complete))
    data = dict(completed_requests=len(observations),complete_triplets=len(complete),planned_triplets=total,
                cpu_requests=sum(r['role']=='cpu' for r in observations),extra_cpu_rounds=0,
                ratios_for_completed_triplets=ratios,quality='AWAITING_RUBRIC_REVIEW')
    temp = dest/'progress.tmp'
    temp.write_text(json.dumps(data,indent=2)+'\n')
    temp.replace(dest/'progress.json')


def main(boot, previous_boot=None, boot_log=None, additional_boot=None):
    for value in (boot, previous_boot or boot, additional_boot or boot):
        assert str(uuid.UUID(value))==value
    proof_boot = previous_boot or boot
    short = boot[:8]
    web = FUSION/('board-web-'+proof_boot[:8])
    if not receipt(web,proof_boot) or json.loads((web/'result.json').read_bytes())['status']!='WEB_TURN_COMPLETE':
        raise ValueError('complete the web model turn before starting the formal comparison')
    tag = 'qwen4b-profile-'+short
    cap = FUSION/('board-capacity-'+short)
    if not installed(tag+'-200-r1-installed'):
        subprocess.run([sys.executable,str(BASE/'stage_current_profile.py'),boot,'-200-r1'],check=True)
    if previous_boot and not receipt(cap,boot):
        if not boot_log or run(boot,'capacity',boot_log)!=0 or not receipt(cap,boot):
            raise RuntimeError('new boot requires a reviewed kernel log and a current linear buffer profile')
    prev = execute('capacity',cap,boot,web)
    if not installed(tag+'-fused-h32-pairs-installed'):
        if previous_boot:
            reuse_paired_template(boot,previous_boot)
        else:
            stage(boot,paired=True)
    if not installed(tag+'-linear32-inputs'):
        stage_linear(boot)
    wire = (BASE/'paired-requests.json').read_bytes()
    if hashlib.sha256(wire).hexdigest() != FIXTURE_SHA256:
        raise ValueError('paired requests differ from the frozen set')
    fixture = json.loads(wire)
    with (FUSION/'linear-concise-runtime/llama-server-a53').open('rb') as binary:
        server_sha = hashlib.file_digest(binary,'sha256').hexdigest()
    dest = FUSION/('comparison-'+short)
    dest.mkdir(exist_ok=True)
    observations = []
    for index, req in enumerate(fixture['requests'],1):
        modes = ('paired','linear') if index%2 else ('linear','paired')
        for mode in modes:
            window = tag+('-fused-h32-pairs' if mode=='paired' else '-linear-multi32')+f'-p{index:02d}'
            path = FUSION/('board-'+mode+'-'+short)/f'p{index:02d}'
            old = FUSION/('board-'+mode+'-'+proof_boot[:8])/f'p{index:02d}'
            source_boot = boot
            historical_boot = previous_boot
            if additional_boot and not (old/'result.json').exists():
                historical_boot = additional_boot
                old = FUSION/('board-'+mode+'-'+additional_boot[:8])/f'p{index:02d}'
            if historical_boot and (old/'result.json').exists() and receipt(old,historical_boot):
                path,source_boot=old,historical_boot
            else:
                if not installed(window+'-installed'):
                    stage_round(boot,mode,index)
                prev = execute(mode,path,boot,prev,index)
            for role in (('cpu','hybrid') if mode=='paired' else ('linear',)):
                r = json.loads((path/'pairs'/f'{index:02d}-{role}'/'observation.json').read_bytes())
                assert r['request_sha256']==req['sha256'] and r['role']==role and r['worker_rechecked']
                assert r['boot_id']==source_boot and r['server_exit'] in (0,130,-2)
                assert r['model_sha256']==MODEL_SHA256 and r['worker']['executable_sha256']==server_sha
                assert r['timings']['cache_n']==r['usage']['prompt_tokens_details']['cached_tokens']==0
                assert r['memory_sampling'] is False and not r['worker']['trace_jobs']
                assert (r['case'],r['question_id'],r['turn'])==(req['case'],req['question_id'],req['turn'])
                row = {k:r[k] for k in ('case','question_id','turn','role','request_sha256','model_sha256',
                                         'end_to_end_s','ttft_s')}
                row.update(index=index,boot_id=source_boot,prompt_tokens=r['usage']['prompt_tokens'],
                           completion_tokens=r['usage']['completion_tokens'],
                           prefill_s=r['timings']['prompt_ms']/1000,decode_s=r['timings']['predicted_ms']/1000,
                           prefill_tok_s=r['timings']['prompt_per_second'],
                           decode_tok_s=r['timings']['predicted_per_second'],
                           xrt_cu_usage_delta=r.get('xrt_cu',{}).get('usage_delta'))
                observations.append(row)
            save_summary(dest, observations, len(fixture['requests']))
            print(f'Recorded {mode} window {index:02d}.',flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('boot')
    from pathlib import Path
    parser.add_argument('--previous-boot')
    parser.add_argument('--additional-boot')
    parser.add_argument('--boot-log',type=Path)
    args=parser.parse_args()
    main(args.boot,args.previous_boot,args.boot_log,args.additional_boot)
