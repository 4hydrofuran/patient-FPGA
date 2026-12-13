#pragma once
#include <cstdint>
#include <set>
#include <string>
#include <utility>

namespace qwen3_4b {
struct PageAdvice {
    uint64_t file_bytes = 0;
    uint64_t mapped_bytes = 0;
};

// On the dedicated board, advise away only clean interior pages of the
// GGUF tensors dispatched to resident weights. All pages can be faulted back.
PageAdvice advise_offloaded_pages(const std::string & path,
                                 const std::set<std::pair<int, std::string>> & selected);
}
