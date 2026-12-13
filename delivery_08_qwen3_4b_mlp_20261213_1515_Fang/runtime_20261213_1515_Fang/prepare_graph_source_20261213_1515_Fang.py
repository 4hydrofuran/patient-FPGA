"""Prepare a separate llama.cpp source tree for the KV260 Qwen3-4B worker."""
import argparse
import hashlib
import shutil
from pathlib import Path


PINS = {
    "llama.cpp": "1c1c2a9adbfe2124e08cbaa76838a754ce5d144d319fce6c2e9c7342b0d311fa",
    "llama-context.cpp": "928af0777098a53934162f9e0017000bab1f31f799e3db3870323f80d8db2236",
    "llama-graph.cpp": "3e63a4c8e6a76c34a9b36a6c219cd523099eb3c90e4f9cedc0ae11339eaac598",
    "llama-graph.h": "a75fc78d485391f0e6e97a674684311436c6392868626cc3f22e676be8af80b4",
    "llama-model.h": "4e3f7eca21c9f56abded040e263eb84b0a017cc4d2fb6ae0fc67f68a839142c0",
    "models/qwen3.cpp": "06f400665980d30fd357886a5d14b541adda06d159a5b7f0ce929ca36788778c",
    "CMakeLists.txt": "6602fed62f13557db0888ccf2fc69b5c49a01f1eea56a9a0c866e8e60084d5d2",
}


def once(source, old, new):
    if source.count(old) != 1:
        raise ValueError("expected one source site for " + old)
    return source.replace(old, new)


