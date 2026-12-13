// Configuration rejection only; no model tensors, inference or XRT device.
#include "deployment.h"
#include "models/models.h"
#include <iostream>
#include <stdexcept>
#include <string>

int main(int argc,char ** argv) {
    if(argc!=3)return 2;
    llama_model_qwen3 model(llama_model_default_params());
    model.arch=LLM_ARCH_QWEN3;
    model.hparams.n_layer_all=36;
    model.hparams.n_embd=2560;
    model.hparams.n_ff_arr.fill(7680);
    try {
        qwen3_4b::load_deployment(model,"",argv[1]);
    } catch(const std::exception & error) {
        if(std::string(error.what()).find(argv[2])!=std::string::npos) {
            std::cout<<"Rejected: "<<argv[2]<<'\n';
            return 0;
        }
        std::cerr<<error.what()<<'\n';
    }
    return 1;
}
