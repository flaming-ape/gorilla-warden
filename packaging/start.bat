@echo off
REM Start Gorilla Warden (proxy + dashboard). Keep this window open while it runs.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe ( echo Run install.bat first. & pause & exit /b 1 )
.venv\Scripts\python -m gw.app %*
pause