def prepare(source, destination):
    source = source.resolve()
    destination = destination.resolve()
    if destination.exists() or source in destination.parents:
        raise ValueError("a new directory outside the upstream source is required")
    files = {}
    for name, pin in PINS.items():
        raw = (source / "src" / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != pin:
            raise ValueError("review updated upstream source: " + name)
        files[name] = raw.decode("utf-8")

    files["llama-model.h"] = once(files["llama-model.h"], "struct llama_model {",
            '#include "resident_linear.h"\n\nstruct llama_model {\n'
            '    std::shared_ptr<const qwen3_4b::ModelRoute> qwen3_4b_route;\n'
            '    std::shared_ptr<const qwen3_4b::ResidentStats> qwen3_4b_stats;')
    start = files["llama-graph.h"].index("    ggml_tensor * build_ffn(")
    head, method = files["llama-graph.h"][:start], files["llama-graph.h"][start:]
    end = method.index(") const;")
    method = method[:end] + ", const qwen3_4b::LayerRoute * route = nullptr" + method[end:]
    files["llama-graph.h"] = once(head, "#include <functional>",
                                    "#include <functional>\nnamespace qwen3_4b { struct LayerRoute; }") + method

    graph = files["llama-graph.cpp"]
    start = graph.index("ggml_tensor * llm_graph_context::build_ffn(")
    end = graph.index("ggml_tensor * llm_graph_context::build_moe_ffn(", start)
    body = once(graph[start:end], "int   il) const {", "int   il, const qwen3_4b::LayerRoute * route) const {")
    wrapper = """    if (route && route->fused) {
        if (up_b || up_s || gate_b || gate_s || down_b || down_s || act_scales ||
            type_op != LLM_FFN_SILU || type_gate != LLM_FFN_PAR ||
            has_lora(up) || has_lora(gate) || has_lora(down) ||
            hparams.swiglu_clamp_shexp[il] != 0.0f) {
            throw std::runtime_error("4B fused route requires plain merged Qwen3 SwiGLU");
        }
        auto * fused = qwen3_4b::build_fused(route->fused, il, ctx0, gate, up, down, cur);
        cb(fused, "ffn_down", il);
        return fused;
    }
    auto project = [&](qwen3_4b::Projection op, ggml_tensor * weight, ggml_tensor * input) {
        if (route && route->get(op)) {
            if (has_lora(weight)) throw std::runtime_error("4B offload requires merged projection weights");
            return qwen3_4b::build_projection(route->get(op), op, il, ctx0, weight, input);
        }
        return build_lora_mm(weight, input);
    };

"""
    body = once(body, "    ggml_tensor * tmp = up ?", wrapper + "    ggml_tensor * tmp = up ?")
    for op, arg in (("up", "cur"), ("gate", "tmp"), ("gate", "cur"), ("down", "cur")):
        body = once(body, f"build_lora_mm({op}, {arg})", f"project(qwen3_4b::Projection::{op}, {op}, {arg})")
    files["llama-graph.cpp"] = graph[:start] + body + graph[end:]
    files["models/qwen3.cpp"] = once(files["models/qwen3.cpp"], "LLM_FFN_SILU, LLM_FFN_PAR, il);",
        "LLM_FFN_SILU, LLM_FFN_PAR, il,\n                model.qwen3_4b_route ? &model.qwen3_4b_route->at(il) : nullptr);")
    context = files["llama-context.cpp"]
    original = "set_abort_callback_fn(backend.get(), this->abort_callback, this->abort_callback_data);"
    context = once(context, original, """if (model.qwen3_4b_stats) {
                    set_abort_callback_fn(backend.get(), [](void * opaque) {
                        const auto & ctx = *static_cast<llama_context *>(opaque);
                        return ctx.model.qwen3_4b_stats->status.load() != SP_OK ||
                               (ctx.abort_callback && ctx.abort_callback(ctx.abort_callback_data));
                    }, this);
                } else {
                    """ + original + """
                }""")
    call = "const auto status = graph_compute(res->get_gf(), ubatch.n_tokens > 1);"
    context = once(context, call, call + """
    if (const auto & stats = model.qwen3_4b_stats; stats && (stats->trace_batches || stats->status.load() != SP_OK)) {
        std::fprintf(stderr,"KV260_LINEAR_BATCH rows=%u final_rows=%u attempts_total=%llu completed_tiles_total=%llu published_projections_total=%llu linear_status=%d graph_status=%d\\n",
                unsigned(ubatch.n_tokens), unsigned(gparams.n_outputs),
                (unsigned long long)stats->attempts.load(), (unsigned long long)stats->completed_tiles.load(),
                (unsigned long long)stats->published_projections.load(), stats->status.load(), int(status));
    }""")
    original = "auto status = ggml_backend_sched_graph_compute_async(sched.get(), gf);"
    files["llama-context.cpp"] = once(context, original, """if (model.qwen3_4b_stats && model.qwen3_4b_stats->status.load() != SP_OK) {
        return GGML_STATUS_FAILED;
    }
    """ + original + """
    if (model.qwen3_4b_stats) {
        ggml_backend_sched_synchronize(sched.get());
        if (model.qwen3_4b_stats->status.load() != SP_OK) return GGML_STATUS_FAILED;
    }""")

    loader = '#include "deployment.h"\n' + files["llama.cpp"]
    files["llama.cpp"] = once(loader, "    return model;\n}", """    if (const char * deployment = std::getenv("QWEN3_4B_DEPLOYMENT")) {
        if (!params.vocab_only && !params.no_alloc) {
            try {
                if (file || metadata || !splits.empty()) throw std::invalid_argument("expected a single 4B GGUF path");
                qwen3_4b::load_deployment(*model, path_model, deployment);
            } catch (const std::exception & error) {
                LLAMA_LOG_ERROR("%s: required KV260 deployment failed: %s\\n", __func__, error.what());
                llama_model_free(model);
                return nullptr;
            }
        }
    }
    return model;
}""")
    files["CMakeLists.txt"] = once(files["CMakeLists.txt"], "set(LLAMA_CORE_SOURCES",
                        "set(LLAMA_CORE_SOURCES\n    graph_route.cpp\n    resident_linear.cpp\n    resident_fused.cpp\n    gguf_pages.cpp\n    deployment.cpp")
    files["CMakeLists.txt"] += """
add_subdirectory(kv260_math/runtime/qwen3_4b)
target_link_libraries(llama PRIVATE qwen3_4b_w4a8 vendor::hash vendor::nlohmann ${CMAKE_DL_LIBS})
"""
    shutil.copytree(source, destination, symlinks=True)
    for name, content in files.items():
        (destination / "src" / name).write_text(content, encoding="utf-8", newline="\n")
    for name in ("graph_route.cpp", "graph_route.h", "resident_linear.cpp", "resident_linear.h",
                 "deployment.cpp", "deployment.h", "gguf_pages.cpp", "gguf_pages.h", "resident_fused.cpp", "resident_fused.h"):
        shutil.copyfile(Path(__file__).with_name(name), destination / "src" / name)
    root = Path(__file__).resolve().parents[2]
    for relative in ("runtime/qwen3_4b/CMakeLists.txt", "quant/reference/w4a8.cpp", "quant/reference/w4a8.hpp",
                     "modules/linear_A/qwen3_4b/sp_linear_v1.h"):
        path = destination / "src/kv260_math" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / relative, path)
    shutil.copyfile(root / "modules/linear_A/qwen3_4b/sp_linear_v1.h", destination / "src/sp_linear_v1.h")
    shutil.copyfile(root / "modules/linear_A/qwen3_4b/fused_host.h", destination / "src/fused_host.h")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("upstream", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    prepare(args.upstream, args.destination)
