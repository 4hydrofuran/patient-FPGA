#pragma once

#include <cstdint>

namespace mlp {

constexpr int kWidth = 7680;

enum Status {
    kOk,
    kNonFinite,
    kInvalidScale,
};

// 处理一个已完成的输出 tile，可复用 gate 缓冲存放门控乘积。
// absmax 必须在每个 token 开始时清零，并跨 tile 保留。
Status accumulate_swiglu(const float* gate, const float* up, float* product,
                         int count, float& absmax);

// 使用完整一行的 absmax 量化，成功后才可消费输出和 scale。
Status quantize_row(const float product[kWidth], float absmax,
                    std::int8_t output[kWidth], float& scale);

} // namespace mlp

extern "C" int mlp_postprocess_row(const float gate[mlp::kWidth],
                                   const float up[mlp::kWidth],
                                   std::int8_t output[mlp::kWidth],
                                   float scale[1]);
