#pragma once
#include "resident_linear.h"

namespace qwen3_4b {
// The callback owns resident XRT resources. It returns SP_OK only after status=0
// and output synchronization; uncertain device completion must retain its BOs.
using FusedRun = std::function<int(int layer, unsigned tokens, const int8_t * input,
                                  const float * input_scales, float * output)>;
LLAMA_API std::shared_ptr<const ResidentStats> attach_fused_route(
        llama_model & model, const std::vector<int> & layers, FusedRun run);
}
