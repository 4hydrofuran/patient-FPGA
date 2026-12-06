# 在 D 盘短路径运行 4B 适配版线性核的 Vitis HLS C 仿真与综合导出 XO。
param(
    [Parameter(Mandatory)]
    [ValidateSet('csim', 'synth', 'cosim')]
    [string]$Step,
    [string]$BuildRoot = 'D:/temp/kv260_linear_4b_v1',
    [string]$VitisRoot = 'D:/2026.1/2026.1/Vitis'
)

$ErrorActionPreference = 'Stop'
$BuildRoot = [IO.Path]::GetFullPath($BuildRoot).Replace('\', '/')
$source = "$BuildRoot/src"
$taskTemp = "$BuildRoot/$Step-tmp"
$userData = "$BuildRoot/$Step-xilinx-user"
$tclStore = "$BuildRoot/$Step-tcl"
$hlsDir = "$BuildRoot/hls_build"
New-Item -ItemType Directory -Force -Path $source,$taskTemp,$userData,$tclStore | Out-Null

$stageFiles = @('w4a8_linear_v1.hpp','w4a8_prefill_v1.cpp','tb_w4a8_linear_4b.cpp','hls_w4a8_linear_4b.cfg')
foreach ($name in $stageFiles) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $source -Force
}

Set-Location -LiteralPath $source
$cfg = 'hls_w4a8_linear_4b.cfg'
$arguments = @('--mode','hls','--config',$cfg,'--work_dir',$hlsDir)

$env:TEMP = $taskTemp
$env:TMP = $taskTemp
$env:XILINX_LOCAL_USER_DATA = $userData
$env:XILINX_TCLSTORE_USERAREA = $tclStore
$env:PATH = "D:\codex-vitis-shims;D:\mingw64\bin;$env:PATH"
$env:CPATH = 'D:/2026.1/2026.1/win64/tools/auto_cc/include'
$env:MAKEFLAGS = 'MKDIR=/cygdrive/d/codex-vitis-shims/mkdir.exe RM=/cygdrive/d/codex-vitis-shims/rm.exe CP=/cygdrive/d/codex-vitis-shims/cp.exe MV=/cygdrive/d/codex-vitis-shims/mv.exe RUNNING_LINUX=Windows_NT'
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
