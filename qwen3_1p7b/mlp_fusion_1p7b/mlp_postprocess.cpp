#include "mlp_postprocess.hpp"

#include <cmath>
#include <cstring>

namespace mlp {

Status accumulate_swiglu(const float* gate, const float* up, float* product,
                         int count, float& absmax) {
#pragma HLS INLINE
    // Positive IEEE-754 magnitudes have the same ordering as unsigned bits.
    std::uint32_t peak;
    std::memcpy(&peak,&absmax,sizeof(peak));
    bool bad=false;
swiglu_elements:
    for (int i = 0; i < count; ++i) {
#pragma HLS PIPELINE II=1
#pragma HLS LOOP_TRIPCOUNT min=32 max=32
        const float gate_value = gate[i];
        const float up_value = up[i];
        const float silu = gate_value / (1.0f + std::exp(-gate_value));
        const float value = silu * up_value;
        bad |= !std::isfinite(gate_value) || !std::isfinite(up_value) || !std::isfinite(value);
        product[i]=value;
        std::uint32_t bits;
        std::memcpy(&bits,&value,sizeof(bits));
        const std::uint32_t mag=bits & 0x7fffffffU;
        if (mag>peak) peak=mag;
    }
    std::memcpy(&absmax,&peak,sizeof(peak));
    return bad ? kNonFinite : kOk;
}

Status quantize_row(const float product[kWidth], float absmax,
                    std::int8_t output[kWidth], float& scale) {
#pragma HLS INLINE
    const float row_scale = absmax == 0.0f ? 1.0f : absmax / 127.0f;
    if (!std::isfinite(row_scale) || row_scale <= 0.0f) {
        return kInvalidScale;
    }

    bool bad=false;
quantize_elements:
    for (int i = 0; i < kWidth; ++i) {
#pragma HLS PIPELINE II=1
        const float normalized = product[i] / row_scale;
        const bool valid=std::isfinite(normalized);
        bad |= !valid;

        const float magnitude = valid ? std::fabs(normalized) : 0.0f;
        const float clipped = magnitude > 127.0f ? 127.0f : magnitude;
        int rounded = static_cast<int>(clipped);
        const float fraction = clipped - static_cast<float>(rounded);
        if (fraction > 0.5f || (fraction == 0.5f && (rounded & 1) != 0)) {
            ++rounded;
        }
        output[i] = static_cast<std::int8_t>(normalized < 0.0f ? -rounded : rounded);
    }

    if (bad) return kNonFinite;
    scale = row_scale;
    return kOk;
}

} // namespace mlp

extern "C" int mlp_postprocess_row(const float gate[mlp::kWidth],
                                   const float up[mlp::kWidth],
                                   std::int8_t output[mlp::kWidth],
                                   float scale[1]) {
    float product[mlp::kWidth];
    float absmax = 0.0f;
    const mlp::Status status =
        mlp::accumulate_swiglu(gate, up, product, mlp::kWidth, absmax);
    if (status != mlp::kOk) {
        return status;
    }
    return mlp::quantize_row(product, absmax, output, scale[0]);
}
