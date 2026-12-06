"""Verify the renamed archive and restore its original working paths."""
from pathlib import Path
import hashlib,json,sys
base=Path(__file__).resolve().parent
mapping=json.loads((base/'path_map_20261207_0202_Fang.json').read_bytes())
if len(sys.argv)!=2:raise SystemExit('Usage: python '+Path(__file__).name+' NEW_OUTPUT_DIRECTORY')
dest=Path(sys.argv[1]).resolve()
if dest.exists():raise SystemExit('Output directory must not already exist')
verified=[]
for name,item in mapping.items():
    relative=Path(name)
    if relative.is_absolute() or '..' in relative.parts:raise ValueError(name)
    source=(base/item['file']).resolve()
    if not source.is_relative_to(base):raise ValueError(item['file'])
    data=source.read_bytes()
    if hashlib.sha256(data).hexdigest()!=item['sha256']:raise ValueError('Hash mismatch: '+name)
    verified.append((relative,data))
dest.mkdir(parents=True)
for relative,data in verified:
    target=dest/relative
    target.parent.mkdir(parents=True,exist_ok=True)
    target.write_bytes(data)
print('Restored',len(verified),'verified files to',dest)
