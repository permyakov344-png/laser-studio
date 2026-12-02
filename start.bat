@echo off
title Laser Studio
cd /d "%~dp0"

rem Prefer the bundled portable runtime (works with no Python installed).
rem Fall back to a system Python only if the runtime folder is missing.
set "PY="
if exist "%~dp0runtime\python.exe" set "PY=runtime\python.exe"
if defined PY goto :run

rem No bundled runtime: look for a system interpreter (dev mode)
set "PY=python"
"%PY%" --version >nul 2>nul && goto :deps
set "PY=py"
"%PY%" --version >nul 2>nul && goto :deps

echo [ERROR] Neither bundled runtime nor system Python found.
echo Re-copy the whole laser-studio folder (it must contain runtime\),
echo or install Python 3.11+ from https://www.python.org/downloads/
echo with the "Add python.exe to PATH" option ticked.
pause
exit /b 1

:deps
rem System Python only: make sure dependencies exist
"%PY%" -c "import fastapi, uvicorn, serial, ezdxf" >nul 2>nul
if errorlevel 1 (
    echo First run: installing dependencies, please wait...
    "%PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies. Internet access required.
        pause
        exit /b 1
    )
)

:run
echo.
echo Laser Studio is starting: http://127.0.0.1:8000
echo Open this page in your browser.
echo Close this window to stop the program.
echo.
"%PY%" -m uvicorn app.main:app --port 8000
pause
