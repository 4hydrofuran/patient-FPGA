set -euo pipefail
root=/mnt/c/Patientqwen
src=/home/member-a/kv260-build/qwen4b-fused-graph-src
build=/home/member-a/kv260-build/qwen4b-fused-graph-pc
g++ -std=c++17 -O2 -I"$src/src" -I"$src/include" -I"$src/ggml/include" \
    "$root/platform/qwen3_4b/fused/test_graph.cpp" -L"$build/bin" -Wl,-rpath,"$build/bin" \
    -lllama -lggml -lggml-base -lggml-cpu -o "$build/test-fused-graph"
"$build/test-fused-graph"
