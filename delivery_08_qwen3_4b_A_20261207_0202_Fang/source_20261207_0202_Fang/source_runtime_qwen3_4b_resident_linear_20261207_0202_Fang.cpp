#include "resident_linear.h"
#include "llama-model.h"
#include "qwen3_4b_w4a8.hpp"
#include "hash/hash.h"
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <mutex>
#include <set>
#include <stdexcept>

namespace qwen3_4b {
namespace {
struct Executor {
    std::shared_ptr<sp_linear_context> context;
    decltype(&sp_linear_run_v1) run;
    uint32_t timeout_ms;
    bool trace_jobs = false;
    std::shared_ptr<ResidentStats> stats = std::make_shared<ResidentStats>();
    std::mutex mutex;
    std::vector<float> input, scales, output;
    std::vector<int8_t> quantized;
};

struct Binding {
    std::shared_ptr<Executor> executor;
    uint64_t handle;
    int layer;
    const char * op;
};

void compute(ggml_tensor * dst, int thread, int, void * opaque) noexcept {
    if (thread != 0) return;
    const auto & binding = *static_cast<Binding *>(opaque);
    auto & worker = *binding.executor;
    auto & stats = *worker.stats;
    try {
        std::lock_guard<std::mutex> lock(worker.mutex);
        if (stats.status.load() != SP_OK) return;
        auto * src = dst->src[0];
        const int k = static_cast<int>(src->ne[0]);
        const int n = static_cast<int>(dst->ne[0]);
        const int64_t rows = src->ne[1];
        if (!rows) return;
        if (rows < 0 || uint64_t(rows) > worker.output.max_size()/n || dst->nb[0] != sizeof(float)) {
            stats.status.store(SP_BAD_ARGUMENT);
            return;
        }
        // Commit a whole graph projection only after every physical tile has
        // completed. A failed later tile must never publish an earlier prefix.
        worker.output.resize(size_t(rows)*n);
        environment();
        const uint64_t previous_job = stats.attempts.load();
        for (int64_t start = 0; start < rows; start += SP_LINEAR_MAX_T) {
            const int t = static_cast<int>(std::min<int64_t>(SP_LINEAR_MAX_T, rows-start));
            worker.input.resize(size_t(t)*k);
            for (int row = 0; row < t; ++row) {
                const auto * from = static_cast<const char *>(src->data) + (start+row)*src->nb[1];
                float * row_data = worker.input.data()+size_t(row)*k;
                if (src->nb[0] == sizeof(float)) {
                    std::memcpy(row_data, from, k*sizeof(float));
                } else {
                    for (int col = 0; col < k; ++col) {
                        std::memcpy(row_data+col, from+col*src->nb[0], sizeof(float));
                    }
                }
            }
            activation(Shape(n,k,t), worker.input, worker.quantized, worker.scales);
            if (stats.attempts.load() == std::numeric_limits<uint64_t>::max()) {
                stats.status.store(SP_BAD_ARGUMENT);
                return;
            }
            const uint64_t job = ++stats.attempts;
            const int rc = worker.run(worker.context.get(), binding.handle, t,
                    worker.quantized.data(), worker.quantized.size(), worker.scales.data(), t*sizeof(float),
                    worker.output.data()+size_t(start)*n, size_t(t)*n*sizeof(float), job, worker.timeout_ms);
            if (rc != SP_OK) {
                stats.status.store(rc);
                return;
            }
            ++stats.completed_tiles;
        }
        for (int64_t row = 0; row < rows; ++row) {
            auto * to = static_cast<char *>(dst->data) + row*dst->nb[1];
            std::memcpy(to, worker.output.data()+size_t(row)*n, n*sizeof(float));
        }
        ++stats.published_projections;
        if (worker.trace_jobs) {
            // Observe the actual graph destination after the entire projection
            // has been committed, including the strided-row case.
            uint64_t job=previous_job;
            for (int64_t start=0; start<rows; start+=SP_LINEAR_MAX_T) {
                const auto t=std::min<int64_t>(SP_LINEAR_MAX_T,rows-start);
                for (int64_t r=0; r<t; ++r) {
                    const auto * row=static_cast<const char *>(dst->data)+(start+r)*dst->nb[1];
                    std::memcpy(worker.output.data()+r*n,row,n*sizeof(float));
                }
                const auto sha=hash_sha256_hex(worker.output.data(),size_t(t)*n*sizeof(float));
                if (std::fprintf(stderr,"KV260_JOB_PUBLISH %llu %llu %d %s %lld %lld %lld %s\n",
                            (unsigned long long)++job,(unsigned long long)binding.handle,binding.layer,
                            binding.op,(long long)start,(long long)t,(long long)rows,sha.c_str())<0)
                    throw std::runtime_error("graph receipt write failed");
            }
        }
    } catch (const std::invalid_argument &) {
        stats.status.store(SP_NUMERIC_ERROR);
    } catch (...) {
        stats.status.store(SP_DEVICE_ERROR);
    }
}
}

std::shared_ptr<const ResidentStats> attach_resident_route(llama_model & model,
        const std::vector<ResidentWeight> & weights, std::shared_ptr<sp_linear_context> context,
        decltype(&sp_linear_run_v1) run, uint32_t timeout_ms, bool trace_batches) {
    if (!context || !run || !timeout_ms) throw std::invalid_argument("incomplete linear backend");
    auto executor = std::make_shared<Executor>();
    executor->context = std::move(context);
    executor->run = run;
    executor->timeout_ms = timeout_ms;
    const char * trace=std::getenv("QWEN3_4B_TRACE_JOBS");
    executor->trace_jobs = trace && std::strcmp(trace,"1")==0;
    executor->stats->trace_batches = trace_batches || executor->trace_jobs;
    ModelRoute route{};
    std::set<uint64_t> used;
    for (const auto & weight : weights) {
        if (weight.layer < 0 || size_t(weight.layer) >= route.size() || !weight.handle ||
            !used.insert(weight.handle).second) throw std::invalid_argument("invalid resident weight");
        auto & layer = route[weight.layer];
        ProjectionBuilder * target = nullptr;
        const char * op = nullptr;
        switch (weight.projection) {
            case Projection::gate: target = &layer.gate; op="gate"; break;
            case Projection::up:   target = &layer.up; op="up"; break;
            case Projection::down: target = &layer.down; op="down"; break;
        }
        if (!target || *target) throw std::invalid_argument("invalid or duplicate projection");
        auto binding = std::make_shared<Binding>(Binding{executor, weight.handle, weight.layer, op});
        *target = [binding](ggml_context * ctx, ggml_tensor * w, ggml_tensor * x) {
            ggml_tensor * inputs[] = {x};
            return ggml_custom_4d(ctx, GGML_TYPE_F32, w->ne[1], x->ne[1], 1, 1,
                                  inputs, 1, compute, 1, binding.get());
        };
    }
    attach_route(model, std::move(route));
    model.qwen3_4b_stats = executor->stats;
    return executor->stats;
}
}
