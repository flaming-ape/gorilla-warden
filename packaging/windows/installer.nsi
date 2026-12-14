; Copyright 2026 Flaming Ape LLC
; SPDX-License-Identifier: Apache-2.0
;
; Windows installer (one .exe) for the standalone app. Built by packaging/make_windows_installer.py:
;   makensis /DVERSION=<ver> /DSRC=<dist\bundle\gorilla-warden> /DOUT=<installer.exe> /DICON=<.ico> [/DSIGN_CMD=...] installer.nsi
; Installs per machine in Program Files, installs the background service (starts at boot, restarts on failure),
; adds the tray icon at sign-in and Start menu entries, and registers in Settings > Apps for a clean uninstall.
; Settings and usage history (%ProgramData%\GorillaWarden) are kept on uninstall unless "Also delete settings and
; usage history" is ticked (or /PURGE is given to a silent uninstall: uninstall.exe /S /PURGE).
;
; Signing, two ways:
; - SIGN_CMD (a command with %1 for the file, e.g. signtool sign ... "%1"): makensis signs the installer and the
;   uninstaller as it builds them.
; - A signing step that runs between builds (release.yml's Trusted Signing action can't be a makensis command):
;   1. /DUNINST_STUB /DUNINST_OUT=<dir\uninstall.exe> builds a small stub that, when run, only writes the
;      uninstaller to UNINST_OUT and quits (the usual NSIS way to sign an uninstaller);
;   2. sign UNINST_OUT;
;   3. /DSIGNED_UNINST=<dir\uninstall.exe> builds the installer with that signed file as its uninstall.exe;
;   4. sign the installer.
;   Without SIGNED_UNINST the installer writes its own uninstall.exe, unsigned unless SIGN_CMD was given.

Unicode true
ManifestDPIAware true
SetCompressor /SOLID lzma
; admin in the stub too: the uninstaller it writes gets the stub's manifest (asInvoker would leave the service behind)
RequestExecutionLevel admin
!ifdef UNINST_STUB
  SilentInstall silent
!endif

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"
!include "x64.nsh"

!define APP "Gorilla Warden"
!define SVC "GorillaWarden"
!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\${SVC}"
!define RUN_KEY "Software\Microsoft\Windows\CurrentVersion\Run"
!define LINK_KEY "Software\Classes\gorilla-warden"
!define AUMID_KEY "Software\Classes\AppUserModelId\FlamingApe.GorillaWarden.Notices"   ; gw/tray.py APP_ID
!define AUMID_OLD_KEY "Software\Classes\AppUserModelId\FlamingApe.GorillaWarden"   ; gw/tray.py OLD_APP_IDS (to 0.6.3)
!define DASHBOARD "http://127.0.0.1:8780/"

!ifdef SIGN_CMD
  !finalize '${SIGN_CMD}'
  !uninstfinalize '${SIGN_CMD}'
!endif

