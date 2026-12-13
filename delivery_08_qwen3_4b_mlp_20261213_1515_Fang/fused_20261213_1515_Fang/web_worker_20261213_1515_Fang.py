"""Original 3-A1: one real, uncached FPGA web turn and saved-session review."""
import html
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
import urllib.request

base = Path(__file__).resolve().parent
web = Path('/var/lib/qwen4b-text-web-v3')
production = base
sys.path.insert(0,str(base))
offline = (base/"offline-policy.json").is_file()

def save(name, value):
    (base/name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')

def port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]

def api(p, route, body=None, text=False):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(f'http://127.0.0.1:{p}{route}', data=data,
                                 headers={'Content-Type':'application/json'})
    with urllib.request.urlopen(req, timeout=2460) as response:
        raw = response.read().decode('utf-8')
    if text:
        return raw
    value = json.loads(raw)
    assert 'error' not in value, value
    return value

def ready(proc, p, route, timeout):
    deadline = time.monotonic()+timeout
    while proc.poll() is None and time.monotonic()<deadline:
        try:
            api(p,route)
            return
        except OSError:
            time.sleep(1)
    raise RuntimeError('Service did not become ready')

def one_turn(wp,receipt):
    cases=api(wp,'/api/cases')['cases']
    case=next(c for c in cases if c['id']=='F0413_C01')
    question=next(c for c in case['question_cards'] if c['id']=='F0413_Q02')['turns'][0]['question']
    sid=api(wp,'/api/open',{'caseId':case['id']})['session']
    receipt.update(status='GENERATING',session=sid,question_id='F0413_Q02',question=question)
    save('web-progress.json',receipt)
    reply=api(wp,'/api/text-turn',{'session':sid,'id':'web-integration-1','text':question})
    report=api(wp,'/api/report?session='+sid)
    record=report['records'][-1]
    assert record['status']=='completed' and record['response_source']=='model'
    assert record['reply']==reply['reply'] and record['transcript']==question
    assert record['raw_model']['answer_cache']=='bypass'
    assert record['raw_model']['timings']['cache_n']==0
    assert record['raw_model']['usage']['prompt_tokens_details']['cached_tokens']==0
    ended=api(wp,'/api/end',{'session':sid})
    assert ended['ended'] and ended['outcomes']=={'completed':1}
    page=html.unescape(api(wp,'/history/'+sid,text=True))
    assert question in page and record['reply'] in page and page.count('<section>')==1
    assert '/history/'+sid in api(wp,'/history',text=True)
    save('web-report.json',ended)
    (base/'web-history.html').write_text(page,encoding='utf-8')
    receipt.update(status='ONE_REAL_TURN_SAVED_AND_REVIEWED',answer=record['reply'])


lease = json.loads(Path('/var/lock/kv260-a1/active/lease.json').read_bytes())
assert lease['owner']=='A' and lease['pid']==os.getppid()
assert lease['window']==base.name and lease['compute_authorized']
cfg=json.loads((production/'deployment.json').read_bytes())
assert lease['scope']=='QWEN3_4B_FUSED_MODEL'
assert cfg['backend']=='QWEN3_4B_FUSED' and cfg['fpga_required'] and 'validation_capture' not in cfg
assert cfg['layers']==[i for i in range(36) if i not in (6,16,34,35)]
model_info=json.loads((base/'model.json').read_bytes())
assert cfg['model_sha256']==model_info['sha256']
mp,wp=port(),port()
assert mp!=wp
env=dict(os.environ,SERVER=str(base/'llama-server'),
         MODEL=model_info['file'],
         MODEL_PORT=str(mp))
model=gateway=None
receipt={'scope':'BOARD_3_A1_WEB_MODEL_INTEGRATION','status':'STARTING','clock_mhz':150,'layers':cfg['layers'],'gguf_sha256':model_info['sha256'],
         'model_port':mp,'web_port':wp,'extra_cpu_runs':0,'memory_sampling':False,'batch_tracing':False}
if offline:
    from offline_sessions import network_state
    receipt.update(scope='BOARD_3_A3_PHYSICAL_OFFLINE',network_before_services=network_state())
save('web-progress.json',receipt)
with (base/'server.log').open('xb') as log, (base/'gateway.log').open('xb') as glog:
    try:
        model=subprocess.Popen(['sh',str(production/'start-production.sh')],env=env,stdout=log,stderr=log)
        ready(model,mp,'/health',1200)
        gateway=subprocess.Popen([str(web/'runtime/node'),str(web/'d11_20261126_0235_Fang/text_gateway.mjs'),
                                  str(wp),str(mp),str(base/'sessions')],stdout=glog,stderr=glog)
        ready(gateway,wp,'/api/cases',60)
        if offline:
            from offline_replay import run_offline
            receipt.update(run_offline(base, web, model.pid, mp, gateway.pid, wp))
        else:
            one_turn(wp,receipt)
    finally:
        if gateway is not None:
            gateway.terminate()
            gateway.wait(timeout=30)
        if model is not None:
            if model.poll() is None:
                model.send_signal(signal.SIGINT)
            model.wait(timeout=120)
            save('server-exit.json',{'returncode':model.returncode})
        save('web-progress.json',receipt)
assert model.returncode in (0,130,-signal.SIGINT) and gateway.returncode in (0,-signal.SIGTERM)
print(json.dumps(receipt,ensure_ascii=False))
