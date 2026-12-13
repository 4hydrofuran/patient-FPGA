from pathlib import Path
import argparse,fcntl,json,re
q=Path('/home/member-a/kv260-build/ra02-coordinator')
parser=argparse.ArgumentParser(description='Archive a finished Linux export whose Vivado license check failed.')
parser.add_argument('job',nargs='?',default='01796655197010244107-A-qwen4b-fused150-export-991fea47')
job=parser.parse_args().job
assert re.fullmatch(r'[0-9]{20}-A-qwen4b-fused(150|200)-export-[0-9a-f]{8}',job)
work=q/'work'/job
with (q/'queue.lock').open('a+') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
 assert json.loads((q/'active.json').read_bytes())['job']==job
 assert json.loads((q/'results'/(job+'.json')).read_bytes())['status']=='FAILED'
 assert 'valid license was not found' in (work/'_x/link/vivado/vpl/runme.log').read_text()
 for proc in Path('/proc').glob('[0-9]*'):
  try:cwd=(proc/'cwd').readlink()
  except OSError:continue
  assert cwd!=work and work not in cwd.parents
 (q/'active.json').rename(work/'active.failed-linux-license.json')
print('Failed export queue marker archived; native continuation allowed')
