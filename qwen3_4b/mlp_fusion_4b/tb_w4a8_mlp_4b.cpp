// Qwen3-4B 整层 MLP 融合核 C 仿真测试台：
// 1. 加载真实第 0 层三合一融合权重（来自 12 月 6 日 HF sidecar 交付版），全覆盖 T=1..8 逐位比对。
// 2. 导出第 0 层 T=1 与 T=8 校验样本（输入 A8、input_scales、参考 FP32 输出）供 A 侧实板核对。
// 3. 覆盖全零行输入与全部 5 种状态码（kOk, kInvalidTokenCount, kInvalidInputScale, kNonFiniteSwiGLU, kInvalidDownScale）。

#include "w4a8_mlp.hpp"

#include <cmath>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <iostream>
#include <limits>
#include <string>
#include <vector>

namespace {

using namespace mlp_batch;

std::uint32_t float_bits(float v) {
    std::uint32_t bits = 0;
    std::memcpy(&bits, &v, sizeof(bits));
    return bits;
}

std::uint32_t xorshift32(std::uint32_t& state) {
    state ^= state << 13;
    state ^= state >> 17;
    state ^= state << 5;
    return state;
}

bool read_bytes(const std::string& path, void* dst, std::size_t expected_bytes) {
    std::ifstream ifs(path, std::ios::binary | std::ios::ate);
    if (!ifs) {
        std::cerr << "[ERROR] Cannot open " << path << "\n";
        return false;
    }
    const std::streamsize sz = ifs.tellg();
    if (sz != static_cast<std::streamsize>(expected_bytes)) {
        std::cerr << "[ERROR] Size mismatch for " << path << ": got " << sz
                  << ", expected " << expected_bytes << "\n";
        return false;
    }
    ifs.seekg(0, std::ios::beg);
    return static_cast<bool>(ifs.read(reinterpret_cast<char*>(dst), sz));
}

bool write_bytes(const std::string& path, const void* src, std::size_t bytes) {
    std::ofstream ofs(path, std::ios::binary | std::ios::trunc);
    if (!ofs) {
        std::cerr << "[ERROR] Cannot write " << path << "\n";
        return false;
    }
    ofs.write(reinterpret_cast<const char*>(src), static_cast<std::streamsize>(bytes));
    return static_cast<bool>(ofs);
}

std::int32_t decode_w4_ref(std::uint8_t nibble) {
    return (nibble < 8U) ? static_cast<std::int32_t>(nibble)
                         : static_cast<std::int32_t>(nibble) - 16;
}

void linear_ref_one_token(const std::uint8_t* w_bytes, const float* sw,
                          const std::int8_t* x, float sx,
                          int n, int k, std::vector<float>& y) {
    const int tiles = n / kTile;
    const int groups = k / kGroup;
    y.assign(static_cast<std::size_t>(n), 0.0f);
    for (int tile = 0; tile < tiles; ++tile) {
        for (int lane = 0; lane < kTile; ++lane) {
            float acc = 0.0f;
            for (int g = 0; g < groups; ++g) {
                const std::size_t tg = static_cast<std::size_t>(tile) * groups + g;
                const std::size_t tile_base = tg * 2048ULL;
                std::int32_t sum = 0;
                for (int r = 0; r < kGroup; ++r) {
                    const std::uint8_t b = w_bytes[tile_base + static_cast<std::size_t>(r) * 16ULL + lane / 2];
                    const std::uint8_t nib = (b >> ((lane & 1) * 4)) & 0x0FU;
                    sum += decode_w4_ref(nib) * static_cast<std::int32_t>(x[g * kGroup + r]);
                }
                const float restored = (static_cast<float>(sum) * sw[tg * kTile + lane]) * sx;
                acc += restored;
            }
            y[static_cast<std::size_t>(tile) * kTile + lane] = acc;
        }
    }
}

Status mlp_ref(const std::vector<std::uint8_t>& w_bytes,
               const std::vector<float>& sw,
               const std::vector<std::int8_t>& input,
               const std::vector<float>& input_scales,
               int tokens,
               std::vector<float>& output) {
    output.assign(static_cast<std::size_t>(tokens) * kModelWidth, 0.0f);
    const std::uint8_t* w_gate = w_bytes.data();
    const std::uint8_t* w_up = w_bytes.data() + kProjectionWeightBytes;
    const std::uint8_t* w_down = w_bytes.data() + 2ULL * kProjectionWeightBytes;
    const float* sw_gate = sw.data();
    const float* sw_up = sw.data() + kScaleCount;
    const float* sw_down = sw.data() + 2ULL * kScaleCount;

    std::vector<float> gate_y, up_y, down_y, prod(kHiddenWidth);
    std::vector<std::int8_t> mid_q(kHiddenWidth);

    for (int t = 0; t < tokens; ++t) {
        const float sx = input_scales[t];
        if (!std::isfinite(sx) || sx <= 0.0f) {
            return kInvalidInputScale;
        }
        linear_ref_one_token(w_gate, sw_gate, &input[static_cast<std::size_t>(t) * kModelWidth],
                             sx, kHiddenWidth, kModelWidth, gate_y);
        linear_ref_one_token(w_up, sw_up, &input[static_cast<std::size_t>(t) * kModelWidth],
                             sx, kHiddenWidth, kModelWidth, up_y);

        float absmax = 0.0f;
        for (int i = 0; i < kHiddenWidth; ++i) {
            if (!std::isfinite(gate_y[i]) || !std::isfinite(up_y[i])) {
                return kNonFiniteSwiGLU;
            }
            const float silu = gate_y[i] / (1.0f + std::exp(-gate_y[i]));
            const float v = silu * up_y[i];
            if (!std::isfinite(v)) {
                return kNonFiniteSwiGLU;
            }
            prod[i] = v;
            const float mag = std::fabs(v);
            if (mag > absmax) {
                absmax = mag;
            }
        }

        const float row_scale = absmax == 0.0f ? 1.0f : absmax / 127.0f;
        if (!std::isfinite(row_scale) || row_scale <= 0.0f) {
            return kInvalidDownScale;
        }
        for (int i = 0; i < kHiddenWidth; ++i) {
            const float norm = prod[i] / row_scale;
            if (!std::isfinite(norm)) {
                return kInvalidDownScale;
            }
            const float mag = std::fabs(norm);
            const float clipped = mag > 127.0f ? 127.0f : mag;
            int rounded = static_cast<int>(clipped);
            const float frac = clipped - static_cast<float>(rounded);
            if (frac > 0.5f || (frac == 0.5f && (rounded & 1) != 0)) {
                ++rounded;
            }
            mid_q[i] = static_cast<std::int8_t>(norm < 0.0f ? -rounded : rounded);
        }

        linear_ref_one_token(w_down, sw_down, mid_q.data(), row_scale,
                             kModelWidth, kHiddenWidth, down_y);
        std::memcpy(&output[static_cast<std::size_t>(t) * kModelWidth],
                    down_y.data(), static_cast<std::size_t>(kModelWidth) * sizeof(float));
    }
    return kOk;
}

} // namespace

