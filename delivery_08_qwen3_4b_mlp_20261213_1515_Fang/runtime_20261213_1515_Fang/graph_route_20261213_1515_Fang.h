#pragma once
#include "llama.h"
#include <array>
#include <functional>

namespace qwen3_4b {
enum class Projection { gate, up, down };

// The builder creates a graph node. Captures that own backend handles live
// with the model, including across reservation, graph reuse and decoding.
using ProjectionBuilder = std::function<ggml_tensor *(ggml_context *, ggml_tensor * weight, ggml_tensor * input)>;
using FusedBuilder = std::function<ggml_tensor *(ggml_context *, ggml_tensor * input)>;
struct LayerRoute {
    ProjectionBuilder gate, up, down;
    FusedBuilder fused;
    const ProjectionBuilder & get(Projection op) const;
};
using ModelRoute = std::array<LayerRoute, 36>;

// Called by the single-model worker after GGUF load, before context creation.
// An empty builder leaves this specific projection on its native GGUF path.
LLAMA_API void attach_route(llama_model & model, ModelRoute route);
ggml_tensor * build_projection(const ProjectionBuilder & builder, Projection op, int layer,
                               ggml_context * ctx, ggml_tensor * weight, ggml_tensor * input);
ggml_tensor * build_fused(const FusedBuilder & builder, int layer, ggml_context * ctx,
                         ggml_tensor * gate, ggml_tensor * up, ggml_tensor * down, ggml_tensor * input);
}
