// 4B 适配版 W4A8 线性核（基于 B03 double 候选改造）：
// 1. kMaxN/kMaxK 扩展至 8192，消除 compute_prefill 中硬编码 4864。
// 2. 移除推理路径中的 contains_invalid_w4() 全矩阵重复读（非法码 0x8 检查移交打包期/主机加载期一次完成）。
// 3. 更新 m_axi depth 覆盖 Qwen3-4B MLP 尺寸（2560x7680 / 7680x2560，T<=8）。
// 4. 保持公共数学、W4A8 128x32 布局与 KernelMeta ABI 完全兼容。

#include "w4a8_linear_v1.hpp"

namespace {

std::uint32_t round_up(std::uint32_t value, std::uint32_t tile) {
    return ((value + tile - 1U) / tile) * tile;
}

std::int8_t decode_w4(std::uint8_t nibble) {
    const std::int32_t decoded =
        (nibble < 8U) ? static_cast<std::int32_t>(nibble)
                      : static_cast<std::int32_t>(nibble) - 16;
    return static_cast<std::int8_t>(decoded);
}

void write_meta(
    w4a8_b2::KernelMeta* meta,
    std::uint64_t previous_completed_count,
    std::uint64_t job_id,
    std::uint32_t status,
    std::uint32_t done,
    std::uint64_t algorithm_weight_bytes,
    bool increment_completed_count) {
    meta->abi_magic = w4a8_b2::kAbiMagic;
    meta->kernel_build_id = w4a8_b2::kKernelBuildId;
    meta->job_id = job_id;
    meta->status = status;
    meta->done = done;
    meta->hw_completed_count = previous_completed_count +
                               (increment_completed_count ? 1ULL : 0ULL);
    meta->algorithm_weight_bytes = algorithm_weight_bytes;
}

void load_weight_tile(const std::uint8_t* w_packed, std::uint64_t tile_base,
                      std::uint8_t weight_tile[2048]) {
#pragma HLS INLINE
#pragma HLS ARRAY_RESHAPE variable = weight_tile cyclic factor = 16 dim = 1

    for (std::uint32_t row = 0; row < 128U; ++row) {
#pragma HLS PIPELINE II = 1
        for (std::uint32_t pair = 0; pair < 16U; ++pair) {
#pragma HLS UNROLL
            weight_tile[row * 16U + pair] = w_packed[tile_base + row * 16U + pair];
        }
    }
}

}  // namespace

void w4a8_tile_group_sums(const std::uint8_t weights[2048],
                          const std::int8_t activations[128],
                          std::int32_t sums[32]) {
#pragma HLS ARRAY_RESHAPE variable = weights cyclic factor = 16 dim = 1
#pragma HLS ARRAY_PARTITION variable = sums complete dim = 1

    for (std::uint32_t lane = 0; lane < 32U; ++lane) {
#pragma HLS UNROLL
        sums[lane] = 0;
    }

    for (std::uint32_t remainder = 0; remainder < 128U; ++remainder) {
#pragma HLS PIPELINE II = 1
        const std::int32_t activation = activations[remainder];
        for (std::uint32_t lane = 0; lane < 32U; ++lane) {
#pragma HLS UNROLL
            const std::uint8_t packed_byte = weights[remainder * 16U + lane / 2U];
            const std::uint8_t nibble = (packed_byte >> ((lane & 1U) * 4U)) & 0x0FU;
            const std::int32_t weight = decode_w4(nibble);
            sums[lane] += weight * activation;
        }
    }
}

