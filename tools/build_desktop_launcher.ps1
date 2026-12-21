$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$compiler = Join-Path $env:SystemRoot 'Microsoft.NET/Framework/v4.0.30319/csc.exe'
$icon = Join-Path $project 'frontend/public/tavern.ico'
$output = Join-Path $project 'YTavern.exe'
& $compiler /nologo /target:winexe /optimize+ /codepage:65001 /reference:System.Windows.Forms.dll "/win32icon:$icon" "/out:$output" (Join-Path $PSScriptRoot 'desktop_launcher.cs')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
