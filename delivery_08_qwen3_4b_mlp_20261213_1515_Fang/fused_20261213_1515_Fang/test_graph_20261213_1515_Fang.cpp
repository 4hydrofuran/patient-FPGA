// Tensor-level control test only: no GGUF, model inference or hardware execution.
#include "resident_fused.h"
#include "models/models.h"
#include "ggml-cpu.h"
#include <cmath>
#include <cstring>
#include <iostream>
#include <stdexcept>
#include <vector>

void need(bool ok,const char * why){if(!ok)throw std::runtime_error(why);}
void geometry(llama_model & m){m.arch=LLM_ARCH_QWEN3;m.hparams.n_layer_all=36;m.hparams.n_embd=2560;m.hparams.n_ff_arr.fill(7680);}
ggml_tensor weight(const char * op,bool down=false){
    ggml_tensor w{};w.ne[0]=down?7680:2560;w.ne[1]=down?2560:7680;w.ne[2]=w.ne[3]=1;
    const auto name=std::string("blk.0.ffn_")+op+".weight";ggml_set_name(&w,name.c_str());return w;
}
void check(bool fail){
    llama_model_qwen3 m(llama_model_default_params());geometry(m);
    std::vector<unsigned> calls;
    auto stats=qwen3_4b::attach_fused_route(m,{0},[&](int layer,unsigned t,const int8_t * x,const float * sx,float * y){
        need(layer==0,"wrong layer");calls.push_back(t);
        if(fail && calls.size()==2)return SP_TIMEOUT;
        for(unsigned row=0;row<t;++row)for(int col=0;col<2560;++col)y[row*2560+col]=x[row*2560+col]*sx[row];
        return SP_OK;
    });
    auto * ctx=ggml_init({4*1024*1024,nullptr,false});need(ctx,"allocation");
    auto * storage=ggml_new_tensor_2d(ctx,GGML_TYPE_F32,5120,9);
    auto * x=ggml_view_2d(ctx,storage,2560,9,5120*sizeof(float),0);
    for(int row=0;row<9;++row)for(int col=0;col<5120;++col)
        static_cast<float *>(storage->data)[row*5120+col]=col<2560?float(row):999.0f;
    auto gate=weight("gate"),up=weight("up"),down=weight("down",true);
    auto * y=qwen3_4b::build_fused(m.qwen3_4b_route->at(0).fused,0,ctx,&gate,&up,&down,x);
    std::fill_n(static_cast<float *>(y->data),9*2560,-777.0f);
    auto * graph=ggml_new_graph(ctx);ggml_build_forward_expand(graph,y);
    need(ggml_graph_compute_with_ctx(ctx,graph,2)==GGML_STATUS_SUCCESS,"graph compute");
    need(calls==std::vector<unsigned>({8,1}),"expected exactly one fused call per microbatch");
    need(stats->attempts==2 && stats->completed_tiles==(fail?1:2),"counter mismatch");
    need(stats->status==(fail?SP_TIMEOUT:SP_OK) && stats->published_projections==(fail?0:1),"publication/status");
    for(int row=0;row<9;++row)for(int col=0;col<2560;++col)
        need(std::abs(static_cast<float *>(y->data)[row*2560+col]-(fail?-777.0f:float(row)))<0.00001f,
             "strided input/output or partial failure publication");
    if(fail){
        need(ggml_graph_compute_with_ctx(ctx,graph,2)==GGML_STATUS_SUCCESS,"second graph dispatch");
        need(calls.size()==2,"failed route submitted another job");
    }
    down.ne[0]=2560;bool rejected=false;
    try{qwen3_4b::build_fused(m.qwen3_4b_route->at(0).fused,0,ctx,&gate,&up,&down,x);}
    catch(const std::runtime_error&){rejected=true;}
    need(rejected,"invalid down geometry accepted");ggml_free(ctx);
}
int main()try{
    check(false);check(true);
    llama_model_qwen3 m(llama_model_default_params());geometry(m);
    qwen3_4b::ModelRoute route{};
    route[0].fused=[](ggml_context*,ggml_tensor*x){return x;};
    route[0].gate=[](ggml_context*,ggml_tensor*,ggml_tensor*x){return x;};
    bool rejected=false;try{qwen3_4b::attach_route(m,std::move(route));}catch(const std::invalid_argument&){rejected=true;}
    need(rejected,"mixed fused/projection layer accepted");
    std::cout<<"PASS tensor control: 8+1 tiling, strided input, zero row, whole-output publication, failure latch, route geometry\n";
}catch(const std::exception&e){std::cerr<<e.what()<<'\n';return 1;}
