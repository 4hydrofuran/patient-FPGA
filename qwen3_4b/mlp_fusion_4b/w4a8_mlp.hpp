#pragma once

#include <ap_int.h>
#include <cstdint>

namespace mlp_batch {

// Qwen3-4B 剪枝版（隐藏维 2560，MLP 宽度 7680）整层融合核常量。
constexpr int kMaxTokens = 8;
constexpr int kModelWidth = 2560;
constexpr int kHiddenWidth = 7680;
constexpr int kTile = 32;
constexpr int kGroup = 128;
constexpr int kProjectionCount = 3;

// 单投影与三合一拼接尺寸（顺序固定为 gate -> up -> down）：
// - 单投影权重：2560 * 7680 / 2 = 9,830,400 字节 = 614,400 个 128-bit WeightWord
// - 三合一权重：29,491,200 字节 = 1,843,200 个 WeightWord
// - 单投影 scale：2560 * 7680 / 128 = 153,600 个 FP32 = 614,400 字节
// - 三合一 scale：460,800 个 FP32 = 1,843,200 字节
constexpr int kWeightWords = kModelWidth * kHiddenWidth / kTile;
constexpr int kScaleCount = kModelWidth * kHiddenWidth / kGroup;
constexpr std::uint64_t kProjectionWeightBytes =
    static_cast<std::uint64_t>(kWeightWords) * 16ULL;
constexpr std::uint64_t kTotalWeightBytes =
    kProjectionWeightBytes * kProjectionCount;
constexpr std::uint64_t kProjectionScaleBytes =
    static_cast<std::uint64_t>(kScaleCount) * sizeof(float);
constexpr std::uint64_t kTotalScaleBytes =
    kProjectionScaleBytes * kProjectionCount;

using WeightWord = ap_uint<128>;

// 5 种状态码（写入 status[0]，仅 kOk==0 时可消费 output）。
enum Status : std::uint32_t {
    kOk = 0,
    kInvalidInputScale = 1,
    kNonFiniteSwiGLU = 2,
    kInvalidDownScale = 3,
    kInvalidTokenCount = 4,
};

} // namespace mlp_batch

// 权重与 scale 各按 gate、up、down 连续拼接，保持冻结 W4 128x32 字节布局。
// 输入 [T][2560] INT8 与输出 [T][2560] FP32 均按 token 行主序排列。
extern "C" void w4a8_mlp(
    const mlp_batch::WeightWord weights[mlp_batch::kProjectionCount * mlp_batch::kWeightWords],
    const float weight_scales[mlp_batch::kProjectionCount * mlp_batch::kScaleCount],
    const std::int8_t input[mlp_batch::kMaxTokens * mlp_batch::kModelWidth],
    const float input_scales[mlp_batch::kMaxTokens], std::uint32_t token_count,
    float output[mlp_batch::kMaxTokens * mlp_batch::kModelWidth],
    std::uint32_t status[1]);
