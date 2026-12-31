# 設計者へ配るexeを dist\OFViewer に作る (Python不要で動く)
param([string]$Dist = "dist", [string]$Work = "build")
Set-Location $PSScriptRoot
# 実行の記録に残す版 (Gitのコミット) を埋め込む
git describe --always --dirty "--exclude=*" | Set-Content -Encoding ascii ofviewer\_build.txt
& .venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --distpath $Dist --workpath $Work OFViewer.spec
