param([Parameter(Mandatory)][string]$BuildRoot)
$ErrorActionPreference='Stop'
$root=(Resolve-Path $BuildRoot).Path
Set-Location -LiteralPath $root
$env:TEMP="$root/synth-tmp"
$env:TMP=$env:TEMP
$env:XILINX_LOCAL_USER_DATA="$root/synth-xilinx-user"
$env:XILINX_TCLSTORE_USERAREA="$root/synth-tcl"
New-Item -ItemType Directory -Force -Path $env:TEMP,$env:XILINX_LOCAL_USER_DATA,$env:XILINX_TCLSTORE_USERAREA | Out-Null
$ip="$root/hls_build/hls/impl/ip/xilinx_com_hls_w4a8_mlp_1_0.zip"
Expand-Archive -LiteralPath $ip -DestinationPath "$root/clean_ip"
Copy-Item "$PSScriptRoot/package.tcl" "$root/package.tcl" -Force
& D:/2026.1/2026.1/Vivado/bin/vivado.bat -mode batch -notrace -source package.tcl *> package.log
$rc=$LASTEXITCODE
Get-Content package.log -Tail 12
exit $rc
