# 在 D 盘短路径运行 Qwen3-4B 整层融合核的 Vitis HLS C 仿真与综合导出 XO。
param(
    [Parameter(Mandatory)]
    [ValidateSet('csim', 'synth', 'cosim')]
    [string]$Step,
    [ValidateSet('all', 'rtl')]
    [string]$CsimMode = 'all',
    [string]$BuildRoot = 'D:/temp/kv260_mlp_4b_v1',
    [string]$FusedDir = 'D:/temp/kv260_mlp_4b_v1/layer0_fused',
    [string]$SampleOutDir = 'D:/temp/kv260_mlp_4b_v1/layer0_samples',
    [string]$VitisRoot = 'D:/2026.1/2026.1/Vitis'
)

$ErrorActionPreference = 'Stop'
$BuildRoot = [IO.Path]::GetFullPath($BuildRoot).Replace('\', '/')
$FusedDir = [IO.Path]::GetFullPath($FusedDir).Replace('\', '/')
$SampleOutDir = [IO.Path]::GetFullPath($SampleOutDir).Replace('\', '/')
$source = "$BuildRoot/src"
$taskTemp = "$BuildRoot/$Step-tmp"
$userData = "$BuildRoot/$Step-xilinx-user"
$tclStore = "$BuildRoot/$Step-tcl"
$hlsDir = "$BuildRoot/hls_build"
New-Item -ItemType Directory -Force -Path $source,$taskTemp,$userData,$tclStore,$SampleOutDir | Out-Null

$stageFiles = @('w4a8_mlp.hpp','w4a8_mlp.cpp','mlp_postprocess.hpp','mlp_postprocess.cpp','tb_w4a8_mlp_4b.cpp','hls_w4a8_mlp_4b.cfg')
foreach ($name in $stageFiles) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $source -Force
}

Set-Location -LiteralPath $source
$cfg = 'run_w4a8_mlp_4b.cfg'
Copy-Item -LiteralPath 'hls_w4a8_mlp_4b.cfg' -Destination $cfg -Force
Add-Content -LiteralPath $cfg -Value @(
    "",
    "csim.argv=$FusedDir $SampleOutDir $CsimMode",
    "cosim.argv=$FusedDir $SampleOutDir rtl",
    "cosim.O=1"
)
$arguments = @('--mode','hls','--config',$cfg,'--work_dir',$hlsDir)

$env:TEMP = $taskTemp
$env:TMP = $taskTemp
$env:XILINX_LOCAL_USER_DATA = $userData
$env:XILINX_TCLSTORE_USERAREA = $tclStore
$env:PATH = "D:\codex-vitis-shims;D:\mingw64\bin;$env:PATH"
$env:CPATH = 'D:/2026.1/2026.1/win64/tools/auto_cc/include'
$env:MAKEFLAGS = '-j1 MKDIR=/cygdrive/d/codex-vitis-shims/mkdir.exe RM=/cygdrive/d/codex-vitis-shims/rm.exe CP=/cygdrive/d/codex-vitis-shims/cp.exe MV=/cygdrive/d/codex-vitis-shims/mv.exe RUNNING_LINUX=Windows_NT'
$env:RDI_PREPEND_PATH = 'D:\codex-vitis-shims;D:\2026.1\2026.1\Vivado\tps\mingw\6.2.0\win64.o\nt\bin;D:\mingw64\bin'

switch ($Step) {
    'csim' {
        & "$VitisRoot/bin/vitis-run.bat" --csim @arguments *> "$BuildRoot/csim.log"
    }
    'synth' {
        & "$VitisRoot/bin/v++.bat" --compile @arguments *> "$BuildRoot/synth.log"
    }
    'cosim' {
        & "$VitisRoot/bin/vitis-run.bat" --cosim @arguments *> "$BuildRoot/cosim.log"
    }
}
$exitCode = $LASTEXITCODE
Get-Content -LiteralPath "$BuildRoot/$Step.log" -Tail 40
exit $exitCode
