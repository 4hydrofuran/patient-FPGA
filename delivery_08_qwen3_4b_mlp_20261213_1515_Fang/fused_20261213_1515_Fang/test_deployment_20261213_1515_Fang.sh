set -euo pipefail
root=/mnt/c/Patientqwen
src=/home/member-a/kv260-build/qwen4b-fused-graph-src
build=/home/member-a/kv260-build/qwen4b-fused-graph-pc
g++ -std=c++17 -O2 -I"$src/src" -I"$src/include" -I"$src/ggml/include" \
 "$root/platform/qwen3_4b/fused/test_deployment.cpp" \
 "$build/src/CMakeFiles/llama.dir/deployment.cpp.o" \
 "$build/src/CMakeFiles/llama.dir/gguf_pages.cpp.o" "$build/vendor/hash/libvendor-hash.a" \
 -L"$build/bin" -Wl,-rpath,"$build/bin" -lllama -lggml -lggml-base -ldl -o "$build/test-fused-deployment"
python3 - "$build/test-fused-deployment" <<'PY'
import hashlib, json, pathlib, subprocess, sys, tempfile
with tempfile.TemporaryDirectory() as tmp:
    root = pathlib.Path(tmp)
    cfg = dict(backend='QWEN3_4B_FUSED', fpga_required=True, layers=[0],
               model_sha256='d66732cdc9282138c1d4f1560468459576ef7b554b4f2127e6f329e4e0ed0327')
    backend = root / 'backend.json'
    backend.write_text('{"layers":[1]}')
    cases = [
        ({'model_sha256':'211665111da23202347224374b28666d3edb5429471a19ee15871ddc56397d1a'}, 'fused route requires concise-tl GGUF'),
        ({'layers':[0,0]}, 'duplicate fused layer'),
        ({'projections':[[0,'gate']]}, 'fused deployment cannot select linear projections'),
        ({'backend_config':{'file':'backend.json','sha256':hashlib.sha256(backend.read_bytes()).hexdigest()}}, 'fused host and graph layers differ'),
    ]
    for changes, expected in cases:
        path = root / 'deployment.json'
        path.write_text(json.dumps(dict(cfg, **changes)))
        subprocess.run([sys.argv[1], str(path), expected], check=True)
PY
