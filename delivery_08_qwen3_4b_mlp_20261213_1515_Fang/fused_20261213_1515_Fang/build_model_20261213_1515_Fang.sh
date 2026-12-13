set -euo pipefail
root=/mnt/c/Patientqwen
src=/home/member-a/kv260-build/qwen4b-fused-graph-src
build=/home/member-a/kv260-build/qwen4b-fused-model-a53
cmake -S "$src" -B "$build" -G Ninja -DCMAKE_TOOLCHAIN_FILE="$root/platform/linux/aarch64-ubuntu2204.cmake" -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF -DGGML_CPU_ARM_ARCH=armv8-a -DGGML_BACKEND_DL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_TOOLS=ON -DLLAMA_OPENSSL=OFF -DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF
cmake --build "$build" --target llama-server -j8
file "$build/bin/llama-server"
sha256sum "$build/bin/llama-server"
