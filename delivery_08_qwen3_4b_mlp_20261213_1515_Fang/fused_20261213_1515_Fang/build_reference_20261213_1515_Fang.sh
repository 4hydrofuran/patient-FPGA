set -euo pipefail
root=/mnt/c/Patientqwen
out=/home/member-a/kv260-build/qwen4b-fused-reference
mkdir -p "$out"
python3 "$root/platform/qwen3_4b/fused/prepare_reference.py" "$out/reference.cpp"
g++ -std=c++17 -O2 -fno-fast-math -ffp-contract=off "$out/reference.cpp" -o "$out/compare-tile"
sha256sum "$out/compare-tile"
