#!/usr/bin/env bash
# Build the Qwen3-4B host from the pinned portable A-side implementation.
set -eo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(realpath "$here/../../..")
base="$root/release/a07_b04_v3"
sdk=${SDK_ENV:-/home/member-a/kv260-sdk-2026.1-common/environment-setup-cortexa72-cortexa53-amd-linux}
xrt=${XRT_SYSROOT:-/home/member-a/a10-driver-audit-20261018/xrt-userspace}
mkdir "$1"
cd "$1"
cp "$base/modules/linear_A/xrt/"{host_contract.hpp,host_contract.cpp,release_gate.hpp,backend.cpp} .
patch --fuzz=0 -p1 < "$here/host-4b.patch"
sha256sum "$here/sp_linear_v1.h" > header.sha256
grep -Fq "$(cut -d' ' -f1 header.sha256)" host_contract.hpp
inc=(-I. -I"$here" -I"$base/third_party/nlohmann")
flags=(-std=c++17 -O2 -fno-fast-math -ffp-contract=off -Wall -Wextra)
g++ "${inc[@]}" "${flags[@]}" "$here/test_host_4b.cpp" host_contract.cpp -o test_host_4b
./test_host_4b
source "$sdk"
read -ra compiler <<< "$CXX"
"${compiler[@]}" -mcpu=cortex-a53 "${inc[@]}" -I"$xrt/usr/include/xrt" "${flags[@]}" \
    -fPIC -shared backend.cpp host_contract.cpp -L"$xrt/usr/lib" -lxrt_coreutil -luuid -lcrypto -pthread \
    -Wl,-z,defs,-soname,libqwen3_4b_linear.so -o libqwen3_4b_linear.so
file libqwen3_4b_linear.so
sha256sum libqwen3_4b_linear.so
