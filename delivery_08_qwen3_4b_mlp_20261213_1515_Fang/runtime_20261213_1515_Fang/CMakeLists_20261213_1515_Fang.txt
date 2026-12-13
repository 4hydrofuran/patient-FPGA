cmake_minimum_required(VERSION 3.16)
project(qwen3_4b_w4a8 LANGUAGES CXX)

# Keep the original arithmetic and build the larger shape contract in its own
# namespace. The original Qwen3.5 reference is also used by frozen releases.
set(reference_dir "${CMAKE_CURRENT_SOURCE_DIR}/../../quant/reference")
set(abi_dir "${CMAKE_CURRENT_SOURCE_DIR}/../../modules/linear_A/qwen3_4b")
set(generated "${CMAKE_CURRENT_BINARY_DIR}/generated")
file(MAKE_DIRECTORY "${generated}")

function(read_reference filename expected_hash variable)
    set(input "${reference_dir}/${filename}")
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${input}")
    file(READ "${input}" contents)
    string(REPLACE "\r\n" "\n" contents "${contents}")
    string(SHA256 digest "${contents}")
    if(NOT digest STREQUAL expected_hash)
        message(FATAL_ERROR "Review the updated W4A8 reference before building: ${filename}")
    endif()
    string(REPLACE "namespace a04 {" "namespace qwen3_4b {" contents "${contents}")
    set(${variable} "${contents}" PARENT_SCOPE)
endfunction()

read_reference(w4a8.hpp 1dc2069f9ecc267ccdd8fd2f0d7b4c3ca001e91c10578e3af772fe0df3133710 header)
read_reference(w4a8.cpp 43800df586675c6b9d214db5a73fe13c1627385b0d6c426a20686b30d87e9734 source)
string(REPLACE "#include \"w4a8.hpp\"" "#include \"qwen3_4b_w4a8.hpp\"\n#include \"sp_linear_v1.h\"" source "${source}")
string(REPLACE "n_<=4864&&k_>=1&&k_<=4864&&t_>=1&&t_<=8"
               "n_<=SP_LINEAR_MAX_NK&&k_>=1&&k_<=SP_LINEAR_MAX_NK&&t_>=1&&t_<=SP_LINEAR_MAX_T" source "${source}")
file(WRITE "${generated}/qwen3_4b_w4a8.hpp" "${header}")
file(WRITE "${generated}/qwen3_4b_w4a8.cpp" "${source}")

add_library(qwen3_4b_w4a8 STATIC "${generated}/qwen3_4b_w4a8.cpp")
set_target_properties(qwen3_4b_w4a8 PROPERTIES POSITION_INDEPENDENT_CODE ON)
target_compile_features(qwen3_4b_w4a8 PUBLIC cxx_std_17)
target_compile_options(qwen3_4b_w4a8 PRIVATE -fno-fast-math -ffp-contract=off)
target_include_directories(qwen3_4b_w4a8 PUBLIC "${generated}" PRIVATE "${abi_dir}")
