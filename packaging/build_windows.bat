@echo off
rem Build dist\PixMob Encore.exe (double-click to run, no Python needed)
setlocal
cd /d "%~dp0.."
py -3 -m venv .venv_build || exit /b 1
call .venv_build\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r desktop_app\requirements.txt pyinstaller || exit /b 1
pyinstaller --noconfirm --clean packaging\pixmob.spec || exit /b 1
echo.
echo Done: dist\PixMob Encore.exe