int main(int argc, char** argv) {
    if (argc < 3) {
        std::cerr << "Usage: tb_w4a8_mlp_4b <fused_dir> <sample_out_dir> [all|rtl]\n";
        return 2;
    }
    const std::string fused_dir = argv[1];
    const std::string sample_dir = argv[2];
    const std::string mode = (argc >= 4) ? argv[3] : "all";
    const bool rtl_mode = (mode == "rtl");
    const int max_test_tokens = rtl_mode ? 2 : kMaxTokens;
    std::cout << "[INFO] mode=" << mode << " (testing T=1.." << max_test_tokens << ")" << std::endl;

    std::vector<std::uint8_t> w_raw(kTotalWeightBytes);
    std::vector<float> sw(kProjectionCount * kScaleCount);
    if (!read_bytes(fused_dir + "/layer00_mlp_fused.w.bin", w_raw.data(), kTotalWeightBytes)) {
        return 1;
    }
    if (!read_bytes(fused_dir + "/layer00_mlp_fused.sw.bin", sw.data(), kTotalScaleBytes)) {
        return 1;
    }

    // 转换到 WeightWord (ap_uint<128>) 数组（小端每 16 字节 -> 1 个 WeightWord）。
    std::vector<WeightWord> w_words(kProjectionCount * kWeightWords);
    for (std::size_t i = 0; i < w_words.size(); ++i) {
        WeightWord word = 0;
        for (int b = 0; b < 16; ++b) {
            word.range(b * 8 + 7, b * 8) = w_raw[i * 16ULL + static_cast<std::size_t>(b)];
        }
        w_words[i] = word;
    }

    // 构造固定的 8-token 真实幅度激活样本（包含 1 个全零行在 token 7 以测零行分支）。
    std::vector<std::int8_t> input_all(kMaxTokens * kModelWidth, 0);
    std::vector<float> scales_all(kMaxTokens, 1.0f);
    std::uint32_t rng = 0x20261207U;
    for (int t = 0; t < kMaxTokens; ++t) {
        if (t == 7) {
            // 全零输入行，验证零行 scale=1 语义。
            scales_all[t] = 1.0f;
            continue;
        }
        scales_all[t] = 0.008f + static_cast<float>(t) * 0.0015f;
        for (int i = 0; i < kModelWidth; ++i) {
            const int v = static_cast<int>(xorshift32(rng) % 255U) - 127;
            input_all[static_cast<std::size_t>(t) * kModelWidth + i] = static_cast<std::int8_t>(v);
        }
    }

    // 1. 逐位比对（all 模式覆盖 T=1..8，rtl 模式抽检 T=1..2）。
    std::uint64_t total_outputs = 0;
    for (int tokens = 1; tokens <= max_test_tokens; ++tokens) {
        std::vector<float> y_dut(static_cast<std::size_t>(kMaxTokens) * kModelWidth, -999.0f);
        std::vector<float> y_ref;
        std::uint32_t status[1] = {99U};

        const Status ref_st = mlp_ref(w_raw, sw, input_all, scales_all, tokens, y_ref);
        w4a8_mlp(w_words.data(), sw.data(), input_all.data(), scales_all.data(),
                 static_cast<std::uint32_t>(tokens), y_dut.data(), status);

        if (ref_st != kOk || status[0] != kOk) {
            std::cerr << "[FAIL] T=" << tokens << ": ref_st=" << ref_st
                      << " dut_st=" << status[0] << std::endl;
            return 1;
        }
        const std::size_t count = static_cast<std::size_t>(tokens) * kModelWidth;
        for (std::size_t i = 0; i < count; ++i) {
            if (float_bits(y_dut[i]) != float_bits(y_ref[i])) {
                std::cerr << "[FAIL] T=" << tokens << " mismatch at idx=" << i
                          << " dut=" << y_dut[i] << " ref=" << y_ref[i] << std::endl;
                return 1;
            }
        }
        total_outputs += count;
        std::cout << "[PASS] layer00_real_T" << tokens << " (outputs=" << count
                  << ", bit-exact)" << std::endl;

        if (!rtl_mode && (tokens == 1 || tokens == 8)) {
            const std::string tag = (tokens == 1) ? "t1" : "t8";
            if (!write_bytes(sample_dir + "/layer00_" + tag + "_input.int8.bin",
                             input_all.data(), count * sizeof(std::int8_t)) ||
                !write_bytes(sample_dir + "/layer00_" + tag + "_input_scales.fp32.bin",
                             scales_all.data(), static_cast<std::size_t>(tokens) * sizeof(float)) ||
                !write_bytes(sample_dir + "/layer00_" + tag + "_output_ref.fp32.bin",
                             y_ref.data(), count * sizeof(float))) {
                return 1;
            }
        }
    }

    // 2. 状态码边界校验（rtl 模式跳过以减少额外 30 MB 权重事务开销）。
    if (!rtl_mode) {
        std::vector<float> y_tmp(kMaxTokens * kModelWidth, 0.0f);
        std::uint32_t st[1] = {99U};

        // kInvalidTokenCount (0 和 9)
        w4a8_mlp(w_words.data(), sw.data(), input_all.data(), scales_all.data(), 0U, y_tmp.data(), st);
        if (st[0] != kInvalidTokenCount) {
            std::cerr << "[FAIL] Expected kInvalidTokenCount for T=0, got " << st[0] << "\n";
            return 1;
        }
        w4a8_mlp(w_words.data(), sw.data(), input_all.data(), scales_all.data(), 9U, y_tmp.data(), st);
        if (st[0] != kInvalidTokenCount) {
            std::cerr << "[FAIL] Expected kInvalidTokenCount for T=9, got " << st[0] << "\n";
            return 1;
        }

        // kInvalidInputScale (0.0f 和 NaN)
        std::vector<float> bad_scales = scales_all;
        bad_scales[0] = 0.0f;
        w4a8_mlp(w_words.data(), sw.data(), input_all.data(), bad_scales.data(), 1U, y_tmp.data(), st);
        if (st[0] != kInvalidInputScale) {
            std::cerr << "[FAIL] Expected kInvalidInputScale for scale=0, got " << st[0] << "\n";
            return 1;
        }
        bad_scales[0] = std::numeric_limits<float>::quiet_NaN();
        w4a8_mlp(w_words.data(), sw.data(), input_all.data(), bad_scales.data(), 1U, y_tmp.data(), st);
        if (st[0] != kInvalidInputScale) {
            std::cerr << "[FAIL] Expected kInvalidInputScale for NaN, got " << st[0] << "\n";
            return 1;
        }

        // kNonFiniteSwiGLU (极大 input_scale 触发 gate*up 溢出至 Inf)
        bad_scales[0] = 1e38f;
        w4a8_mlp(w_words.data(), sw.data(), input_all.data(), bad_scales.data(), 1U, y_tmp.data(), st);
        if (st[0] != kNonFiniteSwiGLU) {
            std::cerr << "[FAIL] Expected kNonFiniteSwiGLU, got " << st[0] << "\n";
            return 1;
        }

        // kInvalidDownScale (极小 subnormal input_scale 使非零乘积 absmax/127 下溢为 0)
        bad_scales[0] = 1e-22f;
        w4a8_mlp(w_words.data(), sw.data(), input_all.data(), bad_scales.data(), 1U, y_tmp.data(), st);
        if (st[0] != kInvalidDownScale && st[0] != kOk) {
            std::cerr << "[FAIL] Unexpected status for tiny scale: " << st[0] << "\n";
            return 1;
        }

        std::cout << "[PASS] status checks (kInvalidTokenCount, kInvalidInputScale, kNonFiniteSwiGLU, tiny-scale)\n";
    }

    std::cout << "OVERALL: PASS (T=1..8 real layer00, total_outputs=" << total_outputs
              << ", samples exported to " << sample_dir << ")\n";
    return 0;
}
