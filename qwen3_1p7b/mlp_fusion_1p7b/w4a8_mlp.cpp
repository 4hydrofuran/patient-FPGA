// Qwen3-1.7B: 8 tokens share one 128-bit weight word per cycle.
#include "w4a8_mlp.hpp"

#include "mlp_postprocess.hpp"

#include <cmath>
#include <cstring>
#include <hls_streamofblocks.h>

namespace {

using namespace mlp_batch;

static_assert(kHiddenWidth == mlp::kWidth, "Postprocess row must match the MLP width");
static_assert(kModelWidth % kTile == 0 && kModelWidth % kGroup == 0,
              "kModelWidth must align to tile and group");
static_assert(kHiddenWidth % kTile == 0 && kHiddenWidth % kGroup == 0,
              "kHiddenWidth must align to tile and group");

enum Projection {
    kGate,
    kUp,
    kDown,
};

// 一个槽保存一组 128 个权重位置（16B 宽字）和 32 个配套 FP32 scale。
using GroupBlock = WeightWord[kGroup + kTile];
using GroupQueue = hls::stream_of_blocks<GroupBlock, 2>;

void load_groups(const WeightWord* weights, const float* weight_scales,
                 int group_base, int group_count, GroupQueue& queue) {
#pragma HLS INLINE off
load_groups_loop:
    for (int group = 0; group < group_count; ++group) {
#pragma HLS LOOP_TRIPCOUNT min=16 max=48
        hls::write_lock<GroupBlock> block(queue);
        const int index = group_base + group;

    load_weights:
        for (int position = 0; position < kGroup; ++position) {
#pragma HLS PIPELINE II=1
            block[position] = weights[index * kGroup + position];
        }

    load_scales:
        for (int lane = 0; lane < kTile; ++lane) {
#pragma HLS PIPELINE II=1
            const float scale = weight_scales[index * kTile + lane];
            std::uint32_t bits;
            std::memcpy(&bits, &scale, sizeof(bits));
            block[kGroup + lane] = bits;
        }
    }
}

void consume_groups(GroupQueue& queue, const std::int8_t activations[kMaxTokens][kHiddenWidth],
                    const float scales[kMaxTokens], int groups, int tokens,
                    float totals[kMaxTokens][kTile]) {
#pragma HLS INLINE off
init_totals:
    for (int lane=0; lane<kTile; ++lane) {
#pragma HLS PIPELINE II=1
        for (int t=0; t<kMaxTokens; ++t) {
#pragma HLS UNROLL
            totals[t][lane]=0.0f;
        }
    }
consume_groups_loop:
    for (int group=0; group<groups; ++group) {
#pragma HLS LOOP_TRIPCOUNT min=16 max=48
        hls::read_lock<GroupBlock> current(queue);
        const GroupBlock& block=current;
        std::int32_t sums[kMaxTokens][kTile];
#pragma HLS ARRAY_PARTITION variable=sums complete dim=0
    sum_positions:
        for (int pos=0; pos<kGroup; ++pos) {
#pragma HLS PIPELINE II=1
            const WeightWord word=block[pos];
            int decoded[kTile];
#pragma HLS ARRAY_PARTITION variable=decoded complete dim=1
            for (int lane=0; lane<kTile; ++lane) {
#pragma HLS UNROLL
                const ap_int<4> w=word.range(4*lane+3,4*lane);
                decoded[lane]=w.to_int();
            }
            for (int t=0; t<kMaxTokens; ++t) {
#pragma HLS UNROLL
                const int x = t<tokens ? activations[t][group*kGroup+pos] : 0;
                for (int lane=0; lane<kTile; ++lane) {
#pragma HLS UNROLL
                    const int dot=decoded[lane]*x;
                    sums[t][lane]=(pos==0 ? 0 : sums[t][lane])+dot;
                }
            }
        }
    restore:
        for (int lane=0; lane<kTile; ++lane) {
#pragma HLS PIPELINE II=1
            const std::uint32_t bits=block[kGroup+lane].to_uint();
            float sw;
            std::memcpy(&sw,&bits,sizeof(sw));
            for (int t=0; t<kMaxTokens; ++t) {
#pragma HLS UNROLL
                if (t<tokens)
                    totals[t][lane]+=(static_cast<float>(sums[t][lane])*sw)*scales[t];
            }
        }
    }
}

void compute_tile(const WeightWord* weights, const float* weight_scales,
                  const std::int8_t activations[kMaxTokens][kHiddenWidth],
                  const float scales[kMaxTokens], int group_base, int groups,
                  int tokens, float totals[kMaxTokens][kTile]) {
#pragma HLS INLINE off
#pragma HLS DATAFLOW
    GroupQueue queue;
    load_groups(weights, weight_scales, group_base, groups, queue);
    consume_groups(queue, activations, scales, groups, tokens, totals);
}

} // namespace

