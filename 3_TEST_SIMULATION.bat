@echo off
setlocal
cd /d "%~dp0"
title Shark Gaming-Ligaen Broadcast - PRACTICE SIMULATION

if not exist ".venv\Scripts\python.exe" (
    echo [!] First-time setup has not been run yet. Running 1_SETUP.bat now...
    call "%~dp01_SETUP.bat"
    if not exist ".venv\Scripts\python.exe" exit /b 1
)

".venv\Scripts\python.exe" tools\launch_helper.py --mode sim --port 8787 %*
if errorlevel 1 pause
