# 設計者へ配るexeを dist\Hitomede に作る (Python不要で動く)
param([string]$Dist = "dist", [string]$Work = "build")
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
# 実行の記録に残す版 (Gitのコミット) を埋め込む
git describe --always --dirty "--exclude=*" | Set-Content -Encoding ascii hitomede\_build.txt
& .venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --distpath $Dist --workpath $Work Hitomede.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
& .venv\Scripts\python.exe tools\collect_licenses.py (Join-Path $Dist "Hitomede")
if ($LASTEXITCODE -ne 0) { throw "License collection failed" }
Write-Warning "Before distributing, follow docs/DISTRIBUTION.md"
