# Run after Vitis has produced the complete IP archive.
set root [file normalize [pwd]]
set hls $root/hls_build/hls
package_xo -xo_path $root/repacked.xo -kernel_xml $root/hls_build/kernel.xml -kernel_name w4a8_mlp -ip_directory $root/clean_ip -kernel_files [list $root/src/w4a8_mlp.cpp $root/src/mlp_postprocess.cpp] -hls_directory $hls/impl/misc/hls_files -kernel_json $hls/hls_data.json
puts "Completed package_xo"
exit