extern "C" void w4a8_mlp(
    const mlp_batch::WeightWord weights[mlp_batch::kProjectionCount * mlp_batch::kWeightWords],
    const float weight_scales[mlp_batch::kProjectionCount * mlp_batch::kScaleCount],
    const std::int8_t input[mlp_batch::kMaxTokens * mlp_batch::kModelWidth],
    const float input_scales[mlp_batch::kMaxTokens], std::uint32_t token_count,
    float output[mlp_batch::kMaxTokens * mlp_batch::kModelWidth],
    std::uint32_t status[1]) {
#pragma HLS INTERFACE m_axi port=weights offset=slave bundle=gmem_w depth=1179648 max_read_burst_length=128 max_widen_bitwidth=128
#pragma HLS INTERFACE m_axi port=weight_scales offset=slave bundle=gmem_sw depth=294912 max_read_burst_length=32 max_widen_bitwidth=32
#pragma HLS INTERFACE m_axi port=input offset=slave bundle=gmem_x depth=16384 max_widen_bitwidth=128
#pragma HLS INTERFACE m_axi port=input_scales offset=slave bundle=gmem_x depth=8 max_widen_bitwidth=128
#pragma HLS INTERFACE m_axi port=output offset=slave bundle=gmem_y depth=16384 max_write_burst_length=32
#pragma HLS INTERFACE m_axi port=status offset=slave bundle=gmem_y depth=1
#pragma HLS INTERFACE s_axilite port=weights bundle=control
#pragma HLS INTERFACE s_axilite port=weight_scales bundle=control
#pragma HLS INTERFACE s_axilite port=input bundle=control
#pragma HLS INTERFACE s_axilite port=input_scales bundle=control
#pragma HLS INTERFACE s_axilite port=token_count bundle=control
#pragma HLS INTERFACE s_axilite port=output bundle=control
#pragma HLS INTERFACE s_axilite port=status bundle=control
#pragma HLS INTERFACE ap_ctrl_hs port=return
#pragma HLS INTERFACE s_axilite port=return bundle=control

    if (token_count == 0 || token_count > kMaxTokens) {
        status[0] = kInvalidTokenCount;
        return;
    }
    const int tokens = static_cast<int>(token_count);

    std::int8_t activations[kMaxTokens][kHiddenWidth];
#pragma HLS BIND_STORAGE variable=activations type=ram_1p impl=bram

    float gate_product[kMaxTokens][kHiddenWidth];
#pragma HLS BIND_STORAGE variable=gate_product type=ram_t2p impl=uram

    float totals[kMaxTokens][kTile];
    float scales[kMaxTokens];
    float absmax[kMaxTokens];

#pragma HLS ARRAY_PARTITION variable=activations complete dim=1
#pragma HLS ARRAY_PARTITION variable=scales complete dim=1
#pragma HLS ARRAY_PARTITION variable=totals complete dim=1
    for (int t=0; t<kMaxTokens; ++t) {
#pragma HLS UNROLL
        scales[t]=0.0f;
    }
load_tokens:
    for (int token = 0; token < tokens; ++token) {
#pragma HLS LOOP_TRIPCOUNT min=1 max=8
        const float scale = input_scales[token];
        if (!std::isfinite(scale) || scale <= 0.0f) {
            status[0] = kInvalidInputScale;
            return;
        }
        scales[token] = scale;
        absmax[token] = 0.0f;
    load_input:
        for (int index = 0; index < kModelWidth; ++index) {
#pragma HLS PIPELINE II=1
            activations[token][index] = input[token * kModelWidth + index];
        }
    }

projections:
    for (int projection = kGate; projection <= kDown; ++projection) {
#pragma HLS UNROLL off
        const bool down = projection == kDown;
        const int tiles = (down ? kModelWidth : kHiddenWidth) / kTile;
        const int groups = (down ? kHiddenWidth : kModelWidth) / kGroup;
        const int first_group = projection * (kScaleCount / kTile);

    output_tiles:
        for (int tile = 0; tile < tiles; ++tile) {
#pragma HLS LOOP_TRIPCOUNT min=64 max=192
            compute_tile(weights, weight_scales, activations, scales,
                         first_group + tile * groups, groups, tokens, totals);

            const int base = tile * kTile;
        store_tokens:
            for (int token = 0; token < tokens; ++token) {
#pragma HLS LOOP_TRIPCOUNT min=1 max=8
                if (projection == kGate) {
                save_gate:
                    for (int lane = 0; lane < kTile; ++lane) {
#pragma HLS PIPELINE II=1
                        gate_product[token][base + lane] = totals[token][lane];
                    }
                } else if (projection == kUp) {
                    float* gate_tile = &gate_product[token][base];
                    if (mlp::accumulate_swiglu(gate_tile, totals[token], gate_tile, kTile,
                                               absmax[token]) != mlp::kOk) {
                        status[0] = kNonFiniteSwiGLU;
                        return;
                    }
                } else {
                write_down:
                    for (int lane = 0; lane < kTile; ++lane) {
#pragma HLS PIPELINE II=1
                        output[token * kModelWidth + base + lane] = totals[token][lane];
                    }
                }
            }
        }

        if (projection == kUp) {
        quantize_tokens:
            for (int token = 0; token < tokens; ++token) {
#pragma HLS LOOP_TRIPCOUNT min=1 max=8
                if (mlp::quantize_row(gate_product[token], absmax[token],
                                      activations[token], scales[token]) != mlp::kOk) {
                    status[0] = kInvalidDownScale;
                    return;
                }
            }
        }
    }
    status[0] = kOk;
}