Name "${APP}"
OutFile "${OUT}"
InstallDir "$PROGRAMFILES64\${APP}"
; an upgrade goes where the last install went: read in .onInit (InstallDirRegKey can't, see there)
BrandingText "${APP} ${VERSION}"
VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "${APP}"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "CompanyName" "Flaming Ape LLC"
VIAddVersionKey "LegalCopyright" "Copyright 2026 Flaming Ape LLC. Apache-2.0."
VIAddVersionKey "FileDescription" "${APP} setup"

!define MUI_ABORTWARNING
!define MUI_ICON "${ICON}"
!define MUI_UNICON "${ICON}"
!define MUI_WELCOMEFINISHPAGE_BITMAP "${__FILEDIR__}\welcome.bmp"   ; the full Flaming Ape logo (initech, Nov 12), 2x: packaging/make_installer_art.py
!define MUI_WELCOMEPAGE_TEXT "This installs ${APP} ${VERSION}: spend and usage control for your AI agents.$\r$\n$\r$\nIt runs in the background as a Windows service (it starts with Windows and restarts if it fails) and adds a tray icon. Nothing else needs to be installed.$\r$\n$\r$\nWhen it's done, the setup page opens in your browser.$\r$\n$\r$\nGorilla Warden works with agents running on the same computer it's installed on. It doesn't see AI used in a web browser or phone app (claude.ai, ChatGPT, Grok), agents on other computers or in the cloud, or programs that send requests directly to a provider without going through Gorilla Warden."
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "${SRC}\EULA.txt"   ; the EULA (audit HAL-012): "I Agree" to go on; /S skips it, as the EULA says
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE DirectoryLeave
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_TEXT "${APP} is installed and running.$\r$\n$\r$\nThe setup page connects your provider and your first agent. You can open it any time from the tray icon or the Start menu."
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_TEXT "Open the setup page"
!define MUI_FINISHPAGE_RUN_FUNCTION OpenDashboard
!insertmacro MUI_PAGE_FINISH

; after "Uninstall" is confirmed, a plain question about the data folder (the initech's review 8, note 9), No the default
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE un.AskDeleteData
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "English"

Function .onInit
!ifdef UNINST_STUB
  WriteUninstaller "${UNINST_OUT}"
  Quit
!endif
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP "${APP} needs 64-bit Windows." /SD IDOK
    Abort
  ${EndIf}
  SetRegView 64
  ; the uninstall key is written in the 64-bit view; InstallDirRegKey reads before .onInit, in the 32-bit view, so
  ; it never found it and an upgrade of an install in another folder went to Program Files next to the old copy.
  ; A folder given with /D= is kept
  ${If} $INSTDIR == "$PROGRAMFILES64\${APP}"
    ReadRegStr $0 HKLM "${UNINST_KEY}" "InstallLocation"
    ${If} $0 != ""
      StrCpy $INSTDIR $0
    ${EndIf}
  ${EndIf}
FunctionEnd

!ifndef UNINST_STUB
Var CheckCopy
!endif
Var DataDirArg

; Would `service install` refuse these folders (a folder above the program or data folder that other accounts may
; change, e.g. C:\Tools\Gorilla Warden: C:\Tools lets every user rename what's in it; a custom folder holding
; other files)? Asked
; before anything is changed: the section stops and removes the old service first, so a refusal only at the end left
; an upgrade with no service at all and every connected agent failing (Nov 1). Runs the new program from a copy in
; the installer's own temporary folder (deleted when it closes), made once. $0: 3 = refused ($1 says why); anything
; else (also a copy that couldn't be run, e.g. a policy against programs in Temp) goes on, and install still checks.
Function CheckFolders
!ifndef UNINST_STUB
  ${If} $CheckCopy == ""
    InitPluginsDir
    SetOutPath "$PLUGINSDIR\gwcheck"
    File /r /x install.bat /x uninstall.bat /x gorilla-warden-tray.exe "${SRC}\*.*"
    SetOutPath "$PLUGINSDIR"
    StrCpy $CheckCopy "$PLUGINSDIR\gwcheck\gorilla-warden.exe"
  ${EndIf}
  Delete "$PLUGINSDIR\gwdatadir.txt"
  nsExec::ExecToStack '"$CheckCopy" service check-folders --program-dir "$INSTDIR" --data-dir-out "$PLUGINSDIR\gwdatadir.txt"'
  Pop $0
  Pop $1
!else
  StrCpy $0 0
!endif
FunctionEnd

Function DirectoryLeave
  Call CheckFolders
  ${If} $0 == 3
    MessageBox MB_ICONSTOP "$1" /SD IDOK
    Abort       ; stays on this page: choose another folder
  ${EndIf}
FunctionEnd

Var SetupUrl

; Before the dashboard password is set, the setup page needs a one-time setup link (gw/setup.py): only an
; administrator can make one, since the service's data folder is SYSTEM+Administrators only. Opens that link, or
; the plain dashboard once a password is set (an upgrade: setup-link exits 1) or if no link could be made.
Function OpenDashboard
  ${If} $SetupUrl == ""
    nsExec::ExecToStack '"$INSTDIR\gorilla-warden.exe" setup-link'
    Pop $0
    Pop $1
    ${If} $0 == 0
      ; trim the line end(s) the program printed after the link
      ${Do}
        StrCpy $2 $1 1 -1
        ${If} $2 == "$\r"
        ${OrIf} $2 == "$\n"
        ${OrIf} $2 == " "
          StrCpy $1 $1 -1
        ${Else}
          ${ExitDo}
        ${EndIf}
      ${Loop}
      StrCpy $2 $1 7
      ${If} $2 == "http://"
        StrCpy $SetupUrl $1
      ${EndIf}
    ${EndIf}
  ${EndIf}
  ${If} $SetupUrl != ""
    ExecShell "open" "$SetupUrl"
  ${Else}
    ExecShell "open" "${DASHBOARD}"
  ${EndIf}
FunctionEnd

; Deletes a folder and everything in it, as the uninstaller (an administrator) does, without following links.
; NSIS's own RMDir /r follows a directory junction, at the top and inside, and empties the folder it points to
; (NSIS 3.10 on the Windows test PC, Nov 1). Any user may make C:\ProgramData\GorillaWarden while it's missing (a
; service that used another --data-dir), for instance as a junction to a folder only administrators may change.
; cmd's rd /s removes a junction itself and leaves its target alone (same PC). /d: no AutoRun commands.
!macro RemoveTree path
  nsExec::Exec '"$SYSDIR\cmd.exe" /d /c rd /s /q "${path}"'
  Pop $0
!macroend

; Stops and removes the service (any earlier install, including the zip's install.bat) and the tray icon.
; Settings are not touched. Waits until Windows has really deleted the service, so it can be created again.
!macro RemoveService un
Function ${un}RemoveService
  nsExec::ExecToLog 'sc.exe stop ${SVC}'
  Pop $0
  ; let it stop on its own first (up to 20 s): its processes finish their requests and write their usage rows.
  ; taskkill below is only for what's left
  StrCpy $1 0
  ${Do}
    nsExec::Exec 'cmd.exe /c sc.exe query ${SVC} | find "STOP_PENDING"'
    Pop $0
    ${If} $0 != 0
      ${Break}
    ${EndIf}
    IntOp $1 $1 + 1
    ${If} $1 > 40
      ${Break}
    ${EndIf}
    Sleep 500
  ${Loop}
  nsExec::ExecToLog 'sc.exe delete ${SVC}'
  Pop $0
  nsExec::ExecToLog 'taskkill /F /T /IM gorilla-warden.exe'
  Pop $0
  nsExec::ExecToLog 'taskkill /F /IM gorilla-warden-tray.exe'
  Pop $0
  StrCpy $1 0
  ${Do}
    nsExec::Exec 'sc.exe query ${SVC}'
    Pop $0
    ${If} $0 != 0
      ${Break}
    ${EndIf}
    IntOp $1 $1 + 1
    ${If} $1 > 30
      DetailPrint "The old service is still being removed by Windows; continuing."
      ${Break}
    ${EndIf}
    Sleep 1000
  ${Loop}
FunctionEnd
!macroend
!insertmacro RemoveService ""
!insertmacro RemoveService "un."

Section "${APP}"
  ; per machine, like the service: the tray and the Start menu are for everyone who signs in, not only for the
  ; account that approved the administrator prompt (it can be a different one)
  SetShellVarContext all
  ; again here: a silent install (/S) has no folder page
  Call CheckFolders
  ${If} $0 == 3
    DetailPrint "$1"
    MessageBox MB_ICONSTOP "${APP} can't be installed in $INSTDIR:$\r$\n$\r$\n$1$\r$\n$\r$\nNothing was changed; an earlier ${APP} keeps running." /SD IDOK
    SetErrorLevel 2
    Abort
  ${ElseIf} $0 != 0
    DetailPrint "Couldn't check the install folder in advance; it is checked during the install instead. (Advanced: folder check exit code $0.)"
  ${EndIf}
  ; the data folder the installed service uses, if it isn't the default one (a service installed with --data-dir):
  ; once RemoveService has removed it, `service install` can't find it any more and took the default folder, so the
  ; upgraded service started with no settings and every connected agent failed (Nov 1). No file: the default.
  StrCpy $DataDirArg ""
  ${If} $0 == 0
    ClearErrors
    FileOpen $2 "$PLUGINSDIR\gwdatadir.txt" r
    ${IfNot} ${Errors}
      FileReadUTF16LE $2 $3
      FileClose $2
      ${If} $3 != ""
        StrCpy $DataDirArg ' --data-dir "$3"'
        DetailPrint "Keeping the data folder the earlier service used: $3"
      ${EndIf}
    ${EndIf}
  ${EndIf}
  DetailPrint "Stopping any earlier ${APP} service (your settings are kept)..."
  Call RemoveService

!ifndef UNINST_STUB
  ; the earlier version's program files go first: copying over them left every file the new version no longer has,
  ; and the program still loaded some of them (Windows test PC, Dec 1: 0.6.x's _internal\ucrtbase.dll stayed and
  ; was loaded by the upgraded 0.7.0 service). Only the program's own folder; settings live elsewhere.
  !insertmacro RemoveTree "$INSTDIR\_internal"
!endif
  SetOutPath "$INSTDIR"
!ifndef UNINST_STUB
  File /r /x install.bat /x uninstall.bat "${SRC}\*.*"
!endif
!ifdef SIGNED_UNINST
  ; the uninstaller code is still compiled, for the stub; this build only carries the stub's signed output
  !pragma warning disable 6020
  File "/oname=uninstall.exe" "${SIGNED_UNINST}"
!else
  WriteUninstaller "$INSTDIR\uninstall.exe"
!endif

  WriteRegStr HKLM "${UNINST_KEY}" "DisplayName" "${APP}"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKLM "${UNINST_KEY}" "Publisher" "Flaming Ape LLC"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\gorilla-warden.exe"
  WriteRegStr HKLM "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKLM "${UNINST_KEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKLM "${UNINST_KEY}" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
  WriteRegDWORD HKLM "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKLM "${UNINST_KEY}" "NoRepair" 1

  DetailPrint "Installing the background service..."
  nsExec::ExecToStack '"$INSTDIR\gorilla-warden.exe" service install --no-check$DataDirArg'
  Pop $0
  Pop $1
  DetailPrint "$1"
  ${If} $0 != 0
    MessageBox MB_ICONSTOP "${APP}'s files were copied, but it couldn't be set up to run in the background, so it isn't running. Your settings and history were not deleted.$\r$\n1. Click OK.$\r$\n2. Restart your computer and run the installer again.$\r$\n3. If it fails again, email support@flamingape.ai with a screenshot of this box.$\r$\n$\r$\nAdvanced: $1" /SD IDOK
    SetErrorLevel 2
    Abort
  ${EndIf}

  ; it's installed either way; if it doesn't answer, say why now (e.g. another program on its port) rather than
  ; leaving the user with a setup page that doesn't open
  DetailPrint "Waiting for ${APP} to answer..."
  nsExec::ExecToStack '"$INSTDIR\gorilla-warden.exe" service check --wait 45'
  Pop $0
  Pop $1
  DetailPrint "$1"
  ${If} $0 != 0
    MessageBox MB_ICONEXCLAMATION "$1" /SD IDOK
  ${EndIf}

  ; tray icon at every sign-in (all users) and now; an earlier zip install put it in HKCU
  DeleteRegValue HKCU "${RUN_KEY}" "GorillaWardenTray"
  WriteRegStr HKLM "${RUN_KEY}" "GorillaWardenTray" '"$INSTDIR\gorilla-warden-tray.exe"'
  ; the dashboard's Connect buttons on Windows are gorilla-warden:// links; Windows hands them to the tray (as the
  ; signed-in user), which asks before changing anything (gw/tray.py parse_link)
  WriteRegStr HKLM "${LINK_KEY}" "" "URL:Gorilla Warden"
  WriteRegStr HKLM "${LINK_KEY}" "URL Protocol" ""
  WriteRegStr HKLM "${LINK_KEY}\DefaultIcon" "" '"$INSTDIR\gorilla-warden-tray.exe",0'
  WriteRegStr HKLM "${LINK_KEY}\shell\open\command" "" '"$INSTDIR\gorilla-warden-tray.exe" --url "%1"'
  CreateDirectory "$SMPROGRAMS\${APP}"
  CreateShortCut "$SMPROGRAMS\${APP}\${APP}.lnk" "$INSTDIR\gorilla-warden-tray.exe"
  WriteINIStr "$SMPROGRAMS\${APP}\${APP} dashboard.url" "InternetShortcut" "URL" "${DASHBOARD}"
  ; "First-time setup" (initech, Nov 18; was "setup link" to 0.6.4: deleted below and by the uninstaller): a new
  ; one-time setup link, for when the setup page asks for one (installed silently, "Open the setup page"
  ; unticked, or the link was lost). setup-link reads the service's data folder, so it must run as administrator:
  ; cmd.exe so a refusal (password already set) stays on screen; the .lnk's "Run as administrator" flag
  ; (SLDF_RUNAS_USER, bit 0x20 of byte 0x15) makes Windows ask for elevation. Removed with the Start menu folder.
  Delete "$SMPROGRAMS\${APP}\${APP} setup link.lnk"
  ; the names a build before Nov 21 gave these two (this file was read as Windows-1252, so "–" became "â€“"; the initech's
  ; Windows check): this file now starts with a UTF-8 byte-order mark, which makensis reads as UTF-8 on any computer
  Delete "$SMPROGRAMS\${APP}\${APP} â€“ First-time setup.lnk"
  Delete "$SMPROGRAMS\${APP}\${APP} â€“ Reset password.lnk"
  CreateShortCut "$SMPROGRAMS\${APP}\${APP} – First-time setup.lnk" "$SYSDIR\cmd.exe" \
    '/c ""$INSTDIR\gorilla-warden.exe" setup-link --open || pause"' "$INSTDIR\gorilla-warden.exe" 0 SW_SHOWNORMAL
  ClearErrors
  FileOpen $0 "$SMPROGRAMS\${APP}\${APP} – First-time setup.lnk" a
  ${IfNot} ${Errors}
    FileSeek $0 0x15 SET
    FileReadByte $0 $1
    IntOp $1 $1 | 0x20
    FileSeek $0 0x15 SET
    FileWriteByte $0 $1
    FileClose $0
  ${EndIf}
  ; a forgotten dashboard password (initech, Nov 13): the reset needs administrator approval (the UAC "Yes"), so a
  ; program running as the signed-in user, such as a stopped agent, can't reset it, sign in and disarm. It clears
  ; the password, signs every browser out and opens a new one-time setup link; "pause" keeps its words on screen.
  ; Same "Run as administrator" flag as First-time setup. Removed with the Start menu folder.
  CreateShortCut "$SMPROGRAMS\${APP}\${APP} – Reset password.lnk" "$SYSDIR\cmd.exe" \
    '/c ""$INSTDIR\gorilla-warden.exe" admin reset-password --open & pause"' "$INSTDIR\gorilla-warden.exe" 0 SW_SHOWNORMAL
  ClearErrors
  FileOpen $0 "$SMPROGRAMS\${APP}\${APP} – Reset password.lnk" a
  ${IfNot} ${Errors}
    FileSeek $0 0x15 SET
    FileReadByte $0 $1
    IntOp $1 $1 | 0x20
    FileSeek $0 0x15 SET
    FileWriteByte $0 $1
    FileClose $0
  ${EndIf}
  ${IfNot} ${Silent}
    ; through Explorer's shortcut, so the tray runs as the signed-in user without administrator rights (Exec from
    ; here would inherit the installer's elevation); it starts at every sign-in anyway
    Exec '"$WINDIR\explorer.exe" "$SMPROGRAMS\${APP}\${APP}.lnk"'
  ${EndIf}
SectionEnd

Section "un.${APP}" SecUnApp
  SectionIn RO
  SetShellVarContext all
  ; programs connected from the tray go straight to their providers again: this user's, and every other user's of
  ; this PC (their files and their own registry settings, as on macOS and Linux; gw/connect.py disconnect_every_user)
  DetailPrint "Disconnecting agents connected by ${APP}..."
  nsExec::ExecToLog '"$INSTDIR\gorilla-warden.exe" connect disconnect --all --every-user'
  Pop $0
  DetailPrint "Stopping and removing the ${APP} service..."
  Call un.RequestKeyPurge
  Call un.RemoveService
  Call un.RemoveUserFolders
  DeleteRegValue HKLM "${RUN_KEY}" "GorillaWardenTray"
  DeleteRegValue HKCU "${RUN_KEY}" "GorillaWardenTray"
  DeleteRegKey HKLM "${LINK_KEY}"
  ; the name and icon each user's tray registered for its notifications (gw/tray.py register_app_id, in that user's
  ; HKCU): this user's, and every other signed-in user's (their hives are loaded under HKU). A user who isn't signed
  ; in keeps theirs (a name and an icon path, nothing else): Windows gives an uninstaller no way into it
  DeleteRegKey HKCU "${AUMID_KEY}"
  DeleteRegKey HKCU "${AUMID_OLD_KEY}"
  StrCpy $1 0
  ${Do}
    EnumRegKey $2 HKU "" $1
    ${IfThen} $2 == "" ${|} ${ExitDo} ${|}
    DeleteRegKey HKU "$2\${AUMID_KEY}"
    DeleteRegKey HKU "$2\${AUMID_OLD_KEY}"
    IntOp $1 $1 + 1
  ${Loop}
  DeleteRegKey HKLM "SOFTWARE\Flaming Ape\Gorilla Warden"    ; the service's addresses, for the trays
  DeleteRegKey /ifempty HKLM "SOFTWARE\Flaming Ape"
  ; the Start menu items by name too (First-time setup's name to 0.6.4 included), then the folder
  Delete "$SMPROGRAMS\${APP}\${APP} – First-time setup.lnk"
  Delete "$SMPROGRAMS\${APP}\${APP} – Reset password.lnk"
  Delete "$SMPROGRAMS\${APP}\${APP} setup link.lnk"
  RMDir /r "$SMPROGRAMS\${APP}"
  DeleteRegKey HKLM "${UNINST_KEY}"
  ; only what Setup put there (PyInstaller one-folder layout), never the whole folder: it may have been chosen
  ; as an existing folder with other files in it
  !insertmacro RemoveTree "$INSTDIR\_internal"
  !insertmacro RemoveTree "$INSTDIR\versions"      ; copies installed by automatic updates (gw/updater_win.py)
  nsExec::Exec 'schtasks.exe /Delete /TN "Gorilla Warden update" /F'
  Pop $0
  nsExec::Exec 'sc.exe delete GorillaWardenSwitch'    ; an update switch's boot-time resume, if one was cut off
  Pop $0
  Delete "$INSTDIR\gorilla-warden.exe"
  Delete "$INSTDIR\gorilla-warden-tray.exe"
  Delete "$INSTDIR\uninstall.exe"
  Delete "$INSTDIR\LICENSE"                  ; build_bundle.py write_licenses (de5cd60): without these the folder stayed
  Delete "$INSTDIR\NOTICE"
  Delete "$INSTDIR\THIRD-PARTY-LICENSES.txt"
  Delete "$INSTDIR\EULA.txt"
  RMDir "$INSTDIR"
  DetailPrint "Your settings and usage history are kept in $APPDATA\GorillaWarden unless you chose to delete them."
SectionEnd

; optional, off unless ticked (or /PURGE on the command line): the service is already stopped and removed above
Section /o "un.Also delete my keys, limits and history" SecUnData
  SetShellVarContext all
  !insertmacro RemoveTree "$APPDATA\GorillaWarden"
  DetailPrint "Deleted $APPDATA\GorillaWarden (settings, usage history, stored provider keys)."
SectionEnd

; with data deletion: the master key is in the service account's Credential Manager, out of the uninstaller's
; reach. Leave a request in the data folder (closed to all but SYSTEM and Administrators) and let the service stop
; on its own, so it deletes its key as it stops (gw/service.py purge_key_if_requested), before anything is killed.
Function un.RequestKeyPurge
  ${If} ${SectionIsSelected} ${SecUnData}
  ${AndIf} ${FileExists} "$APPDATA\GorillaWarden\gorilla-warden.toml"
    FileOpen $0 "$APPDATA\GorillaWarden\purge-key.request" w
    FileClose $0
    nsExec::ExecToLog 'sc.exe stop ${SVC}'
    Pop $0
    StrCpy $1 0
    ${Do}
      nsExec::Exec 'cmd.exe /c sc.exe query ${SVC} | find "RUNNING"'
      Pop $0
      nsExec::Exec 'cmd.exe /c sc.exe query ${SVC} | find "STOP_PENDING"'
      Pop $2
      ${If} $0 != 0
      ${AndIf} $2 != 0
        ${Break}
      ${EndIf}
      IntOp $1 $1 + 1
      ${If} $1 > 40
        ${Break}
      ${EndIf}
      Sleep 500
    ${Loop}
    ; still asked (slow to stop, or the service wasn't running): a one-time task as the service's account deletes
    ; it instead (audit 2 F-004, gw/service.py purge_key_as_system)
    ${If} ${FileExists} "$APPDATA\GorillaWarden\purge-key.request"
      nsExec::ExecToLog '"$INSTDIR\gorilla-warden.exe" service purge-key --data-dir "$APPDATA\GorillaWarden"'
      Pop $0
      ${If} $0 != 0
        DetailPrint "${APP} is slow to stop, so its encryption key may stay in Windows' password store. The keys it protected are deleted, so it can't unlock anything. (Advanced: the master key in the service account's Credential Manager.)"
      ${EndIf}
    ${EndIf}
  ${EndIf}
FunctionEnd

; deleting everything (1.1, initech, Nov 29: nothing left behind): each user's own folder too (tray log, list of connected
; programs, backups of their settings files), now that every tray is stopped (un.RemoveService). Kept for a user whose
; connections couldn't all be undone (gw/connect.py remove_user_folders). The program files are still there here
Function un.RemoveUserFolders
  ${If} ${SectionIsSelected} ${SecUnData}
    DetailPrint "Deleting each user's own ${APP} folder..."
    nsExec::ExecToLog '"$INSTDIR\gorilla-warden.exe" connect disconnect --all --every-user --remove-folders'
    Pop $0
  ${EndIf}
FunctionEnd

; no components page: the data folder is a question after the confirm page (un.AskDeleteData)

; "Also delete your saved keys, limits and history?" No (the default) keeps them for a later reinstall. /PURGE on the
; command line has chosen already (a silent uninstall shows no pages)
Function un.AskDeleteData
  SetShellVarContext all      ; the service's data folder (ProgramData), as the sections use
  ${If} ${SectionIsSelected} ${SecUnData}
    Return
  ${EndIf}
  MessageBox MB_YESNO|MB_ICONQUESTION|MB_DEFBUTTON2 "Also delete your saved keys, limits and history?$\r$\n$\r$\nYes: your saved provider keys, connections, agents, limits and usage history are deleted too. This can't be undone.$\r$\nNo: they're kept on this computer, so if you install ${APP} again, everything is still there.$\r$\n$\r$\nAdvanced: kept in $APPDATA\GorillaWarden." /SD IDNO IDYES deleteData
  Return
  deleteData:
  SectionSetFlags ${SecUnData} ${SF_SELECTED}
FunctionEnd

Function un.onInit
  SetRegView 64
  ${un.GetParameters} $R0
  ClearErrors
  ${un.GetOptions} $R0 "/PURGE" $R1
  ${IfNot} ${Errors}
    SectionSetFlags ${SecUnData} ${SF_SELECTED}
  ${EndIf}
FunctionEnd
