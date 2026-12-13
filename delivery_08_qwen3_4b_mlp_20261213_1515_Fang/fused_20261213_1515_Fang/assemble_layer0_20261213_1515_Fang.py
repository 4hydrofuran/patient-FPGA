"""Assemble original-plan layer-zero samples and the real routed firmware."""
from pathlib import Path
import argparse
import hashlib
import json
import zipfile

ROOT = Path(__file__).resolve().parents[3]
BASE = ROOT/'evidence/qwen3_4b_A/day01-20261206-111810'
FUSION = BASE/'fusion-235f8a7c'
SUPPORT = ROOT/'release/a12_logging_board_20261101_v1/logging-service/ordinary/bundle/control/support'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(target=150):
    dist = FUSION/f'firmware-{target}/distribution'
    package = dist/'package'
    link = json.loads((dist/'link-result.json').read_bytes())
    manifest = json.loads((package/'manifest.json').read_bytes())
    if link['status'] != 'TIMING_AND_ROUTING_VERIFIED' or not link['routed']['timing_and_routing_met']:
        raise ValueError('completed routed implementation required')
    if manifest['link_review_sha256'] != sha(dist/'link-result.json'):
        raise ValueError('firmware review mismatch')
    if link['target_mhz'] != target:
        raise ValueError('wrong routed clock')
    app = f'qwen3-4b-fused-{target}'
    required = {'runtime/'+app+'.xclbin', *('firmware/'+app+'/'+n for n in
                 (app+'.bit.bin', app+'.dtbo', 'shell.json'))}
    if set(manifest['files']) != required:
        raise ValueError('unexpected firmware members')
    files = {Path(n).name:package/n for n in required}
    for name in required:
        if sha(package/name) != manifest['files'][name]:
            raise ValueError('firmware payload changed')
    files.update({'manifest.json':package/'manifest.json', 'link-result.json':dist/'link-result.json',
                  'layer0_window.py':Path(__file__).with_name('layer0_window.py'),
                  'capacity_window.py':BASE/'capacity_window.py',
                  'fused-samples-a53':FUSION/'resident-host/fused-samples-a53',
                  'libqwen3_4b_fused.so':FUSION/'resident-host/libqwen3_4b_fused.so',
                  'sidecar-manifest.json':BASE/'b-sidecar-216dc19b32/manifest.json',
                  'zocl.refcount.ko':SUPPORT.parents[1]/'hardware/zocl.refcount.ko'})
    files.update({'support/'+p.name:p for p in SUPPORT.glob('*.py')})
    weights = FUSION/'fused-layer0'
    samples = ROOT/'hw/linear_B_received/qwen3_4b_fused_235f8a7c/samples'
    if json.loads((weights/'fused_manifest.json').read_bytes()) != json.loads((samples/'layer00_fused_manifest.json').read_bytes()):
        raise ValueError('weights and B golden sample differ')
    files['weights/fused_manifest.json'] = weights/'fused_manifest.json'
    row = json.loads((weights/'fused_manifest.json').read_bytes())['layers'][0]
    for suffix in ('w', 'sw'):
        p = weights/row[suffix+'_file']
        if sha(p) != row[suffix+'_sha256']:
            raise ValueError('fused weight hash mismatch')
        files['weights/'+p.name] = p
    files.update({'samples/'+p.name:p for p in samples.iterdir() if p.is_file()})
    host = json.loads((FUSION/'resident-host/build.json').read_bytes())
    if host['exit_code'] != 0 or any(sha(FUSION/'resident-host'/n) != h for n,h in host['files'].items()):
        raise ValueError('resident host changed')
    suffix = 'v2' if target == 150 else str(target)
    out = FUSION/f'fused-layer0-resident-board-{suffix}.zip'
    pins = {name:sha(p) for name,p in files.items()}
    with zipfile.ZipFile(out, 'x', zipfile.ZIP_STORED) as archive:
        for name,p in files.items():
            archive.write(p, name)
        archive.writestr('pins.json', json.dumps(pins, indent=2))
    with zipfile.ZipFile(out) as archive:
        if archive.testzip() or any(hashlib.sha256(archive.read(n)).hexdigest()!=h for n,h in pins.items()):
            raise ValueError('archive readback differs')
    result = dict(scope='OFFLINE_FUSED_LAYER0_BOARD_PACKAGE', archive=out.name,
                  sha256=sha(out), files=len(pins), target_mhz=target, model_inference=False, board='NOT_TESTED')
    (FUSION/f'layer0-resident-package-{suffix}.json').write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result))


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target-mhz',type=int,choices=(150,200),default=150)
    main(parser.parse_args().target_mhz)
