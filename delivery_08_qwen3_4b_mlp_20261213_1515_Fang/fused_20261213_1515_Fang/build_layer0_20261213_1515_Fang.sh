#!/bin/bash
set -eo pipefail
source /home/member-a/kv260-sdk-2026.1-common/environment-setup-cortexa72-cortexa53-amd-linux
root=/mnt/c/Patientqwen
xrt=/home/member-a/a10-driver-audit-20261018/xrt-userspace
out=/home/member-a/kv260-build/qwen4b-fused-layer0
mkdir -p "$out"
read -ra compiler <<< "$CXX"
"${compiler[@]}" -mcpu=cortex-a53 -std=c++17 -O2 -fno-fast-math -ffp-contract=off -Wall -Wextra \
 -I"$root/release/a07_b04_v3/third_party/nlohmann" -I"$xrt/usr/include" -I"$xrt/usr/include/xrt" \
 "$root/modules/linear_A/qwen3_4b/fused_layer0.cpp" -L"$xrt/usr/lib" -lxrt_coreutil -luuid -lcrypto -pthread \
 -o "$out/fused-layer0-a53"
file "$out/fused-layer0-a53"
sha256sum "$out/fused-layer0-a53"
