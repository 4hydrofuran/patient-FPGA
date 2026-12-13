#include "deployment.h"
#include "gguf_pages.h"
#include "resident_linear.h"
#include "resident_fused.h"
#include "fused_host.h"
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
constexpr auto fused_gguf_sha = "d66732cdc9282138c1d4f1560468459576ef7b554b4f2127e6f329e4e0ed0327";
constexpr auto concise_sidecar_sha = "ec199f8a5c74451a41a6618bb5e5654abd36996f0a2920fb5203218b58848e06";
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
std::vector<T> payload(const fs::path & root, const json & item, size_t bytes, const char * dtype,
                       const std::string & packed_name, size_t part) {
    const auto name = item.at("file").get<std::string>();
    need(!name.empty() && name!="." && name!=".." && name.find_first_of("/\\:")==std::string::npos,
         "invalid weight filename");
    const auto path = root / (packed_name.empty() ? name : packed_name);
    const auto parts = packed_name.empty() ? 1u : 3u;
    need(item.at("dtype")==dtype && item.at("bytes")==bytes && !fs::is_symlink(path) &&
         fs::is_regular_file(path) && fs::file_size(path)==parts*bytes && part<parts, "invalid weight payload " + name);
    std::vector<T> data(bytes/sizeof(T));
    std::ifstream file(path,std::ios::binary);
    file.seekg(part*bytes);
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

struct FusedHost {
    void * library = nullptr;
    qwen4b_fused_context * context = nullptr;
    decltype(&qwen4b_fused_close) close = nullptr;
    std::shared_ptr<const ResidentStats> stats;
    fs::path validation_capture;
    bool captured = false;
    ~FusedHost() {
        if (context && close(context)!=SP_OK) {
            std::fputs("KV260 fused: context retained pending verified hardware recovery\n",stderr);
            std::fflush(stderr);
            for (;;) pause();
        }
        if (library) dlclose(library);
        if (!validation_capture.empty() && stats) {
            std::fprintf(stderr,"KV260_FUSED_FINAL attempts=%llu completed=%llu published_mlps=%llu status=%d\n",
                static_cast<unsigned long long>(stats->attempts.load()),
                static_cast<unsigned long long>(stats->completed_tiles.load()),
                static_cast<unsigned long long>(stats->published_projections.load()),stats->status.load());
        }
    }

    void capture(int layer, unsigned t, const int8_t * x, const float * sx, const float * y) {
        if (validation_capture.empty() || captured) return;
        auto save=[&](const char * name, const void * data, size_t size) {
            const auto path=validation_capture/name;
            need(!fs::exists(path),"validation capture already exists");
            std::ofstream file(path,std::ios::binary);
            need(bool(file.write(static_cast<const char *>(data),size)),"cannot write validation capture");
            file.close();
            need(bool(file),"cannot finish validation capture");
        };
        save("input.int8.bin",x,size_t(t)*2560);
        save("input_scales.fp32.bin",sx,size_t(t)*sizeof(float));
        save("output.fp32.bin",y,size_t(t)*2560*sizeof(float));
        const auto meta=json({{"layer",layer},{"tokens",t},{"scope","FIRST_SUCCESSFUL_MODEL_FUSED_TILE"}}).dump();
        save("tile.json",meta.data(),meta.size());
        captured=true;
    }
};

void load_fused(llama_model & model, const std::string & gguf_path,
                const fs::path & root, const json & cfg) {
    need(cfg.at("model_sha256")==fused_gguf_sha,"fused route requires concise-tl GGUF");
    const auto & route=cfg.at("layers");
    need(route.is_array() && !route.empty() && route.size()<=36,"invalid fused layer list");
    std::vector<int> layers;
    std::set<int> seen;
    std::set<Key> selected;
    for (const auto & entry:route) {
        need(entry.is_number_unsigned() && entry<36,"invalid fused layer");
        const int layer=entry.get<int>();
        need(seen.insert(layer).second,"duplicate fused layer");
        layers.push_back(layer);
        for (const auto * op:{"gate","up","down"}) selected.emplace(layer,op);
    }
    need(!cfg.contains("projections"),"fused deployment cannot select linear projections");
    const auto backend_cfg=pinned_path(root,cfg.at("backend_config"));
    need(read_json(backend_cfg).at("layers")==route,"fused host and graph layers differ");
    const auto library_path=pinned_path(root,cfg.at("host_library"));
    need(!gguf_path.empty() && file_hash(gguf_path)==fused_gguf_sha,"GGUF content mismatch");
    auto host=std::make_shared<FusedHost>();
    if (cfg.contains("validation_capture")) {
        host->validation_capture=fs::canonical(root/cfg.at("validation_capture").get<std::string>());
        need(fs::is_directory(host->validation_capture),"invalid validation capture directory");
    }
    host->library=dlopen(library_path.c_str(),RTLD_NOW|RTLD_LOCAL);
    need(host->library!=nullptr,"cannot load pinned fused XRT host library");
    auto open=symbol<decltype(&qwen4b_fused_open)>(host->library,"qwen4b_fused_open");
    auto run=symbol<decltype(&qwen4b_fused_run)>(host->library,"qwen4b_fused_run");
    host->close=symbol<decltype(&qwen4b_fused_close)>(host->library,"qwen4b_fused_close");
    advise_offloaded_pages(gguf_path,selected);
    const int opened=open(backend_cfg.c_str(),&host->context);
    need(opened==SP_OK && host->context,"fused host open status "+std::to_string(opened));
    host->stats=attach_fused_route(model,layers,[host,run](int layer,unsigned t,const int8_t * x,const float * sx,float * y) {
        const int rc=run(host->context,unsigned(layer),t,x,sx,y);
        if (rc==SP_OK) host->capture(layer,t,x,sx,y);
        return rc;
    });
}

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
    need(cfg.at("fpga_required")==true, "wrong route policy");
    need(model.arch==LLM_ARCH_QWEN3 && model.hparams.n_layer()==36 && model.hparams.n_embd==2560,
         "GGUF geometry mismatch");
    for (int i=0;i<36;++i) need(model.hparams.n_ff(i)==7680,"wrong MLP width");
    const auto backend=cfg.value("backend",std::string("QWEN3_4B_LINEAR_V1"));
    if (backend=="QWEN3_4B_FUSED") {
        load_fused(model,gguf_path,path.parent_path(),cfg);
        return;
    }
    const auto model_sha = cfg.at("model_sha256").get<std::string>();
    const bool concise = model_sha == fused_gguf_sha;
    need(backend=="QWEN3_4B_LINEAR_V1" && (model_sha==gguf_sha || concise),"wrong model or backend");
    const auto storage = cfg.value("weight_storage", std::string("per_projection"));
    const bool packed = storage == "gate_up_down";
    need(storage=="per_projection" || (concise && packed),"unsupported linear weight storage");
    need(concise == (cfg.at("sidecar").at("sha256")==concise_sidecar_sha),
         "concise-tl requires its matched sidecar");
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
    need(!gguf_path.empty() && file_hash(gguf_path)==model_sha,"GGUF content mismatch");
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
        // Each projection in this pruned model has the same number of elements.
        // Validate the selected slice against its original, per-projection digest.
        std::string w_name, sw_name;
        size_t part = 0;
        if (packed) {
            const auto prefix = std::string("layer") + (key.first<10 ? "0" : "") +
                                std::to_string(key.first) + "_mlp_fused.";
            w_name = prefix + "w.bin";
            sw_name = prefix + "sw.bin";
            part = key.second=="gate" ? 0 : key.second=="up" ? 1 : 2;
        }
        auto w=payload<uint8_t>(manifest_path.parent_path(),e.at("files").at("w.bin"),size_t(n)*k/2,"uint8_packed_signed4",w_name,part);
        auto sw=payload<float>(manifest_path.parent_path(),e.at("files").at("sw.bin"),size_t(n)*k/128*4,"float32_le",sw_name,part);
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
