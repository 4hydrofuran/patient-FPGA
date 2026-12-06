// 4B 适配版 W4A8 线性核头文件（基于 B03 double 候选改造）。
// 变更：kMaxN/kMaxK 扩展至 8192；更新 kKernelBuildId=0xB4040001U；保持 ABI/状态码/KernelMeta 布局完全兼容。

#ifndef W4A8_LINEAR_V1_HPP
#define W4A8_LINEAR_V1_HPP

#include <cstdint>

namespace w4a8_b2 {

// 覆盖 Qwen3-4B 剪枝版 MLP（2560x7680 / 7680x2560）及更大宽度上限 8192。
constexpr std::uint32_t kMaxT = 8;
constexpr std::uint32_t kMaxN = 8192;
constexpr std::uint32_t kMaxK = 8192;
constexpr std::uint32_t kGroupSize = 128;
constexpr std::uint32_t kOutputTile = 32;

// ABI 版本与魔数保持冻结，兼容现有 XRT 主机侧驱动。
constexpr std::uint32_t kAbiVersion = 1;
constexpr std::uint32_t kAbiMagic = 0x57344138U;

// 4B 升级版（8192 上限 + 移除推理期重复扫描 W4）使用独立构建标识。
#if defined(B04_LINEAR_4B)
constexpr std::uint32_t kKernelBuildId = 0xB4040001U;
#elif defined(B03_REUSE) && defined(B03_DOUBLE_BUFFER)
constexpr std::uint32_t kKernelBuildId = 0xB3030002U;
#elif defined(B03_REUSE)
constexpr std::uint32_t kKernelBuildId = 0xB3030001U;
#elif defined(B02_CACHE_X) && defined(B02_AXI_X128)
constexpr std::uint32_t kKernelBuildId = 0xB3020002U;
#elif defined(B02_CACHE_X)
constexpr std::uint32_t kKernelBuildId = 0xB3020001U;
#else
constexpr std::uint32_t kKernelBuildId = 0xB3010001U;
#endif

// 状态码枚举保持兼容（kStatusInvalidW4Code 保留枚举位，合法性校验移交主机/打包期一次性完成）。
enum KernelStatus : std::uint32_t {
    kStatusOk = 0,
    kStatusBadAbi = 1,
    kStatusBadDimension = 2,
    kStatusBadBufferLength = 3,
    kStatusNullPointer = 4,
    kStatusInvalidW4Code = 5,
};

// meta 固定 40 字节自然对齐布局。
struct KernelMeta {
    std::uint32_t abi_magic;
    std::uint32_t kernel_build_id;
    std::uint64_t job_id;
    std::uint32_t status;
    std::uint32_t done;
    std::uint64_t hw_completed_count;
    std::uint64_t algorithm_weight_bytes;
};

static_assert(sizeof(KernelMeta) == 40, "KernelMeta layout must remain 40 bytes");

}  // namespace w4a8_b2

// 一个连续的 2048 字节 tile 产生 32 个 INT32 部分和。
void w4a8_tile_group_sums(const std::uint8_t weights[2048],
                          const std::int8_t activations[128],
                          std::int32_t sums[32]);

// 暴露单个 128 元素组的整数部分和，便于测试验证。
std::int32_t w4a8_group_sum(
    const std::uint8_t* w_packed,
    const std::int8_t* xq,
    std::uint32_t output_block,
    std::uint32_t output_lane,
    std::uint32_t group,
    std::uint32_t group_count,
    std::uint32_t token,
    std::uint32_t padded_k);

// 顶层核名保持 w4a8_linear_v1，兼容 A 侧 XRT kernel 接口。
extern "C" void w4a8_linear_v1(
    const std::uint8_t* w_packed,
    const float* sw,
    const std::int8_t* xq,
    const float* sx,
    float* y,
    w4a8_b2::KernelMeta* meta,
    std::uint32_t t,
    std::uint32_t n,
    std::uint32_t k,
    std::uint64_t w_bytes,
    std::uint64_t sw_bytes,
    std::uint64_t x_bytes,
    std::uint64_t sx_bytes,
    std::uint64_t y_bytes,
    std::uint64_t meta_bytes,
    std::uint64_t job_id,
    std::uint32_t abi_version);

#endif
