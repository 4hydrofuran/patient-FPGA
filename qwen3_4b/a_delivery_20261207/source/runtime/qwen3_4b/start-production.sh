#!/bin/sh
set -eu
# Install next to the production deployment. The board manager owns the lease.
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
unset QWEN3_4B_TRACE_JOBS
export QWEN3_4B_DEPLOYMENT="$dir/deployment.json"
exec "${SERVER:?set SERVER to the verified llama-server}" \
    -m "${MODEL:?set MODEL to the matching GGUF}" --offline --host 127.0.0.1 \
    --port "${MODEL_PORT:-8080}" --alias d11-local -ngl 0 -t 4 -tb 4 -np 1 \
    -c 2048 -b 128 -ub 32 --no-repack --no-warmup --reasoning off --log-disable