std::int32_t w4a8_group_sum(
    const std::uint8_t* w_packed,
    const std::int8_t* xq,
    std::uint32_t output_block,
    std::uint32_t output_lane,
    std::uint32_t group,
    std::uint32_t group_count,
    std::uint32_t token,
    std::uint32_t padded_k) {
    std::int32_t sum = 0;

    for (std::uint32_t remainder = 0; remainder < w4a8_b2::kGroupSize; ++remainder) {
#pragma HLS PIPELINE II = 1
        const std::uint64_t byte_offset =
            (((static_cast<std::uint64_t>(output_block) * group_count + group) *
                  w4a8_b2::kGroupSize +
              remainder) *
                 16ULL) +
            output_lane / 2U;
        const std::uint8_t packed_byte = w_packed[byte_offset];
        const std::uint8_t nibble =
            (output_lane % 2U == 0U) ? (packed_byte & 0x0FU)
                                     : ((packed_byte >> 4U) & 0x0FU);
        const std::int8_t weight = decode_w4(nibble);
        const std::uint64_t activation_index =
            static_cast<std::uint64_t>(token) * padded_k +
            group * w4a8_b2::kGroupSize + remainder;
        const std::int8_t activation = xq[activation_index];

        sum += static_cast<std::int32_t>(weight) *
               static_cast<std::int32_t>(activation);
    }

    return sum;
}

