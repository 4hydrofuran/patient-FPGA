// Appended to B's unmodified scalar reference; no HLS or model inference.
int main(int argc,char ** argv) {
    using namespace mlp_batch;
    if(argc!=8)return 2;
    const int tokens=std::stoi(argv[6]);
    if(tokens<1 || tokens>8)return 2;
    std::vector<std::uint8_t> w(kTotalWeightBytes);
    std::vector<float> sw(kProjectionCount*kScaleCount),sx(tokens),actual(tokens*kModelWidth),expected;
    std::vector<std::int8_t> x(tokens*kModelWidth);
    if(!read_bytes(argv[1],w.data(),w.size()) ||
       !read_bytes(argv[2],sw.data(),sw.size()*sizeof(float)) ||
       !read_bytes(argv[3],x.data(),x.size()) ||
       !read_bytes(argv[4],sx.data(),sx.size()*sizeof(float)) ||
       !read_bytes(argv[5],actual.data(),actual.size()*sizeof(float))) return 2;
    const auto status=mlp_ref(w,sw,x,sx,tokens,expected);
    if(status!=kOk)return 1;
    if(!write_bytes(argv[7],expected.data(),expected.size()*sizeof(float)))return 2;
    size_t different=0,nonfinite=0;
    double max_abs=0.0;
    for(size_t i=0;i<actual.size();++i) {
        different += float_bits(actual[i])!=float_bits(expected[i]);
        if(!std::isfinite(actual[i]) || !std::isfinite(expected[i]))++nonfinite;
        else max_abs=std::max(max_abs,std::fabs(double(actual[i])-double(expected[i])));
    }
    std::cout<<"{\"tokens\":"<<tokens<<",\"elements\":"<<actual.size()
             <<",\"bit_mismatches\":"<<different<<",\"nonfinite\":"<<nonfinite
             <<",\"max_abs_error\":"<<max_abs<<"}\n";
    return different==0 && nonfinite==0 ? 0:1;
}
