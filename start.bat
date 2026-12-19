@echo off
chcp 65001 >nul
title TRS Workflow
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

echo ============================================================
echo   TRS Workflow - Equipment ^& Maintenance System
echo ============================================================
echo.

python -c "import flask, waitress, openpyxl, requests" >nul 2>nul
if errorlevel 1 (
    echo [!] Installing required packages for the first time...
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo [ERROR] Package installation failed. Check your internet connection.
        pause
        exit /b 1
    )
)

python run.py
if errorlevel 1 (
    echo.
    echo [ERROR] The server stopped unexpectedly. See the messages above.
    pause
)
