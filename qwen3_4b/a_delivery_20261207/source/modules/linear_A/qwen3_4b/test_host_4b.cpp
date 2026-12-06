#include "host_contract.hpp"
#include "release_gate.hpp"
#include <cassert>
#include <iostream>
#include <vector>

int main() {
    static_assert(SP_LINEAR_MAX_NK == 8192);
    for (unsigned t : {1u, 8u}) {
        for (unsigned n : {2560u, 7680u}) {
            unsigned k = n == 2560 ? 7680 : 2560;
            a07::Layout layout{};
            assert(a07::layout(n, k, t, layout) == SP_OK);
            assert(layout.np == n && layout.kp == k && layout.w == 9830400 && layout.sw == 614400);
            assert(layout.x == t * k && layout.y == t * n * sizeof(float));
            std::vector<uint8_t> packed(layout.w, 0);
            std::vector<float> scales(layout.sw / sizeof(float), 1.f);
            assert(a07::weights(layout, packed.data(), layout.w, scales.data(), layout.sw) == SP_OK);
            for (uint8_t reserved : {0x08, 0x80}) {
                packed.back() = reserved;
                assert(a07::weights(layout, packed.data(), layout.w, scales.data(), layout.sw) == SP_NUMERIC_ERROR);
            }
            std::cout << "validated T=" << t << " N=" << n << " K=" << k << "\n";
        }
    }
    a07::Layout limit{};
    assert(a07::layout(8192,8192,8,limit) == SP_OK);
    assert(a07::layout(8193,8192,8,limit) == SP_BAD_ARGUMENT);
    assert(a07::layout(8192,8193,8,limit) == SP_BAD_ARGUMENT);
    nlohmann::json source={{"selected_build_id","0xB4040001"},{"accepted",true},{"frozen",true},
        {"production_or_A07_link_allowed",true},{"provider","B"},
        {"xo_sha256","ca261cec82e730fe1822e0c09bea321d304af3d796c394a0cfaf7cd031f8136f"}};
    nlohmann::json cfg={{"api_version",1},{"contract_sha256",a07::contract_sha},
        {"fallback","disabled"},{"backend_id","QWEN3_4B_LINEAR_V1"},{"allow_device_access",true}};
    assert(a07::release_gate(cfg,source)==SP_OK);
    source["selected_build_id"]="0xB3030002";
    assert(a07::release_gate(cfg,source)==SP_CONTRACT_MISMATCH);
    std::cout << "PC layout, reserved nibbles, bounds, build gate passed\n";
}
