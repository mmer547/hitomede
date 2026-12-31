@echo off
rem You can also drop a result file or folder onto this file.
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0main.py" %*
