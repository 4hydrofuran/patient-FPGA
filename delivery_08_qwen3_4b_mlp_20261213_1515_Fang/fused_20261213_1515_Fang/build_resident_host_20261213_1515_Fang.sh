set -eo pipefail
source /home/member-a/kv260-sdk-2026.1-common/environment-setup-cortexa72-cortexa53-amd-linux
root=/mnt/c/Patientqwen
xrt=/home/member-a/a10-driver-audit-20261018/xrt-userspace
out=/home/member-a/kv260-build/qwen4b-fused-resident-host
mkdir -p "$out"
read -ra compiler <<< "$CXX"
"${compiler[@]}" -mcpu=cortex-a53 -std=c++17 -O2 -fno-fast-math -ffp-contract=off -Wall -Wextra \
 -I"$root/release/a07_b04_v3/third_party/nlohmann" -I"$xrt/usr/include" -I"$xrt/usr/include/xrt" \
 -fPIC -shared "$root/modules/linear_A/qwen3_4b/fused_host.cpp" \
 -L"$xrt/usr/lib" -lxrt_coreutil -luuid -lcrypto -pthread \
 -Wl,-z,defs,-soname,libqwen3_4b_fused.so -o "$out/libqwen3_4b_fused.so"
file "$out/libqwen3_4b_fused.so"
sha256sum "$out/libqwen3_4b_fused.so"
"${compiler[@]}" -mcpu=cortex-a53 -std=c++17 -O2 -fno-fast-math -ffp-contract=off -Wall -Wextra \
 -I"$root/release/a07_b04_v3/third_party/nlohmann" "$root/modules/linear_A/qwen3_4b/fused_samples.cpp" \
 -L"$out" -L"$xrt/usr/lib" -lqwen3_4b_fused -lcrypto -Wl,-rpath,'$ORIGIN' \
 -Wl,-rpath-link,"$xrt/usr/lib" -o "$out/fused-samples-a53"
file "$out/fused-samples-a53"
sha256sum "$out/fused-samples-a53"
