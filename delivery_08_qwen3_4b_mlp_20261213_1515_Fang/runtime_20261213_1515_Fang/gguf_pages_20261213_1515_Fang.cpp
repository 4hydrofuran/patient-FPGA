#include "gguf_pages.h"
#include "gguf.h"
#include <algorithm>
#include <cerrno>
#include <cstdio>
#include <fcntl.h>
#include <fstream>
#include <memory>
#include <stdexcept>
#include <system_error>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <unistd.h>
#include <vector>

namespace qwen3_4b {
namespace {
struct Mapping {
    uintptr_t address;
    uint64_t first, end;
};

std::vector<Mapping> file_mappings(const struct stat & file) {
    std::ifstream maps("/proc/self/maps");
    if (!maps) throw std::runtime_error("cannot read process mappings");
    std::vector<Mapping> result;
    for (std::string line; std::getline(maps, line);) {
        unsigned long start, end, offset, inode;
        unsigned int device_major, device_minor;
        char mode[5];
        if (std::sscanf(line.c_str(), "%lx-%lx %4s %lx %x:%x %lu", &start, &end, mode,
                        &offset, &device_major, &device_minor, &inode) != 7)
            throw std::runtime_error("invalid process mapping");
        if (inode != file.st_ino || makedev(device_major,device_minor) != file.st_dev) continue;
        // A private writable mapping may contain modified pages.
        if (mode[0] != 'r' || mode[1] == 'w') throw std::runtime_error("expected read-only GGUF mapping");
        result.push_back({start, offset, offset + (end - start)});
    }
    if (maps.bad()) throw std::runtime_error("cannot finish reading process mappings");
    return result;
}
}

PageAdvice advise_offloaded_pages(const std::string & path,
                                 const std::set<std::pair<int, std::string>> & selected) {
    std::unique_ptr<FILE, decltype(&std::fclose)> file(std::fopen(path.c_str(),"rb"), std::fclose);
    if (!file) throw std::system_error(errno, std::generic_category(), "open GGUF");
    const int fd = fileno(file.get());
    struct stat status{};
    if (fstat(fd, &status)) throw std::system_error(errno, std::generic_category(), "stat GGUF");
    const auto maps = file_mappings(status);
    std::unique_ptr<gguf_context, decltype(&gguf_free)> meta(
        gguf_init_from_file_ptr(file.get(), {true, nullptr}), gguf_free);
    if (!meta) throw std::runtime_error("cannot read GGUF tensor offsets");
    const long page = sysconf(_SC_PAGESIZE);
    if (page <= 0) throw std::runtime_error("invalid system page size");
    PageAdvice count;
    for (const auto & key : selected) {
        const std::string name = "blk." + std::to_string(key.first) + ".ffn_" + key.second + ".weight";
        const auto id = gguf_find_tensor(meta.get(), name.c_str());
        if (id < 0) throw std::runtime_error("missing tensor " + name);
        const auto start = gguf_get_data_offset(meta.get()) + gguf_get_tensor_offset(meta.get(),id);
        const auto size = gguf_get_tensor_size(meta.get(),id);
        if (start > uint64_t(status.st_size) || size > uint64_t(status.st_size) - start)
            throw std::runtime_error("invalid tensor range " + name);
        const uint64_t first = ((start + page - 1) / page) * page;
        const uint64_t end = ((start + size) / page) * page;
        if (first >= end) continue;
        for (const auto & m : maps) {
            const auto lo = std::max(first, m.first), hi = std::min(end, m.end);
            if (lo >= hi) continue;
            void * addr = reinterpret_cast<void *>(m.address + (lo - m.first));
            // Mark the unused range separately so adjacent CPU tensor faults
            // do not install PTEs across its boundary during fault-around.
            if (madvise(addr, hi-lo, MADV_RANDOM))
                throw std::system_error(errno, std::generic_category(), "MADV_RANDOM " + name);
            if (madvise(addr, hi-lo, MADV_DONTNEED))
                throw std::system_error(errno, std::generic_category(), "madvise " + name);
            count.mapped_bytes += hi-lo;
        }
        const int rc = posix_fadvise(fd, first, end-first, POSIX_FADV_DONTNEED);
        if (rc) throw std::system_error(rc, std::generic_category(), "posix_fadvise " + name);
        count.file_bytes += end-first;
    }
    return count;
}
}
