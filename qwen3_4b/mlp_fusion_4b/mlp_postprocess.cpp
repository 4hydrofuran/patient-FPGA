#include "mlp_postprocess.hpp"

#include <cmath>

namespace mlp {

Status accumulate_swiglu(const float* gate, const float* up, float* product,
                         int count, float& absmax) {
    for (int i = 0; i < count; ++i) {
        const float gate_value = gate[i];
        const float up_value = up[i];
        if (!std::isfinite(gate_value) || !std::isfinite(up_value)) {
            return kNonFinite;
        }

        const float silu = gate_value / (1.0f + std::exp(-gate_value));
        const float value = silu * up_value;
        if (!std::isfinite(value)) {
            return kNonFinite;
        }

        product[i] = value;
        const float magnitude = std::fabs(value);
        if (magnitude > absmax) {
            absmax = magnitude;
        }
    }
    return kOk;
}

Status quantize_row(const float product[kWidth], float absmax,
                    std::int8_t output[kWidth], float& scale) {
    const float row_scale = absmax == 0.0f ? 1.0f : absmax / 127.0f;
    if (!std::isfinite(row_scale) || row_scale <= 0.0f) {
        return kInvalidScale;
    }

    for (int i = 0; i < kWidth; ++i) {
        const float normalized = product[i] / row_scale;
        if (!std::isfinite(normalized)) {
            return kNonFinite;
        }

        const float magnitude = std::fabs(normalized);
        const float clipped = magnitude > 127.0f ? 127.0f : magnitude;
        int rounded = static_cast<int>(clipped);
        const float fraction = clipped - static_cast<float>(rounded);
        if (fraction > 0.5f || (fraction == 0.5f && (rounded & 1) != 0)) {
            ++rounded;
        }
        output[i] = static_cast<std::int8_t>(normalized < 0.0f ? -rounded : rounded);
    }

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
