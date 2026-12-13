#pragma once
#include <string>
struct llama_model;
namespace qwen3_4b {
void load_deployment(llama_model & model, const std::string & gguf_path, const char * deployment);
}
