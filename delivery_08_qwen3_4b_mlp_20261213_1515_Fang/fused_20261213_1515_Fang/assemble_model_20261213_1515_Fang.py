"""Package the original-plan layer-zero model check after its independent PASS."""
from pathlib import Path
import hashlib
import json
import zipfile

ROOT=Path(__file__).resolve().parents[3]
D=ROOT/'evidence/qwen3_4b_A/day01-20261206-111810/fusion-235f8a7c'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    baseline=json.loads((D/'layer0-resident-package-v2.json').read_bytes())
    archive=D/baseline['archive']
    assert sha(archive)==baseline['sha256']
    independent=D/'board-layer0-f018e002/result.json'
    proof=json.loads(independent.read_bytes())
    assert proof['status']=='PASS' and proof['scope']=='BOARD_FUSED_LAYER0_T1_T8'
    server=D/'model-runtime-validation/llama-server-a53'
    build=json.loads((server.parent/'build.json').read_bytes())
    assert build['exit_codes']==[0,0] and sha(server)==build['artifact_sha256']
    download=json.loads((D/'gguf-intake/download.json').read_bytes())
    assert download['sha256']=='d66732cdc9282138c1d4f1560468459576ef7b554b4f2127e6f329e4e0ed0327'
    files={}
    with zipfile.ZipFile(archive) as z:
        pins=json.loads(z.read('pins.json'))
        for name,pin in pins.items():
            raw=z.read(name)
            assert hashlib.sha256(raw).hexdigest()==pin
            if not name.startswith('samples/') and name!='fused-samples-a53':
                files[name]=raw
    assert json.loads(files['link-result.json'])['xclbin_sha256']==proof['xclbin_sha256']
    additions={'layer0_window.py':Path(__file__).with_name('layer0_window.py'),
               'model_worker.py':Path(__file__).with_name('model_worker.py'),
               'prepare_fused_deployment.py':ROOT/'runtime/qwen3_4b/prepare_fused_deployment.py',
               'llama-server':server,'independent-result.json':independent}
    for name,path in additions.items(): files[name]=path.read_bytes()
    model=dict(file='/home/ubuntu/kv260-qwen3-4b/models/d02_v2_concise_tl_20261206_Q4_K_M.gguf',
               sha256=download['sha256'],bytes=download['bytes'],
               repo=download['repo'],revision=download['revision'])
    files['model.json']=(json.dumps(model,indent=2)+'\n').encode()
    pins={name:hashlib.sha256(data).hexdigest() for name,data in files.items()}
    out=D/'fused-layer0-model-board.zip'
    with zipfile.ZipFile(out,'x',zipfile.ZIP_STORED) as z:
        for name,data in files.items():z.writestr(name,data)
        z.writestr('pins.json',json.dumps(pins,indent=2))
    with zipfile.ZipFile(out) as z:
        assert not z.testzip()
        assert all(hashlib.sha256(z.read(name)).hexdigest()==pin for name,pin in pins.items())
    result=dict(archive=out.name,sha256=sha(out),files=len(pins),layers=[0],requests=1,
                cpu_baseline_rounds=0,detailed_logging=False,memory_sampling=False,
                validation_capture='first fused tile only; off in formal deployment',board='NOT_TESTED',
                gguf_uploaded_separately=model)
    (D/'layer0-model-package.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result))


if __name__=='__main__':main()
