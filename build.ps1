# 設計者へ配るexeを dist\OFViewer に作る (Python不要で動く)
Set-Location $PSScriptRoot
& .venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --name OFViewer `
    --hidden-import vtkmodules.util.data_model --hidden-import vtkmodules.util.execution_model `
    --exclude-module matplotlib --exclude-module tkinter --exclude-module PIL main.py
