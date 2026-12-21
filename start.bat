@echo off
setlocal
set "python=python"
if exist "%~dp0.venv\Scripts\python.exe" set "python=%~dp0.venv\Scripts\python.exe"
"%python%" -B -X utf8 "%~dp0tools\launch.py" %*
