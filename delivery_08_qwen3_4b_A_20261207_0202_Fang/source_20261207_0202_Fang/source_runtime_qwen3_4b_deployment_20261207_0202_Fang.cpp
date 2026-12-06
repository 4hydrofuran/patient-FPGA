#include "deployment.h"
#include "gguf_pages.h"
#include "resident_linear.h"
#include "llama-model.h"
#include "hash/hash.h"
#include "nlohmann/json.hpp"
extern "C" {
#include "hash/sha256/sha256.h"
}
#include <array>
#include <cstdio>
#include <cstdlib>
#include <dlfcn.h>
#include <filesystem>
#include <fstream>
#include <map>
#include <set>
#include <stdexcept>
#include <unistd.h>

namespace qwen3_4b {
namespace {
using json = nlohmann::json;
namespace fs = std::filesystem;
using Key = std::pair<int,std::string>;
constexpr auto gguf_sha = "211665111da23202347224374b28666d3edb5429471a19ee15871ddc56397d1a";
constexpr auto abi_sha = "71e477fd91202ccc723b56cfce804460e60a9ce1a73cf1c7bbc3640e7d717921";

void need(bool ok, const std::string & message) {
    if (!ok) throw std::runtime_error("KV260 4B: " + message);
}

json read_json(const fs::path & path) {
    need(fs::is_regular_file(path) && fs::file_size(path) <= (4u<<20), "invalid JSON file " + path.string());
    std::ifstream input(path);
    return json::parse(input);
}

std::string file_hash(const fs::path & path) {
    std::ifstream file(path,std::ios::binary);
    need(file.is_open(), "cannot open " + path.string());
    std::array<unsigned char,65536> chunk;
    sha256_t sha;
    sha256_init(&sha);
    while (file) {
        file.read(reinterpret_cast<char *>(chunk.data()),chunk.size());
        sha256_update(&sha,chunk.data(),size_t(file.gcount()));
    }
    need(file.eof() && !file.bad(), "cannot read " + path.string());
    unsigned char digest[SHA256_DIGEST_SIZE];
    sha256_final(&sha,digest);
    char hex[2*SHA256_DIGEST_SIZE+1];
    for (size_t i=0;i<sizeof(digest);++i) std::snprintf(hex+2*i,3,"%02x",unsigned(digest[i]));
    return hex;
}

fs::path pinned_path(const fs::path & root, const json & item) {
    auto path = fs::canonical(root / item.at("file").get<std::string>());
    need(file_hash(path) == item.at("sha256"), "SHA-256 differs for " + path.string());
    return path;
}

template<class T>
std::vector<T> payload(const fs::path & root, const json & item, size_t bytes, const char * dtype) {
    const auto name = item.at("file").get<std::string>();
    need(!name.empty() && name!="." && name!=".." && name.find_first_of("/\\:")==std::string::npos,
         "invalid weight filename");
    const auto path = root / name;
    need(item.at("dtype")==dtype && item.at("bytes")==bytes && !fs::is_symlink(path) &&
         fs::is_regular_file(path) && fs::file_size(path)==bytes, "invalid weight payload " + name);
    std::vector<T> data(bytes/sizeof(T));
    std::ifstream file(path,std::ios::binary);
    need(bool(file.read(reinterpret_cast<char *>(data.data()),bytes)) &&
         hash_sha256_hex(data.data(),bytes)==item.at("sha256"), "payload integrity failed for " + name);
    return data;
}

template<class Function>
Function symbol(void * library, const char * name) {
    auto fn = reinterpret_cast<Function>(dlsym(library,name));
    need(fn != nullptr, std::string("missing host ABI function ") + name);
    return fn;
}

struct Host {
    void * library = nullptr;
    sp_linear_context * context = nullptr;
    decltype(&sp_linear_close_v1) close = nullptr;
    ~Host() {
        if (context && close(context)!=SP_OK) {
            std::fputs("KV260 4B: context retained pending verified hardware recovery\n",stderr);
            std::fflush(stderr);
            for (;;) pause();
        }
        if (library) dlclose(library);
    }
};

Projection projection(const std::string & name) {
    if (name=="gate") return Projection::gate;
    if (name=="up") return Projection::up;
    if (name=="down") return Projection::down;
    throw std::invalid_argument("invalid 4B projection: "+name);
}
}

void load_deployment(llama_model & model, const std::string & gguf_path, const char * deployment) {
    const auto path = fs::absolute(deployment);
    const auto cfg = read_json(path);
    need(cfg.at("model_sha256")==gguf_sha && cfg.at("fpga_required")==true, "wrong model or route policy");
    need(model.arch==LLM_ARCH_QWEN3 && model.hparams.n_layer()==36 && model.hparams.n_embd==2560,
         "GGUF geometry mismatch");
    for (int i=0;i<36;++i) need(model.hparams.n_ff(i)==7680,"wrong MLP width");
    const auto & route = cfg.at("projections");
    need(route.is_array() && !route.empty() && route.size()<=108,"empty or oversized projection list");
    std::set<Key> selected;
    for (const auto & pair : route) {
        need(pair.is_array() && pair.size()==2 && pair[0].is_number_unsigned() && pair[0]<36,"invalid layer");
        auto name=pair[1].get<std::string>();
        projection(name);
        need(selected.emplace(pair[0].get<int>(),name).second,"duplicate selected projection");
    }
    const auto & timeout=cfg.at("timeout_ms");
    need(timeout.is_number_unsigned() && timeout>0 && timeout<=UINT32_MAX,"invalid timeout");
    const auto root=path.parent_path();
    const auto manifest_path=pinned_path(root,cfg.at("sidecar"));
    const auto manifest=read_json(manifest_path);
    const bool partial=manifest.value("scope",std::string())=="A_LAYER0_BOARD_FIXTURE";
    const std::set<Key> first_layer{{0,"gate"},{0,"up"},{0,"down"}};
    if (partial) need(selected==first_layer && manifest.at("model_sha256")==gguf_sha,
                      "layer-0 sidecar requires its exact model and route");
    need(manifest.at("contract")=="SP_W4A8_128x32_V1" && manifest.at("endian")=="little" &&
         manifest.at("tile_N")==32 && manifest.at("group_K")==128 &&
         manifest.at("entries").is_array() && manifest.at("entries").size()==(partial?3u:108u),"invalid sidecar contract");
    std::map<Key,const json *> entries;
    for (const auto & e : manifest.at("entries")) {
        const auto name=e.at("op").get<std::string>();
        projection(name);
        const int n=name=="down"?2560:7680, k=name=="down"?7680:2560;
        need(e.at("layer").is_number_unsigned() && e.at("layer")<36 &&
             e.at("N")==n && e.at("Np")==n && e.at("K")==k && e.at("Kp")==k &&
             e.at("G")==k/128 && e.at("bias").is_null(),"invalid sidecar entry");
        need(entries.emplace(Key{e.at("layer").get<int>(),name},&e).second,"duplicate sidecar entry");
    }
    for (const auto & key : selected) need(entries.count(key)==1,"missing selected projection");
    const auto library_path=pinned_path(root,cfg.at("host_library"));
    const auto backend_cfg=pinned_path(root,cfg.at("backend_config"));
    need(!gguf_path.empty() && file_hash(gguf_path)==gguf_sha,"GGUF content mismatch");
    auto host=std::make_shared<Host>();
    host->library=dlopen(library_path.c_str(),RTLD_NOW|RTLD_LOCAL);
    need(host->library!=nullptr,"cannot load pinned XRT host library");
    auto open=symbol<decltype(&sp_linear_open_v1)>(host->library,"sp_linear_open_v1");
    auto load=symbol<decltype(&sp_linear_load_v1)>(host->library,"sp_linear_load_v1");
    auto run=symbol<decltype(&sp_linear_run_v1)>(host->library,"sp_linear_run_v1");
    auto report=symbol<decltype(&sp_linear_report_v1)>(host->library,"sp_linear_report_v1");
    host->close=symbol<decltype(&sp_linear_close_v1)>(host->library,"sp_linear_close_v1");
    const auto advised = advise_offloaded_pages(gguf_path, selected);
    std::fprintf(stderr,"KV260 4B: GGUF page advice before XRT open: file %llu bytes, mappings %llu bytes\n",
                 static_cast<unsigned long long>(advised.file_bytes),
                 static_cast<unsigned long long>(advised.mapped_bytes));
    const int opened=open(backend_cfg.c_str(),&host->context);
    need(opened==SP_OK && host->context,"host open status "+std::to_string(opened));
    uint64_t bytes=0;
    need(report(host->context,nullptr,0,&bytes)==SP_OK && bytes>1 && bytes<=(1<<20),"host report length");
    std::vector<char> text(bytes);
    const auto capacity=bytes;
    need(report(host->context,text.data(),capacity,&bytes)==SP_OK && bytes==capacity && text.back()==0,"host report read");
    const auto identity=json::parse(text.data());
    need(identity.at("backend_id")=="QWEN3_4B_LINEAR_V1" && identity.at("contract_sha256")==abi_sha &&
         identity.at("execution_kind")=="FPGA_REAL" && identity.at("kernel_build_id")==0xB4040001u &&
         identity.at("xclbin_sha256")==read_json(backend_cfg).at("xclbin_sha256") &&
         identity.at("status")=="READY" && identity.at("job_id")==0,"unexpected XRT backend identity or state");
    std::vector<ResidentWeight> weights;
    const char * trace=std::getenv("QWEN3_4B_TRACE_JOBS");
    const bool trace_jobs=trace && std::string(trace)=="1";
    for (const auto & key:selected) {
        const json & e=*entries.at(key);
        const int n=e.at("N"),k=e.at("K");
        auto w=payload<uint8_t>(manifest_path.parent_path(),e.at("files").at("w.bin"),size_t(n)*k/2,"uint8_packed_signed4");
        auto sw=payload<float>(manifest_path.parent_path(),e.at("files").at("sw.bin"),size_t(n)*k/128*4,"float32_le");
        uint64_t handle=0;
        const int rc=load(host->context,n,k,w.data(),w.size(),sw.data(),sw.size()*sizeof(float),&handle);
        need(rc==SP_OK && handle,"load layer "+std::to_string(key.first)+" "+key.second+" status "+std::to_string(rc));
        if (trace_jobs) {
            const auto & files=e.at("files");
            need(std::fprintf(stderr,"KV260_WEIGHT_BIND %llu %d %s %s %s\n",
                        static_cast<unsigned long long>(handle),key.first,key.second.c_str(),
                        files.at("w.bin").at("sha256").get_ref<const std::string &>().c_str(),
                        files.at("sw.bin").at("sha256").get_ref<const std::string &>().c_str())>=0,
                 "weight binding receipt write failed");
        }
        weights.push_back({key.first,projection(key.second),handle});
    }
    attach_resident_route(model,weights,{host,host->context},run,timeout.get<uint32_t>(),cfg.value("trace_batches",false));
    std::fprintf(stderr,"KV260 4B: loaded %zu resident projections, build 0xB4040001\n",weights.size());
}
}
