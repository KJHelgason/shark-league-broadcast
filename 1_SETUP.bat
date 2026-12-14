@echo off
setlocal
cd /d "%~dp0"
title Shark Gaming-Ligaen Broadcast - One-Time Setup

echo.
echo ==================================================================
echo   SHARK GAMING-LIGAEN BROADCAST - ONE-TIME CASTER SETUP
echo ==================================================================
echo.

set "PY_CMD="
where py >nul 2>&1 && (
    py -3 --version >nul 2>&1 && set "PY_CMD=py -3"
)
if not defined PY_CMD (
    where python >nul 2>&1 && (
        python --version >nul 2>&1 && set "PY_CMD=python"
    )
)

if not defined PY_CMD (
    echo [!] Python 3 was not found on this PC.
    where winget >nul 2>&1 && (
        echo     Installing Python 3.12 automatically via Windows Package Manager...
        winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
        echo.
        echo     Python installed! Please CLOSE this window and double-click 1_SETUP.bat again.
        pause
        exit /b 0
    )
    echo     Please install Python 3.11+ from https://www.python.org/downloads/
    echo     (IMPORTANT: Check "Add python.exe to PATH" during install!)
    echo     Then double-click 1_SETUP.bat again.
    pause
    exit /b 1
)

echo [+] Using Python: %PY_CMD%
if not exist ".venv\Scripts\python.exe" (
    echo [+] Creating isolated virtual environment (.venv)...
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo [!] Failed to create .venv. Please re-run as normal user or reinstall Python.
        pause
        exit /b 1
    )
)

echo [+] Installing lightweight dependencies (~5 seconds)...
".venv\Scripts\python.exe" -m pip install --upgrade pip --quiet
".venv\Scripts\python.exe" -m pip install -r requirements.txt --quiet
if errorlevel 1 (
    echo [!] Dependency install failed. Check your internet connection and retry.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" tools\setup_caster.py
pause
