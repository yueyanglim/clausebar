@echo off
cd /d "%~dp0"

echo Stopping any existing ClauseBar instance...
taskkill /F /FI "IMAGENAME eq pythonw.exe" >nul 2>&1
timeout /t 1 /nobreak >nul

echo Installing / updating dependencies...
pip install -r requirements.txt --quiet

echo Starting ClauseBar (close this window to stop)...
start "" pythonw clausebar.py