namespace {

void load_prefill_group(const std::uint8_t* w_packed, const float* sw,
                        std::uint64_t tile_group, bool enabled,
                        std::uint8_t weights[2048], float scales[32]) {
#pragma HLS INLINE off
#pragma HLS ARRAY_RESHAPE variable = weights cyclic factor = 16 dim = 1

    if (enabled) {
        load_weight_tile(w_packed, tile_group * 2048ULL, weights);
        for (std::uint32_t lane = 0; lane < 32U; ++lane) {
#pragma HLS PIPELINE II = 1
            scales[lane] = sw[tile_group * 32ULL + lane];
        }
    }
}

void compute_prefill_group(const std::uint8_t weights[2048], const float scales[32],
                           const std::int8_t activations[w4a8_b2::kMaxT][w4a8_b2::kMaxK],
                           const float token_scales[w4a8_b2::kMaxT],
                           float totals[w4a8_b2::kMaxT][32],
                           std::uint32_t t, std::uint32_t group) {
#pragma HLS INLINE off
#pragma HLS ARRAY_RESHAPE variable = weights cyclic factor = 16 dim = 1

    for (std::uint32_t token = 0; token < t; ++token) {
        std::int32_t sums[32];
#pragma HLS ARRAY_PARTITION variable = sums complete dim = 1

        w4a8_tile_group_sums(weights, &activations[token][group * 128U], sums);

        for (std::uint32_t lane = 0; lane < 32U; ++lane) {
#pragma HLS PIPELINE II = 1
            const float restored =
                (static_cast<float>(sums[lane]) * scales[lane]) * token_scales[token];
            totals[token][lane] += restored;
        }
    }
}

#ifdef B03_DOUBLE_BUFFER
void prefill_overlap(const std::uint8_t* w_packed, const float* sw,
                     std::uint64_t next_tile_group, bool has_next,
                     std::uint8_t next_weights[2048], float next_scales[32],
                     const std::uint8_t current_weights[2048], const float current_scales[32],
                     const std::int8_t activations[w4a8_b2::kMaxT][w4a8_b2::kMaxK],
                     const float token_scales[w4a8_b2::kMaxT],
                     float totals[w4a8_b2::kMaxT][32],
                     std::uint32_t t, std::uint32_t group) {
#pragma HLS INLINE off
#pragma HLS DATAFLOW

    load_prefill_group(w_packed, sw, next_tile_group, has_next, next_weights, next_scales);
    compute_prefill_group(current_weights, current_scales, activations, token_scales, totals, t, group);
}
#endif

void compute_prefill(const std::uint8_t* w_packed, const float* sw,
                     const std::int8_t* xq, const float* sx, float* y,
                     std::uint32_t t, std::uint32_t n,
                     std::uint32_t padded_n, std::uint32_t padded_k,
                     std::uint32_t group_count) {
#pragma HLS INLINE off

    // 8 x 8192 = 64 KiB，单端口 BRAM 存储。
    std::int8_t activations[w4a8_b2::kMaxT][w4a8_b2::kMaxK];
#pragma HLS BIND_STORAGE variable = activations type = ram_1p impl = bram

    float token_scales[w4a8_b2::kMaxT];
    float totals[w4a8_b2::kMaxT][32];

    std::uint8_t weights_first[2048];
#pragma HLS ARRAY_RESHAPE variable = weights_first cyclic factor = 16 dim = 1
    float scales_first[32];

#ifdef B03_DOUBLE_BUFFER
    std::uint8_t weights_second[2048];
#pragma HLS ARRAY_RESHAPE variable = weights_second cyclic factor = 16 dim = 1
    float scales_second[32];
#endif

    for (std::uint32_t token = 0; token < t; ++token) {
        token_scales[token] = sx[token];
        for (std::uint32_t input = 0; input < padded_k; ++input) {
#pragma HLS PIPELINE II = 1
            activations[token][input] = xq[static_cast<std::uint64_t>(token) * padded_k + input];
        }
    }

    for (std::uint32_t block = 0; block < padded_n / 32U; ++block) {
        for (std::uint32_t token = 0; token < t; ++token) {
            for (std::uint32_t lane = 0; lane < 32U; ++lane) {
#pragma HLS PIPELINE II = 1
                totals[token][lane] = 0.0F;
            }
        }

#ifdef B03_DOUBLE_BUFFER
        load_prefill_group(w_packed, sw, static_cast<std::uint64_t>(block) * group_count, true,
                           weights_first, scales_first);
#endif

        for (std::uint32_t group = 0; group < group_count; ++group) {
            const std::uint64_t tile_group = static_cast<std::uint64_t>(block) * group_count + group;

#ifdef B03_DOUBLE_BUFFER
            const bool has_next = group + 1U < group_count;
            if ((group & 1U) == 0U) {
                prefill_overlap(w_packed, sw, tile_group + 1ULL, has_next,
                                weights_second, scales_second,
                                weights_first, scales_first,
                                activations, token_scales, totals, t, group);
            } else {
                prefill_overlap(w_packed, sw, tile_group + 1ULL, has_next,
                                weights_first, scales_first,
                                weights_second, scales_second,
                                activations, token_scales, totals, t, group);
            }
#else
            load_prefill_group(w_packed, sw, tile_group, true, weights_first, scales_first);
            compute_prefill_group(weights_first, scales_first, activations, token_scales, totals, t, group);
#endif
        }

        for (std::uint32_t token = 0; token < t; ++token) {
            for (std::uint32_t lane = 0; lane < 32U; ++lane) {
#pragma HLS PIPELINE II = 1
                y[static_cast<std::uint64_t>(token) * padded_n + block * 32U + lane] =
                    block * 32U + lane < n ? totals[token][lane] : 0.0F;
            }
        }
    }
}

}  // namespace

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
    std::uint32_t abi_version) {
    // depth 覆盖 Qwen3-4B 剪枝版 MLP 尺寸（2560x7680 / 7680x2560，T<=8）。
#pragma HLS INTERFACE m_axi port = w_packed offset = slave bundle = gmem_w depth = 9830400 max_read_burst_length = 128 max_widen_bitwidth = 128
#pragma HLS INTERFACE m_axi port = sw offset = slave bundle = gmem_sw depth = 153600 max_read_burst_length = 32 max_widen_bitwidth = 32

#ifdef B02_AXI_X128
#pragma HLS INTERFACE m_axi port = xq offset = slave bundle = gmem_x depth = 65536 max_read_burst_length = 128 max_widen_bitwidth = 128
#else
#pragma HLS INTERFACE m_axi port = xq offset = slave bundle = gmem_x depth = 65536 max_read_burst_length = 128
#endif

#pragma HLS INTERFACE m_axi port = sx offset = slave bundle = gmem_x depth = 8
#pragma HLS INTERFACE m_axi port = y offset = slave bundle = gmem_y depth = 65536 max_write_burst_length = 32
#pragma HLS INTERFACE m_axi port = meta offset = slave bundle = gmem_meta depth = 1

#pragma HLS INTERFACE s_axilite port = w_packed bundle = control
#pragma HLS INTERFACE s_axilite port = sw bundle = control
#pragma HLS INTERFACE s_axilite port = xq bundle = control
#pragma HLS INTERFACE s_axilite port = sx bundle = control
#pragma HLS INTERFACE s_axilite port = y bundle = control
#pragma HLS INTERFACE s_axilite port = meta bundle = control
#pragma HLS INTERFACE s_axilite port = t bundle = control
#pragma HLS INTERFACE s_axilite port = n bundle = control
#pragma HLS INTERFACE s_axilite port = k bundle = control
#pragma HLS INTERFACE s_axilite port = w_bytes bundle = control
#pragma HLS INTERFACE s_axilite port = sw_bytes bundle = control
#pragma HLS INTERFACE s_axilite port = x_bytes bundle = control
#pragma HLS INTERFACE s_axilite port = sx_bytes bundle = control
#pragma HLS INTERFACE s_axilite port = y_bytes bundle = control
#pragma HLS INTERFACE s_axilite port = meta_bytes bundle = control
#pragma HLS INTERFACE s_axilite port = job_id bundle = control
#pragma HLS INTERFACE s_axilite port = abi_version bundle = control
#pragma HLS INTERFACE ap_ctrl_hs port = return
#pragma HLS INTERFACE s_axilite port = return bundle = control

    if (meta == nullptr || meta_bytes < sizeof(w4a8_b2::KernelMeta)) {
        return;
    }

    const std::uint64_t previous_completed_count = meta->hw_completed_count;

    write_meta(
        meta,
        previous_completed_count,
        job_id,
        w4a8_b2::kStatusOk,
        0U,
        0ULL,
        false);

    if (abi_version != w4a8_b2::kAbiVersion) {
        write_meta(
            meta,
            previous_completed_count,
            job_id,
            w4a8_b2::kStatusBadAbi,
            1U,
            0ULL,
            false);
        return;
    }

    if (t == 0U || t > w4a8_b2::kMaxT || n == 0U || n > w4a8_b2::kMaxN ||
        k == 0U || k > w4a8_b2::kMaxK) {
        write_meta(
            meta,
            previous_completed_count,
            job_id,
            w4a8_b2::kStatusBadDimension,
            1U,
            0ULL,
            false);
        return;
    }

    const std::uint32_t padded_k = round_up(k, w4a8_b2::kGroupSize);
    const std::uint32_t padded_n = round_up(n, w4a8_b2::kOutputTile);
    const std::uint32_t group_count = padded_k / w4a8_b2::kGroupSize;
    const std::uint64_t required_w_bytes =
        static_cast<std::uint64_t>(padded_n) * padded_k / 2ULL;
    const std::uint64_t required_sw_bytes =
        static_cast<std::uint64_t>(padded_n) * group_count * sizeof(float);
    const std::uint64_t required_x_bytes =
        static_cast<std::uint64_t>(t) * padded_k * sizeof(std::int8_t);
    const std::uint64_t required_sx_bytes =
        static_cast<std::uint64_t>(t) * sizeof(float);
    const std::uint64_t required_y_bytes =
        static_cast<std::uint64_t>(t) * padded_n * sizeof(float);

    if (w_bytes < required_w_bytes || sw_bytes < required_sw_bytes ||
        x_bytes < required_x_bytes || sx_bytes < required_sx_bytes ||
        y_bytes < required_y_bytes) {
        write_meta(
            meta,
            previous_completed_count,
            job_id,
            w4a8_b2::kStatusBadBufferLength,
            1U,
            required_w_bytes,
            false);
        return;
    }

    if (w_packed == nullptr || sw == nullptr || xq == nullptr || sx == nullptr ||
        y == nullptr) {
        write_meta(
            meta,
            previous_completed_count,
            job_id,
            w4a8_b2::kStatusNullPointer,
            1U,
            required_w_bytes,
            false);
        return;
    }

    // 4B 升级版已移除推理期 contains_invalid_w4() 全矩阵扫描；
    // 非法保留码 0x8 由打包脚本与主机加载阶段一次性校验。

    if (t > 1U) {
        compute_prefill(w_packed, sw, xq, sx, y, t, n, padded_n, padded_k, group_count);
        write_meta(meta, previous_completed_count, job_id, w4a8_b2::kStatusOk, 1U,
                   required_w_bytes, true);
        return;
    }

    std::uint8_t weight_tile[2048];
#pragma HLS ARRAY_RESHAPE variable = weight_tile cyclic factor = 16 dim = 1

#ifdef B02_CACHE_X
    std::int8_t token_activations[w4a8_b2::kMaxK];
#pragma HLS BIND_STORAGE variable = token_activations type = ram_1p impl = bram
#else
    std::int8_t activation_tile[128];
#endif

    float scale_tile[32];
    std::int32_t sums[32];
#pragma HLS ARRAY_PARTITION variable = sums complete dim = 1
    float totals[32];

    for (std::uint32_t token = 0; token < t; ++token) {
        const float token_scale = sx[token];

#ifdef B02_CACHE_X
        for (std::uint32_t input = 0; input < padded_k; ++input) {
#pragma HLS PIPELINE II = 1
            token_activations[input] = xq[static_cast<std::uint64_t>(token) * padded_k + input];
        }
#endif

        for (std::uint32_t output_block = 0; output_block < padded_n / 32U; ++output_block) {
            for (std::uint32_t lane = 0; lane < 32U; ++lane) {
#pragma HLS PIPELINE II = 1
                totals[lane] = 0.0F;
            }

            for (std::uint32_t group = 0; group < group_count; ++group) {
                const std::uint64_t tile_group =
                    static_cast<std::uint64_t>(output_block) * group_count + group;

                load_weight_tile(w_packed, tile_group * 2048ULL, weight_tile);

#ifndef B02_CACHE_X
                for (std::uint32_t input = 0; input < 128U; ++input) {
#pragma HLS PIPELINE II = 1
                    activation_tile[input] =
                        xq[static_cast<std::uint64_t>(token) * padded_k + group * 128U + input];
                }
#endif

                for (std::uint32_t lane = 0; lane < 32U; ++lane) {
#pragma HLS PIPELINE II = 1
                    scale_tile[lane] = sw[tile_group * 32ULL + lane];
                }

#ifdef B02_CACHE_X
                w4a8_tile_group_sums(weight_tile, &token_activations[group * 128U], sums);
#else
                w4a8_tile_group_sums(weight_tile, activation_tile, sums);
#endif

                for (std::uint32_t lane = 0; lane < 32U; ++lane) {
#pragma HLS PIPELINE II = 1
                    const float restored =
                        (static_cast<float>(sums[lane]) * scale_tile[lane]) * token_scale;
                    totals[lane] += restored;
                }
            }

            for (std::uint32_t lane = 0; lane < 32U; ++lane) {
#pragma HLS PIPELINE II = 1
                totals[lane] = output_block * 32U + lane < n ? totals[lane] : 0.0F;
            }

            for (std::uint32_t lane = 0; lane < 32U; ++lane) {
#pragma HLS PIPELINE II = 1
                y[static_cast<std::uint64_t>(token) * padded_n + output_block * 32U + lane] =
                    totals[lane];
            }
        }
    }

    write_meta(
        meta,
        previous_completed_count,
        job_id,
        w4a8_b2::kStatusOk,
        1U,
        required_w_bytes,
        true);
}
