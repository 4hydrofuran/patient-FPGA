#include "graph_route.h"
#include "llama-model.h"
#include <memory>
#include <stdexcept>
#include <string>

namespace qwen3_4b {
const ProjectionBuilder & LayerRoute::get(Projection op) const {
    switch (op) {
        case Projection::gate: return gate;
        case Projection::up:   return up;
        case Projection::down: return down;
    }
    throw std::invalid_argument("unknown 4B MLP projection");
}

void attach_route(llama_model & model, ModelRoute route) {
    if (model.qwen3_4b_route || model.arch != LLM_ARCH_QWEN3 ||
        model.hparams.n_layer() != route.size() || model.hparams.n_embd != 2560) {
        throw std::invalid_argument("expected a fresh 36-layer Qwen3-4B model");
    }
    bool selected = false;
    for (size_t i = 0; i < route.size(); ++i) {
        if (model.hparams.n_ff(i) != 7680) {
            throw std::invalid_argument("unexpected 4B MLP width");
        }
        selected = selected || route[i].gate || route[i].up || route[i].down;
    }
    if (!selected) throw std::invalid_argument("candidate route selects no projections");
    model.qwen3_4b_route = std::make_shared<const ModelRoute>(std::move(route));
}

ggml_tensor * build_projection(const ProjectionBuilder & builder, Projection op, int layer,
                               ggml_context * ctx, ggml_tensor * weight, ggml_tensor * input) {
    const char * name = op == Projection::down ? "down" : op == Projection::up ? "up" : "gate";
    const auto expected = "blk." + std::to_string(layer) + ".ffn_" + name + ".weight";
    const int k = op == Projection::down ? 7680 : 2560;
    const int n = op == Projection::down ? 2560 : 7680;
    if (!weight || expected != weight->name || weight->ne[0] != k || weight->ne[1] != n ||
        weight->ne[2] != 1 || weight->ne[3] != 1 || !input || input->type != GGML_TYPE_F32 ||
        input->ne[0] != k || input->ne[2] != 1 || input->ne[3] != 1) {
        throw std::runtime_error("4B projection identity or shape mismatch: " + expected);
    }
    auto * result = builder(ctx, weight, input);
    if (!result || result->type != GGML_TYPE_F32 || result->ne[0] != n ||
        result->ne[1] != input->ne[1] || result->ne[2] != 1 || result->ne[3] != 1) {
        throw std::runtime_error("4B projection builder returned invalid output: " + expected);
    }
    return result;
}
}
