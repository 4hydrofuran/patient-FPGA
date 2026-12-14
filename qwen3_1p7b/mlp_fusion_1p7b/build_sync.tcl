open_project -reset hls_build
set_top w4a8_mlp
add_files src/w4a8_mlp.cpp -cflags "-ffp-contract=off"
add_files src/mlp_postprocess.cpp -cflags "-ffp-contract=off"
open_solution -reset hls -flow_target vitis
set_part xck26-sfvc784-2LV-c
create_clock -period 6.667
config_compile -unsafe_math_optimizations=false -pipeline_loops 0
rename ::open ::file_open
proc ::open {path args} {
    if {[string index $path 0] eq "|"} {
        puts "Pipeline [string range $path 0 110]"
        if {[string match -nocase "*clang*reflow*" $path]} {
            set log [file normalize [file join $::env(TEMP) clang_sync.txt]]
            set cmd [string range $path 1 end]
            puts "Running Clang synchronously"
            exec {*}$cmd > $log
            return [::file_open $log r]
        }
    }
    return [uplevel 1 [list ::file_open $path {*}$args]]
}
csynth_design
rename ::open {}
rename ::file_open ::open
export_design -format xo -output [file normalize w4a8_mlp.xo]
exit
