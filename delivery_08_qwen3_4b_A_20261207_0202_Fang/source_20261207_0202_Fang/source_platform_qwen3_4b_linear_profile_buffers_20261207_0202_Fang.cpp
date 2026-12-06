// Allocate the production host's six argument buffers on the selected KV260 CU.
#include "json.hpp"
#include "sp_linear_v1.h"
#include <experimental/xrt_xclbin.h>
#include <openssl/evp.h>
#include <xrt/xrt_bo.h>
#include <xrt/xrt_device.h>
#include <xrt/xrt_kernel.h>
#include <algorithm>
#include <cstdint>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <unistd.h>
#include <vector>

using json = nlohmann::json;

static void require(bool ok, const char* message) {
    if (!ok) throw std::runtime_error(message);
}

static json read_json(const char* file) {
    std::ifstream input(file);
    return json::parse(input);
}

struct Buffer {
    unsigned argument;
    size_t bytes;
};

static std::vector<Buffer> layout(const std::string& count) {
    require(count == "1" || count == "24" || count == "30" || count == "36", "unexpected layer count");
    const unsigned layers = std::stoul(count);
    constexpr size_t elements = size_t(SP_LINEAR_MAX_T) * SP_LINEAR_MAX_NK;
    constexpr size_t matrix = size_t(2560) * 7680;
    std::vector<Buffer> result{{2, elements}, {3, SP_LINEAR_MAX_T * sizeof(float)},
                               {4, elements * sizeof(float)}, {5, 64}};
    for (unsigned i = 0; i < layers * 3; ++i) {
        result.push_back({0, matrix / 2});
        result.push_back({1, matrix / 128 * sizeof(float)});
    }
    constexpr size_t allocation_unit = 8192;
    for (auto& item : result)
        item.bytes = (item.bytes + allocation_unit - 1) / allocation_unit * allocation_unit;
    return result;
}

static xrt::xclbin verified_xclbin(const char* path, const json& link) {
    std::ifstream input(path, std::ios::binary | std::ios::ate);
    const auto size = input.tellg();
    require(size > 0 && size <= 128LL * 1024 * 1024, "unavailable or oversized xclbin");
    std::vector<char> data(static_cast<size_t>(size));
    input.seekg(0);
    require(bool(input.read(data.data(), size)), "incomplete xclbin");
    unsigned char hash[EVP_MAX_MD_SIZE];
    unsigned length = 0;
    require(EVP_Digest(data.data(), data.size(), hash, &length, EVP_sha256(), nullptr) == 1 &&
            length == 32, "SHA-256 failed");
    std::ostringstream hex;
    for (unsigned i = 0; i < length; ++i)
        hex << std::hex << std::setw(2) << std::setfill('0') << unsigned(hash[i]);
    require(link.at("xclbin_sha256") == hex.str(), "xclbin SHA-256 differs");
    xrt::xclbin container(data);
    require(container.get_uuid().to_string() == link.at("xclbin_uuid"), "file UUID differs");
    return container;
}

int main(int argc, char** argv) try {
    if (argc != 4) return 2;
    const auto buffers = layout(argv[3]);
    const auto lease = read_json("/var/lock/kv260-a1/active/lease.json");
    require(lease.at("owner") == "A" && lease.at("scope") == "QWEN3_4B_XRT_BUFFER_CAPACITY" &&
            lease.at("window").get<std::string>().rfind("qwen4b-profile-", 0) == 0 &&
            lease.at("pid") == ::getppid() && lease.at("compute_authorized") == false,
            "expected the exclusive capacity manager as parent");
    const auto link = read_json(argv[2]);
    require(link.at("status") == "TIMING_AND_ROUTING_VERIFIED" &&
            link.at("source_xo_sha256") == "ca261cec82e730fe1822e0c09bea321d304af3d796c394a0cfaf7cd031f8136f",
            "unexpected reviewed design");
    const auto& meta = link.at("container_metadata");
    require(::sysconf(_SC_PAGESIZE) == 4096 && meta.at("xrt_group_ids").size() == 6 &&
            meta.at("address_windows").size() == 6, "unexpected page size or argument layout");
    const auto container = verified_xclbin(argv[1], link);
    xrt::device device(0);
    const auto uuid = device.load_xclbin(container);
    require(link.at("xclbin_uuid") == uuid.to_string(), "loaded UUID differs");
    xrt::kernel kernel(device, uuid, "w4a8_linear_v1", xrt::kernel::cu_access_mode::exclusive);
    std::vector<int> groups;
    for (unsigned i = 0; i < 6; ++i) {
        const int id = kernel.group_id(i);
        require(id >= 0 && meta.at("xrt_group_ids").at(i) == id, "unexpected XRT argument group");
        groups.push_back(id);
    }
    std::cout << json{{"device", device.get_info<xrt::info::device::name>()}, {"uuid", uuid.to_string()},
                      {"groups", groups}, {"page_bytes", 4096}} << std::endl;
    std::vector<xrt::bo> live;
    uint64_t total = 0;
    for (const auto& item : buffers) {
        xrt::bo bo(device, item.bytes, groups.at(item.argument));
        const auto address = bo.address();
        const auto& window = meta.at("address_windows").at(item.argument);
        const uint64_t base = window.at("base"), span = window.at("span");
        if (address % 4096 || address < base || address-base > span ||
            item.bytes > span - (address-base) || address > UINT64_MAX - item.bytes ||
            bo.size() != item.bytes) {
            std::cerr << json{{"buffer",live.size()}, {"argument",item.argument}, {"address",address},
                              {"allocated",bo.size()}, {"requested",item.bytes}, {"base",base}, {"span",span}}
                      << std::endl;
            throw std::runtime_error("BO outside reviewed memory window");
        }
        for (const auto& other : live)
            require(address >= other.address()+other.size() || other.address() >= address+item.bytes,
                    "overlapping BOs");
        const auto marker = static_cast<uint8_t>(live.size() + 1);
        std::fill_n(bo.map<uint8_t*>(), item.bytes, marker);
        bo.sync(XCL_BO_SYNC_BO_TO_DEVICE);
        total += item.bytes;
        std::cout << json{{"buffer",live.size()}, {"argument",item.argument}, {"address",address},
                          {"bytes",item.bytes}} << std::endl;
        live.push_back(std::move(bo));
    }
    for (size_t i = 0; i < live.size(); ++i) {
        auto& bo = live[i];
        bo.sync(XCL_BO_SYNC_BO_FROM_DEVICE);
        const auto* p = bo.map<uint8_t*>();
        require(std::all_of(p, p + bo.size(), [i](uint8_t b){return b == i + 1;}),
                "host buffer readback differs");
    }
    std::cout << json{{"host_readback_bytes",total},{"simultaneous_buffers",live.size()},
                      {"compute_submissions",0}} << std::endl;
    return 0;
} catch (const std::exception& error) {
    std::cerr << error.what() << std::endl;
    return 1;
}
