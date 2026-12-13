"""Score available matched requests against CHEN's frozen fact keys."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

from stage_hybrid import BASE, FUSION
from run_comparison import FIXTURE_SHA256, MODEL_SHA256

sys.path.insert(0, str(BASE))
from score_review import evaluate


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def write_rows(path, rows):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(''.join(json.dumps(row, ensure_ascii=False)+'\n' for row in rows), encoding='utf-8')
    tmp.replace(path)


def review(boot, previous_boot=None, additional_boot=None):
    dest = FUSION/('comparison-'+boot[:8])
    lock_path = BASE/'quality-lock.json'
    lock = json.loads(lock_path.read_bytes())
    source = lock['sources'][0]
    raw = Path(source['path']).read_bytes()
    assert sha(raw) == source['sha256']
    gold = {(q['case'], q['question_id'], t['turn']):t['gold']
            for q in json.loads(raw.decode('utf-8-sig'))[lock['source_section']] for t in q['turns']}
    raw = (BASE/'paired-requests.json').read_bytes()
    assert sha(raw) == FIXTURE_SHA256
    requests = json.loads(raw)['requests']
    selected = [gold[q['case'],q['question_id'],q['turn']] for q in requests]
    critical = [g for g in selected if g['critical']]
    decisions = {}
    for line in (dest/'fact-decisions.jsonl').read_text(encoding='utf-8').splitlines():
        d = json.loads(line)
        key = d['case'], d['question_id'], d['turn'], d['answer_sha256']
        if key in decisions:
            raise ValueError('duplicate review for one answer')
        decisions[key] = d
    summaries = {}
    for role in ('cpu', 'hybrid', 'linear'):
        mode = 'linear' if role == 'linear' else 'paired'
        answers, reviews = [], []
        for i, q in enumerate(requests, 1):
            relative = f'p{i:02d}/pairs/{i:02d}-{role}/observation.json'
            source_boot = boot
            obs = FUSION/f'board-{mode}-{boot[:8]}'/relative
            if previous_boot and not obs.is_file():
                source_boot = previous_boot
                obs = FUSION/f'board-{mode}-{previous_boot[:8]}'/relative
            if additional_boot and not obs.is_file():
                source_boot = additional_boot
                obs = FUSION/f'board-{mode}-{additional_boot[:8]}'/relative
            if not obs.is_file():
                continue
            r = json.loads(obs.read_bytes())
            if not r.get('worker_rechecked') or r['server_exit'] not in (0, 130, -2):
                continue
            key = r['case'], r['question_id'], r['turn']
            assert key == (q['case'], q['question_id'], q['turn'])
            assert r['boot_id'] == source_boot and r['role'] == role and r['request_sha256'] == q['sha256']
            assert r['model_sha256'] == MODEL_SHA256 and r['timings']['cache_n'] == 0
            answer_sha = sha(r['answer'].encode())
            answers.append(dict(case=key[0], question_id=key[1], turn=key[2], answer=r['answer'],
                                answer_sha256=answer_sha, gold=gold[key], observation_sha256=sha(obs.read_bytes())))
            if (*key, answer_sha) in decisions:
                reviews.append(decisions[(*key, answer_sha)])
        paths = [dest/(role+'-'+name+'.jsonl') for name in ('answers','reviews')]
        write_rows(paths[0], answers)
        write_rows(paths[1], reviews)
        summary = evaluate(lock_path, *paths)
        all_paired = len(reviews)==len(requests)
        summary.update(paired_requests=len(requests),
                       paired_required_points=sum(len(g['required_points']) for g in selected),
                       paired_critical_requests=len(critical),
                       paired_critical_required_points=sum(len(g['required_points']) for g in critical),
                       paired_review_complete=all_paired,
                       paired_hit_rate=summary['hits_so_far']/summary['reviewed_points'] if all_paired else None,
                       paired_all_critical_passed=summary['critical_passes']==len(critical) if all_paired else None)
        summaries[role] = summary
    (dest/'fact-summary.json').write_text(json.dumps(summaries,indent=2)+'\n',encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('boot')
    parser.add_argument('--previous-boot')
    parser.add_argument('--additional-boot')
    args=parser.parse_args()
    review(args.boot,args.previous_boot,args.additional_boot)
