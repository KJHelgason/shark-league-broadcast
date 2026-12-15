@echo off
setlocal
cd /d "%~dp0"
title Shark Gaming-Ligaen Broadcast - Check for Updates

echo.
echo ==================================================================
echo   SHARK GAMING-LIGAEN BROADCAST - AUTO UPDATER
echo ==================================================================
echo.

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" tools\auto_updater.py %*
    goto :DONE
)

where py >nul 2>&1
if not errorlevel 1 (
    py -3 tools\auto_updater.py %*
    goto :DONE
)

where python >nul 2>&1
if not errorlevel 1 (
    python tools\auto_updater.py %*
    goto :DONE
)

echo [!] Python was not found. Please run 1_SETUP.bat first.

:DONE
echo.
pause
exit /b 0
