@echo off
setlocal
cd /d "%~dp0"
echo [1/2] Installing dependencies for DveVault...
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies. Make sure Python is installed and added to PATH.
    pause
    exit /b 1
)
echo.
echo [2/2] Building portable DveVault.exe...
python -m PyInstaller --noconfirm --onefile --windowed --name "DveVault" --icon "icon.ico" --add-data "splash.gif;." --add-data "icon.ico;." main.py
if errorlevel 1 (
    echo [ERROR] Build failed.
    pause
    exit /b 1
)
echo.
echo [OK] Done! Your executable is ready at: dist\DveVault.exe
pause
