#include "resident_fused.h"
#include "llama-model.h"
#include "qwen3_4b_w4a8.hpp"
#include <algorithm>
#include <cmath>
#include <cstring>
#include <mutex>
#include <set>
#include <stdexcept>

namespace qwen3_4b {
namespace {
struct Executor {
    FusedRun run;
    std::shared_ptr<ResidentStats> stats = std::make_shared<ResidentStats>();
    std::mutex mutex;
    std::vector<float> input, scales, output;
    std::vector<int8_t> quantized;
};
struct Binding { std::shared_ptr<Executor> executor; int layer; };

void compute(ggml_tensor * dst, int thread, int, void * opaque) noexcept {
    if (thread != 0) return;
    const auto & binding = *static_cast<Binding *>(opaque);
    auto & worker = *binding.executor;
    auto & stats = *worker.stats;
    try {
        std::lock_guard<std::mutex> lock(worker.mutex);
        if (stats.status.load() != SP_OK) return;
        const auto * src = dst->src[0];
        const int64_t rows = src->ne[1];
        if (!rows) return;
        if (rows < 0 || uint64_t(rows) > worker.output.max_size()/2560 || dst->nb[0] != sizeof(float)) {
            stats.status.store(SP_BAD_ARGUMENT); return;
        }
        worker.output.resize(size_t(rows)*2560);
        environment();
        for (int64_t start=0; start<rows; start+=8) {
            const unsigned t=static_cast<unsigned>(std::min<int64_t>(8,rows-start));
            worker.input.resize(size_t(t)*2560);
            for (unsigned row=0; row<t; ++row) {
                const auto * from=static_cast<const char *>(src->data)+(start+row)*src->nb[1];
                auto * to=worker.input.data()+size_t(row)*2560;
                if (src->nb[0]==sizeof(float)) std::memcpy(to,from,2560*sizeof(float));
                else for (int col=0; col<2560; ++col) std::memcpy(to+col,from+col*src->nb[0],sizeof(float));
            }
            activation(Shape(2560,2560,t),worker.input,worker.quantized,worker.scales);
            ++stats.attempts;
            const int rc=worker.run(binding.layer,t,worker.quantized.data(),worker.scales.data(),
                                    worker.output.data()+size_t(start)*2560);
            if (rc!=SP_OK) {stats.status.store(rc); return;}
            ++stats.completed_tiles;
        }
        if (!std::all_of(worker.output.begin(),worker.output.end(),[](float x){return std::isfinite(x);})) {
            stats.status.store(SP_NUMERIC_ERROR); return;
        }
        // Publish only after every tile in the whole MLP completed successfully.
        for (int64_t row=0; row<rows; ++row)
            std::memcpy(static_cast<char *>(dst->data)+row*dst->nb[1],
                        worker.output.data()+size_t(row)*2560,2560*sizeof(float));
        ++stats.published_projections; // One publication now represents one whole MLP.
    } catch (const std::invalid_argument &) {stats.status.store(SP_NUMERIC_ERROR);}
      catch (...) {stats.status.store(SP_DEVICE_ERROR);}
}
}

std::shared_ptr<const ResidentStats> attach_fused_route(
        llama_model & model, const std::vector<int> & layers, FusedRun run) {
    if (!run || layers.empty()) throw std::invalid_argument("incomplete fused backend");
    auto executor=std::make_shared<Executor>();
    executor->run=std::move(run);
    ModelRoute route{};
    std::set<int> selected;
    for (int layer:layers) {
        if (layer<0 || layer>=36 || !selected.insert(layer).second)
            throw std::invalid_argument("invalid or duplicate fused layer");
        auto binding=std::make_shared<Binding>(Binding{executor,layer});
        route[layer].fused=[binding](ggml_context * ctx,ggml_tensor * input) {
            ggml_tensor * inputs[]={input};
            return ggml_custom_4d(ctx,GGML_TYPE_F32,2560,input->ne[1],1,1,inputs,1,compute,1,binding.get());
        };
    }
    attach_route(model,std::move(route));
    model.qwen3_4b_stats=executor->stats;
    return executor->stats;
}
}
