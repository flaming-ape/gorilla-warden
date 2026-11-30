@echo off
REM Gorilla Warden for Windows: run this from the unzipped folder (it asks for administrator rights once).
REM Unzip it straight under C:\ (C:\gorilla-warden) or under C:\Program Files: under Downloads or another folder
REM its user may change, the install is refused (that user could swap the program the service runs as SYSTEM).
REM Installs the background service (starts at boot, restarts on failure), adds the tray icon at sign-in,
REM and opens the setup page. Nothing to install first: Python is bundled.
setlocal
cd /d "%~dp0"
net session >nul 2>&1
if errorlevel 1 (
  REM the path goes through a variable: a quote in a folder name (O'Neil) can't break the command
  set "GW_SELF=%~f0"
  powershell -NoProfile -Command "Start-Process -FilePath $env:GW_SELF -Verb RunAs"
  exit /b
)
"%~dp0gorilla-warden.exe" service install --no-check
if errorlevel 1 (
  echo.
  echo Gorilla Warden could not be installed as a service. The message above says why.
  pause
  exit /b 1
)
REM installed; if it doesn't answer, this says why (e.g. another program on its port)
"%~dp0gorilla-warden.exe" service check
REM tray icon at every sign-in, for every account (HKLM, like the installer): this half runs elevated, possibly as
REM another account than the one signed in, whose HKCU this would be
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v GorillaWardenTray /f >nul 2>&1
reg add "HKLM\Software\Microsoft\Windows\CurrentVersion\Run" /v GorillaWardenTray /t REG_SZ /d "\"%~dp0gorilla-warden-tray.exe\"" /f >nul
REM the dashboard's Connect buttons on Windows are gorilla-warden:// links, handed to the tray (which asks first)
reg add "HKLM\Software\Classes\gorilla-warden" /ve /t REG_SZ /d "URL:Gorilla Warden" /f >nul
reg add "HKLM\Software\Classes\gorilla-warden" /v "URL Protocol" /t REG_SZ /d "" /f >nul
reg add "HKLM\Software\Classes\gorilla-warden\shell\open\command" /ve /t REG_SZ /d "\"%~dp0gorilla-warden-tray.exe\" --url \"%%1\"" /f >nul
REM through Explorer, so the tray runs as the signed-in user, not elevated
explorer.exe "%~dp0gorilla-warden-tray.exe"
timeout /t 3 /nobreak >nul
REM before the dashboard password is set, the setup page needs a one-time setup link (only an administrator can
REM make one: the service's data folder is SYSTEM+Administrators only); once it's set (a reinstall), setup-link
REM exits 1 and prints nothing on stdout, so this opens the plain dashboard
set "GW_URL=http://127.0.0.1:8780/"
REM (.\ = this folder, set by cd above: a quoted full path inside for /f breaks on some folder names)
for /f "delims=" %%L in ('.\gorilla-warden.exe setup-link 2^>nul') do set "GW_URL=%%L"
start "" "%GW_URL%"
echo.
echo Gorilla Warden is installed and running. The setup page is open in your browser.
echo If the setup page asks for a setup code, run as administrator: gorilla-warden.exe setup-link --open
echo To remove it, run uninstall.bat in this folder.
pause
