@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Shark Gaming-Ligaen Broadcast - One-Time Setup

echo.
echo ==================================================================
echo   SHARK GAMING-LIGAEN BROADCAST - ONE-TIME CASTER SETUP
echo ==================================================================
echo.

set "PY_EXE="
set "PY_ARGS="

call :FIND_PYTHON
if defined PY_EXE goto :HAVE_PYTHON

echo [!] Python 3.10+ was not found on this PC.
where winget >nul 2>&1
if errorlevel 1 goto :MANUAL_PYTHON

echo [+] Installing Python 3.12 automatically via Windows Package Manager...
echo     Please accept any Windows prompt if one appears.
echo.
winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
echo.

call :FIND_PYTHON
if defined PY_EXE goto :HAVE_PYTHON

echo [+] Python 3.12 was installed!
echo     Please CLOSE this window and double-click 1_SETUP.bat once more so Windows refreshes PATH.
pause
exit /b 0

:MANUAL_PYTHON
echo.
echo     Please install Python 3.11 or 3.12 from:
echo       https://www.python.org/downloads/
echo.
echo     IMPORTANT: Check "Add python.exe to PATH" on the first screen of the installer!
echo     Then double-click 1_SETUP.bat again.
echo.
pause
exit /b 1

:HAVE_PYTHON
echo [+] Using Python: "%PY_EXE%" %PY_ARGS%
if exist ".venv\Scripts\python.exe" goto :HAVE_VENV

echo [+] Creating isolated virtual environment in .venv ...
"%PY_EXE%" %PY_ARGS% -m venv .venv
if errorlevel 1 (
    echo.
    echo [!] Failed to create .venv using "%PY_EXE%" %PY_ARGS%.
    echo     Try reinstalling Python 3.12 from https://www.python.org/downloads/ and re-running 1_SETUP.bat.
    echo.
    pause
    exit /b 1
)

:HAVE_VENV
echo [+] Installing lightweight dependencies - usually takes ~10 seconds...
".venv\Scripts\python.exe" -m pip install --upgrade pip --disable-pip-version-check --quiet
".venv\Scripts\python.exe" -m pip install -r requirements.txt --disable-pip-version-check
if errorlevel 1 (
    echo.
    echo [!] Dependency install failed. Check your internet connection and retry 1_SETUP.bat.
    echo.
    pause
    exit /b 1
)

echo.
".venv\Scripts\python.exe" tools\setup_caster.py
if errorlevel 1 (
    echo.
    echo [!] Caster setup helper reported an error above.
    echo.
    pause
    exit /b 1
)

echo.
pause
exit /b 0

:FIND_PYTHON
set "PY_EXE="
set "PY_ARGS="

where py >nul 2>&1
if not errorlevel 1 (
    py -3 -c "import sys; sys.exit(0 if sys.version_info.major >= 3 and sys.version_info.minor >= 10 else 1)" >nul 2>&1
    if not errorlevel 1 (
        set "PY_EXE=py"
        set "PY_ARGS=-3"
        exit /b 0
    )
)

where python >nul 2>&1
if not errorlevel 1 (
    python -c "import sys; sys.exit(0 if sys.version_info.major >= 3 and sys.version_info.minor >= 10 else 1)" >nul 2>&1
    if not errorlevel 1 (
        set "PY_EXE=python"
        set "PY_ARGS="
        exit /b 0
    )
)

for %%V in (314 313 312 311 310) do (
    if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" (
        "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" -c "import sys; sys.exit(0 if sys.version_info.major >= 3 and sys.version_info.minor >= 10 else 1)" >nul 2>&1
        if not errorlevel 1 (
            set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
            set "PY_ARGS="
            exit /b 0
        )
    )
    if exist "C:\Program Files\Python%%V\python.exe" (
        "C:\Program Files\Python%%V\python.exe" -c "import sys; sys.exit(0 if sys.version_info.major >= 3 and sys.version_info.minor >= 10 else 1)" >nul 2>&1
        if not errorlevel 1 (
            set "PY_EXE=C:\Program Files\Python%%V\python.exe"
            set "PY_ARGS="
            exit /b 0
        )
    )
)
exit /b 0
