@echo off
REM Removes the Gorilla Warden service and tray icon. Your settings and usage history are kept unless you
REM add --purge (then you're asked to type DELETE first).
setlocal
cd /d "%~dp0"
net session >nul 2>&1
if errorlevel 1 (
  REM path and arguments go through variables: a quote in a folder name (O'Neil) can't break the command,
  REM and with no arguments -ArgumentList is left out (an empty one makes PowerShell refuse to start it)
  set "GW_SELF=%~f0"
  set "GW_ARGS=%*"
  powershell -NoProfile -Command "if ($env:GW_ARGS) { Start-Process -FilePath $env:GW_SELF -ArgumentList $env:GW_ARGS -Verb RunAs } else { Start-Process -FilePath $env:GW_SELF -Verb RunAs }"
  exit /b
)
"%~dp0gorilla-warden.exe" service uninstall %*
REM 2: the --purge confirmation was declined and the service is still running; don't stop it or the tray
if "%errorlevel%"=="2" (
  echo Nothing was removed.
  pause
  exit /b 2
)
REM anything else that failed (the message above says what): the service may still be there, so leave it all
if errorlevel 1 (
  echo Gorilla Warden could not be removed. Nothing else was changed.
  pause
  exit /b 1
)
REM the service has stopped cleanly; what's left running is the tray icon
taskkill /F /IM gorilla-warden-tray.exe >nul 2>&1
taskkill /F /IM gorilla-warden.exe >nul 2>&1
reg delete "HKLM\Software\Microsoft\Windows\CurrentVersion\Run" /v GorillaWardenTray /f >nul 2>&1
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v GorillaWardenTray /f >nul 2>&1
reg delete "HKLM\Software\Classes\gorilla-warden" /f >nul 2>&1
echo.
echo Done. You can now delete this folder.
pause
