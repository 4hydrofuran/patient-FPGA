set -euo pipefail
root=/mnt/c/Patientqwen
upstream=/home/member-a/qwen35-a01/llama.cpp-81e39ad34368329b5db77620721510fd91107e80
src=/home/member-a/kv260-build/qwen4b-fused-graph-src
build=/home/member-a/kv260-build/qwen4b-fused-graph-pc
python3 "$root/runtime/qwen3_4b/prepare_graph_source.py" "$upstream" "$src"
cmake -G Ninja -S "$src" -B "$build" -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=OFF -DGGML_BACKEND_DL=OFF -DGGML_CCACHE=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_TOOLS=OFF -DLLAMA_OPENSSL=OFF -DLLAMA_BUILD_UI=OFF
cmake --build "$build" --target llama -j2
