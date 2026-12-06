#pragma once
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <openssl/evp.h>
#include <stdexcept>
#include <string>

namespace qwen4b_trace {
inline bool enabled() {
    static const bool trace = [] {
        const char * value = std::getenv("QWEN3_4B_TRACE_JOBS");
        return value && std::strcmp(value, "1") == 0;
    }();
    return trace;
}

inline std::string hex(const unsigned char * p, size_t n) {
    static constexpr char digits[] = "0123456789abcdef";
    std::string result(2*n, '0');
    for (size_t i=0; i<n; ++i) {
        result[2*i]=digits[p[i]>>4];
        result[2*i+1]=digits[p[i]&15];
    }
    return result;
}

inline void record(unsigned long long job, unsigned long long handle, unsigned t, unsigned n, unsigned k,
                   const unsigned char * meta, const void * output, size_t bytes) {
    unsigned char sha[EVP_MAX_MD_SIZE];
    unsigned length=0;
    if (!EVP_Digest(output,bytes,sha,&length,EVP_sha256(),nullptr) || length!=32)
        throw std::runtime_error("output digest failed");
#ifdef SP_LINEAR_CONTROL_TEST
    const char * domain="CONTROL_TEST";
#else
    const char * domain="XRT";
#endif
    if (std::fprintf(stderr,"KV260_JOB_RETURN %s %llu %llu %u %u %u %s %s\n",
                     domain,job,handle,t,n,k,hex(meta,40).c_str(),hex(sha,length).c_str())<0)
        throw std::runtime_error("job receipt write failed");
}
}
