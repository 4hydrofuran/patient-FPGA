// 4B 适配版 W4A8 线性核 C 仿真测试台：
// 覆盖 Qwen3-4B 剪枝版 MLP 全部目标形状（2560x7680、7680x2560，T=1 与 T=8），
// 以及非对齐尾部清零、ABI/维度/缓冲长度/空指针错误码与 KernelMeta 计数校验。

#include "w4a8_linear_v1.hpp"

#include <cmath>
#include <cstdint>
#include <cstring>
#include <iostream>
#include <string>
#include <vector>

namespace {

std::uint32_t round_up(std::uint32_t v, std::uint32_t tile) {
    return ((v + tile - 1U) / tile) * tile;
}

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

// 生成合法 W4 nibble（-7..7，绝不产生保留码 0x8）。
std::uint8_t random_w4_nibble(std::uint32_t& rng) {
    const int val = static_cast<int>(xorshift32(rng) % 15U) - 7;
    return static_cast<std::uint8_t>(val & 0x0F);
}

std::int8_t decode_w4_ref(std::uint8_t nibble) {
    return (nibble < 8U) ? static_cast<std::int8_t>(nibble)
                         : static_cast<std::int8_t>(static_cast<int>(nibble) - 16);
}

void compute_ref(
    const std::vector<std::uint8_t>& w_packed,
    const std::vector<float>& sw,
    const std::vector<std::int8_t>& xq,
    const std::vector<float>& sx,
    std::vector<float>& y_ref,
    std::uint32_t t,
    std::uint32_t n,
    std::uint32_t k) {
    const std::uint32_t padded_k = round_up(k, w4a8_b2::kGroupSize);
    const std::uint32_t padded_n = round_up(n, w4a8_b2::kOutputTile);
    const std::uint32_t group_count = padded_k / w4a8_b2::kGroupSize;
    y_ref.assign(static_cast<std::size_t>(t) * padded_n, 0.0F);

    for (std::uint32_t tok = 0; tok < t; ++tok) {
        const float tok_s = sx[tok];
        for (std::uint32_t block = 0; block < padded_n / 32U; ++block) {
            for (std::uint32_t lane = 0; lane < 32U; ++lane) {
                const std::uint32_t out_idx = block * 32U + lane;
                if (out_idx >= n) {
                    y_ref[static_cast<std::size_t>(tok) * padded_n + out_idx] = 0.0F;
                    continue;
                }
                float acc = 0.0F;
                for (std::uint32_t g = 0; g < group_count; ++g) {
                    const std::uint64_t tile_group =
                        static_cast<std::uint64_t>(block) * group_count + g;
                    const std::uint64_t tile_base = tile_group * 2048ULL;
                    std::int32_t sum = 0;
                    for (std::uint32_t r = 0; r < 128U; ++r) {
                        const std::uint8_t byte = w_packed[tile_base + r * 16ULL + lane / 2U];
                        const std::uint8_t nibble = (byte >> ((lane & 1U) * 4U)) & 0x0FU;
                        const std::int32_t w = static_cast<std::int32_t>(decode_w4_ref(nibble));
                        const std::int32_t a = static_cast<std::int32_t>(
                            xq[static_cast<std::size_t>(tok) * padded_k + g * 128U + r]);
                        sum += w * a;
                    }
                    const float w_scale = sw[tile_group * 32ULL + lane];
                    const float restored = (static_cast<float>(sum) * w_scale) * tok_s;
                    acc += restored;
                }
                y_ref[static_cast<std::size_t>(tok) * padded_n + out_idx] = acc;
            }
        }
    }
}

bool run_shape_case(const std::string& label, std::uint32_t t, std::uint32_t n, std::uint32_t k,
                    std::uint32_t seed, std::uint64_t& completed_count, std::uint64_t job_id) {
    const std::uint32_t padded_k = round_up(k, w4a8_b2::kGroupSize);
    const std::uint32_t padded_n = round_up(n, w4a8_b2::kOutputTile);
    const std::uint32_t group_count = padded_k / w4a8_b2::kGroupSize;

    const std::uint64_t w_bytes = static_cast<std::uint64_t>(padded_n) * padded_k / 2ULL;
    const std::uint64_t sw_count = static_cast<std::uint64_t>(padded_n) * group_count;
    const std::uint64_t sw_bytes = sw_count * sizeof(float);
    const std::uint64_t x_count = static_cast<std::uint64_t>(t) * padded_k;
    const std::uint64_t x_bytes = x_count * sizeof(std::int8_t);
    const std::uint64_t sx_bytes = static_cast<std::uint64_t>(t) * sizeof(float);
    const std::uint64_t y_count = static_cast<std::uint64_t>(t) * padded_n;
    const std::uint64_t y_bytes = y_count * sizeof(float);

    std::uint32_t rng = seed;
    std::vector<std::uint8_t> w_packed(w_bytes);
    for (std::uint64_t i = 0; i < w_bytes; ++i) {
        const std::uint8_t lo = random_w4_nibble(rng);
        const std::uint8_t hi = random_w4_nibble(rng);
        w_packed[i] = static_cast<std::uint8_t>(lo | (hi << 4U));
    }

    std::vector<float> sw(sw_count);
    for (std::uint64_t i = 0; i < sw_count; ++i) {
        const int m = static_cast<int>(xorshift32(rng) % 200U) + 1;
        sw[i] = static_cast<float>(m) * 1.25e-4F;
    }

    std::vector<std::int8_t> xq(x_count);
    for (std::uint64_t i = 0; i < x_count; ++i) {
        const int v = static_cast<int>(xorshift32(rng) % 255U) - 127;
        xq[i] = static_cast<std::int8_t>(v);
    }

    std::vector<float> sx(t);
    for (std::uint32_t i = 0; i < t; ++i) {
        const int m = static_cast<int>(xorshift32(rng) % 100U) + 1;
        sx[i] = static_cast<float>(m) * 2.5e-3F;
    }

    std::vector<float> y_dut(y_count, -999.0F);
    std::vector<float> y_ref;
    compute_ref(w_packed, sw, xq, sx, y_ref, t, n, k);

    w4a8_b2::KernelMeta meta{};
    meta.hw_completed_count = completed_count;

    w4a8_linear_v1(
        w_packed.data(), sw.data(), xq.data(), sx.data(), y_dut.data(), &meta,
        t, n, k, w_bytes, sw_bytes, x_bytes, sx_bytes, y_bytes,
        sizeof(meta), job_id, w4a8_b2::kAbiVersion);

    if (meta.abi_magic != w4a8_b2::kAbiMagic ||
        meta.kernel_build_id != w4a8_b2::kKernelBuildId ||
        meta.job_id != job_id ||
        meta.status != w4a8_b2::kStatusOk ||
        meta.done != 1U ||
        meta.hw_completed_count != completed_count + 1ULL ||
        meta.algorithm_weight_bytes != w_bytes) {
        std::cerr << "[FAIL] " << label << ": meta mismatch (status=" << meta.status
                  << ", build_id=0x" << std::hex << meta.kernel_build_id << std::dec
                  << ", completed=" << meta.hw_completed_count << ")\n";
        return false;
    }
    completed_count = meta.hw_completed_count;

    for (std::uint64_t i = 0; i < y_count; ++i) {
        if (float_bits(y_dut[i]) != float_bits(y_ref[i])) {
            std::cerr << "[FAIL] " << label << ": bit mismatch at index " << i
                      << " dut=" << y_dut[i] << " ref=" << y_ref[i] << "\n";
            return false;
        }
    }

    std::cout << "[PASS] " << label << " (T=" << t << ", N=" << n << ", K=" << k
              << ", outputs=" << y_count << ", bit-exact)\n";
    return true;
}

bool run_error_cases(std::uint64_t completed_count) {
    std::vector<std::uint8_t> w(2048, 0);
    std::vector<float> sw(32, 1.0F);
    std::vector<std::int8_t> xq(128, 1);
    std::vector<float> sx(1, 1.0F);
    std::vector<float> y(32, 0.0F);
    w4a8_b2::KernelMeta meta{};
    meta.hw_completed_count = completed_count;

    // 1. Bad ABI
    w4a8_linear_v1(w.data(), sw.data(), xq.data(), sx.data(), y.data(), &meta,
                   1, 32, 128, 2048, 128, 128, 4, 128, sizeof(meta), 901, 99);
    if (meta.status != w4a8_b2::kStatusBadAbi || meta.hw_completed_count != completed_count) {
        std::cerr << "[FAIL] BadAbi check\n";
        return false;
    }

    // 2. Bad dimension (N > 8192)
    w4a8_linear_v1(w.data(), sw.data(), xq.data(), sx.data(), y.data(), &meta,
                   1, 8193, 128, 2048, 128, 128, 4, 128, sizeof(meta), 902, w4a8_b2::kAbiVersion);
    if (meta.status != w4a8_b2::kStatusBadDimension || meta.hw_completed_count != completed_count) {
        std::cerr << "[FAIL] BadDimension N>8192 check\n";
        return false;
    }

    // 3. Bad dimension (K > 8192)
    w4a8_linear_v1(w.data(), sw.data(), xq.data(), sx.data(), y.data(), &meta,
                   1, 32, 8193, 2048, 128, 128, 4, 128, sizeof(meta), 903, w4a8_b2::kAbiVersion);
    if (meta.status != w4a8_b2::kStatusBadDimension || meta.hw_completed_count != completed_count) {
        std::cerr << "[FAIL] BadDimension K>8192 check\n";
        return false;
    }

    // 4. Bad buffer length
    w4a8_linear_v1(w.data(), sw.data(), xq.data(), sx.data(), y.data(), &meta,
                   1, 32, 128, 1024, 128, 128, 4, 128, sizeof(meta), 904, w4a8_b2::kAbiVersion);
    if (meta.status != w4a8_b2::kStatusBadBufferLength || meta.hw_completed_count != completed_count) {
        std::cerr << "[FAIL] BadBufferLength check\n";
        return false;
    }

    // 5. Null pointer
    w4a8_linear_v1(nullptr, sw.data(), xq.data(), sx.data(), y.data(), &meta,
                   1, 32, 128, 2048, 128, 128, 4, 128, sizeof(meta), 905, w4a8_b2::kAbiVersion);
    if (meta.status != w4a8_b2::kStatusNullPointer || meta.hw_completed_count != completed_count) {
        std::cerr << "[FAIL] NullPointer check\n";
        return false;
    }

    std::cout << "[PASS] error status checks (BadAbi, BadDimension, BadBufferLength, NullPointer)\n";
    return true;
}

}  // namespace

int main() {
    std::uint64_t completed = 10ULL;

    bool ok = true;
    ok &= run_shape_case("qwen3_4b_gate_up_t1", 1, 7680, 2560, 0x1001U, completed, 1);
    ok &= run_shape_case("qwen3_4b_gate_up_t8", 8, 7680, 2560, 0x1002U, completed, 2);
    ok &= run_shape_case("qwen3_4b_down_t1", 1, 2560, 7680, 0x1003U, completed, 3);
    ok &= run_shape_case("qwen3_4b_down_t8", 8, 2560, 7680, 0x1004U, completed, 4);
    ok &= run_shape_case("tail_pad_t3", 3, 50, 150, 0x1005U, completed, 5);
    ok &= run_error_cases(completed);

    if (!ok) {
        std::cerr << "OVERALL: FAIL\n";
        return 1;
    }
    std::cout << "OVERALL: PASS (build_id=0x" << std::hex << w4a8_b2::kKernelBuildId
              << std::dec << ", completed=" << completed << ")\n";
    return 0;
}
