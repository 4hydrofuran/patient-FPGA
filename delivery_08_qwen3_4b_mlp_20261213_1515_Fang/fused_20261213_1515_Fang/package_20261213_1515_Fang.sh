set -eo pipefail
source /home/member-a/AMDDesignTools/2026.1/Vitis/settings64.sh
unset XCL_EMULATION_MODE
python3 /mnt/c/Patientqwen/platform/qwen3_4b/fused/package.py
python3 /mnt/c/Patientqwen/platform/qwen3_4b/fused/assemble_layer0.py
