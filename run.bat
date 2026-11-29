@echo off
setlocal

cd /d "%~dp0"

set "VENV_PY=%~dp0.venv\Scripts\python.exe"
if not exist "%VENV_PY%" (
    echo [ERROR] Virtual environment not found at "%VENV_PY%".
    echo Create it first with:
    echo   python -m venv .venv
    echo   .venv\Scripts\python -m pip install flask flask-sock
    pause
    exit /b 1
)

if not defined NOTES_DIR set "NOTES_DIR=%~dp0data"
if not defined IMAGES_DIR set "IMAGES_DIR=%~dp0user-images"
if not defined PORT set "PORT=8000"

echo Starting web-note on http://127.0.0.1:%PORT%
echo   NOTES_DIR=%NOTES_DIR%
echo   IMAGES_DIR=%IMAGES_DIR%
"%VENV_PY%" "%~dp0app.py"
