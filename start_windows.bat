@echo off
setlocal
cd /d "%~dp0desktop_app"

rem Newest Python in the default install folder, otherwise the one on PATH
set "PY=python"
set "PYW=pythonw"
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python31*") do if exist "%%D\pythonw.exe" (
    set "PY=%%D\python.exe"
    set "PYW=%%D\pythonw.exe"
)

"%PY%" -c "import PySide6, numpy, serial" 2>nul || "%PY%" -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo Setup failed. Install Python 3.10 or newer from python.org, then run this file again.
    pause
    exit /b 1
)
start "" "%PYW%" app.py
