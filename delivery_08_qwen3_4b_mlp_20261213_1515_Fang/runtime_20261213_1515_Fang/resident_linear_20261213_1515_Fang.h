#pragma once
#include "graph_route.h"
#include "sp_linear_v1.h"
#include <atomic>
#include <memory>
#include <vector>

namespace qwen3_4b {
struct ResidentWeight {
    int layer;
    Projection projection;
    uint64_t handle;
};

struct ResidentStats {
    bool trace_batches = false;
    std::atomic<int> status{SP_OK};
    std::atomic<uint64_t> attempts{0}, completed_tiles{0}, published_projections{0};
};

// The fresh context owns all listed weight handles and has submitted no jobs.
// Its owner is responsible for
// hardware quiescence and recovery before releasing a poisoned context.
LLAMA_API std::shared_ptr<const ResidentStats> attach_resident_route(
        llama_model & model, const std::vector<ResidentWeight> & weights,
        std::shared_ptr<sp_linear_context> context, decltype(&sp_linear_run_v1) run,
        uint32_t timeout_ms, bool trace_batches = false);
}
