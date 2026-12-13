"""Original plan 2.2: one layer-zero model request, no CPU baseline or sampler."""
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import time
import urllib.request

BASE = Path(__file__).resolve().parent
lease = json.loads(Path('/var/lock/kv260-a1/active/lease.json').read_bytes())
assert lease['owner']=='A' and lease['scope']=='QWEN3_4B_FUSED_MODEL'
assert lease['compute_authorized'] and lease['pid']==os.getppid() and lease['window']==BASE.name
cfg = json.loads((BASE/'deployment.json').read_bytes())
layers = cfg['layers']
hybrid = BASE.name.endswith(('-fused-h32-model', '-fused-h32-model-200'))
expected = [n for n in range(36) if n not in (6,16,34,35)] if hybrid else [0]
assert cfg['backend']=='QWEN3_4B_FUSED' and cfg['fpga_required'] and layers==expected
model = json.loads((BASE/'model.json').read_bytes())
assert model['sha256']==cfg['model_sha256']
with socket.socket() as sock:
    sock.bind(('127.0.0.1',0))
    port=sock.getsockname()[1]
url=f'http://127.0.0.1:{port}'
cmd=[str(BASE/'llama-server'),'-m',model['file'],'--host','127.0.0.1','--port',str(port),'--offline',
     '--reasoning','off','-ngl','0','-t','4','-tb','4','-np','1','-c','2048','-b','128','-ub','32',
     '--no-warmup','--no-repack','--log-disable','--alias','qwen4b-concise-tl']
env=dict(os.environ,QWEN3_4B_DEPLOYMENT=str(BASE/'deployment.json'))
env.pop('QWEN3_4B_TRACE_JOBS',None)
body=dict(model='qwen4b-concise-tl',messages=[
    dict(role='system',content='你扮演一位叫王明的病人。请用第一人称简短回答。'),
    dict(role='user',content='请问你叫什么名字？')],
    max_tokens=32,temperature=0,seed=42,cache_prompt=False)
receipt=dict(scope='BOARD_FUSED_HYBRID32_MODEL_PLUMBING' if hybrid else 'BOARD_FUSED_LAYER0_MODEL_PLUMBING',
             model=model,layers=layers,request=body,
             extra_cpu_rounds=0,memory_sampling=False,detailed_logging=False,
             first_tile_capture='validation-capture',quality_acceptance='NOT_EVALUATED')
with (BASE/'model.stderr').open('xb') as errors:
    proc=subprocess.Popen(cmd,env=env,stdout=subprocess.DEVNULL,stderr=errors)
    try:
        deadline=time.monotonic()+1200
        while proc.poll() is None and time.monotonic()<deadline:
            try:
                with urllib.request.urlopen(url+'/health',timeout=3) as response:
                    if response.status==200: break
            except OSError:
                pass
            time.sleep(1)
        else:
            raise RuntimeError('model service did not become ready')
        req=urllib.request.Request(url+'/v1/chat/completions',data=json.dumps(body).encode(),
                                   headers={'Content-Type':'application/json'})
        with urllib.request.urlopen(req,timeout=1200) as response:
            result=json.load(response)
        receipt['response']=result
        answer=result['choices'][0]
        assert answer['finish_reason']=='stop' and '王明' in answer['message']['content']
        assert result['usage']['completion_tokens']>0
        assert result.get('timings',{}).get('cache_n',0)==0
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            # If completion is uncertain, retain the process for the manager.
            # No forced termination of a process which might own active BOs.
            proc.wait(timeout=120)
        receipt['server_exit']=proc.returncode
        (BASE/'model-response.json').write_text(json.dumps(receipt,ensure_ascii=False,indent=2)+'\n')
    assert proc.returncode in (0,130,-signal.SIGINT)
lines=[s for s in (BASE/'model.stderr').read_text(errors='replace').splitlines() if s.startswith('KV260_FUSED_FINAL ')]
assert len(lines)==1, 'missing final fused runtime receipt'
match=re.fullmatch(r'KV260_FUSED_FINAL attempts=(\d+) completed=(\d+) published_mlps=(\d+) status=(\d+)',lines[0])
assert match, 'malformed fused runtime receipt'
attempts,completed,published,status=map(int,match.groups())
assert attempts==completed and completed>0 and published>0 and status==0
assert published % len(layers) == 0 and completed >= published
capture=json.loads((BASE/'validation-capture/tile.json').read_bytes())
assert capture['layer']==0 and 1<=capture['tokens']<=8
receipt['fused_runtime']=dict(attempts=attempts,completed=completed,published_mlps=published,status=status,
                             evidence_kind='host counters after successful device completion and graph publication')
receipt['numeric_check']='AWAITING_CAPTURE_COMPARISON'
(BASE/'model-response.json').write_text(json.dumps(receipt,ensure_ascii=False,indent=2)+'\n')
print(json.dumps(dict(status='INFERENCE_COMPLETE_NUMERIC_CHECK_PENDING',layers=layers)))
