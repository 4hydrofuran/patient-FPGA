# Run the Vitis-generated executable directly when MSYS tee cannot start.
param([Parameter(Mandatory)][string]$BuildRoot,
      [string]$FusedDir='synthetic',
      [ValidateSet('all','rtl')][string]$Mode='all',
      [string]$VitisRoot='D:/2026.1/2026.1/Vitis')
$ErrorActionPreference='Stop'
$root=(Resolve-Path -LiteralPath $BuildRoot).Path
$dir="$root/hls_build/hls/csim/build"
$exe=Get-Item -LiteralPath "$dir/csim.exe"
foreach ($file in Get-ChildItem "$PSScriptRoot/*" -Include *.cpp,*.hpp,*.cfg) {
    $stage=Get-Item -LiteralPath "$root/src/$($file.Name)"
    if ($stage.LastWriteTimeUtc -gt $exe.LastWriteTimeUtc -or
        (Get-FileHash $file.FullName).Hash -ne (Get-FileHash $stage.FullName).Hash) {
        throw "Rebuild csim before using $($file.Name)"
    }
}
if ($FusedDir -ne 'synthetic') { $FusedDir=(Resolve-Path $FusedDir).Path }
$env:PATH=(((Get-Content "$dir/env.json" -Raw | ConvertFrom-Json).PATH) -join ';')+";$VitisRoot/win64/lib/csim;$VitisRoot/lib/win64.o;$env:PATH"
$env:TEMP="$root/csim-tmp"
$env:TMP=$env:TEMP
Set-Location -LiteralPath $dir
& $exe.FullName $FusedDir "$root/layer0_samples" $Mode *> "$root/csim_direct.log"
$rc=$LASTEXITCODE
Get-Content "$root/csim_direct.log"
exit $rc
