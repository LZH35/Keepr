Unicode true
!include "MUI2.nsh"

!define APP_NAME "Keepr"
!define APP_VERSION "1.0.2"
!define APP_PUBLISHER "Keepr"
!define APP_EXE "Keepr.exe"

Name "${APP_NAME}"
OutFile "..\..\release\Keepr-Setup-1.0.2-x64.exe"
InstallDir "$LOCALAPPDATA\Programs\Keepr"
InstallDirRegKey HKCU "Software\Keepr" "InstallDir"
RequestExecutionLevel user
BrandingText "Keepr Setup"
ShowInstDetails show
ShowUninstDetails show

Icon "..\..\icon.ico"
UninstallIcon "..\..\icon.ico"
VIProductVersion "1.0.2.0"
VIAddVersionKey /LANG=1033 "ProductName" "Keepr"
VIAddVersionKey /LANG=1033 "FileDescription" "Keepr Windows Installer"
VIAddVersionKey /LANG=1033 "FileVersion" "1.0.2.0"
VIAddVersionKey /LANG=1033 "ProductVersion" "1.0.2"
VIAddVersionKey /LANG=1033 "CompanyName" "Keepr"

!define MUI_ABORTWARNING
!define MUI_ICON "..\..\icon.ico"
!define MUI_UNICON "..\..\icon.ico"
!define MUI_FINISHPAGE_RUN "$INSTDIR\runtime\pythonw.exe"
!define MUI_FINISHPAGE_RUN_PARAMETERS '$\"$INSTDIR\app\launcher.py$\" --open'
!define MUI_FINISHPAGE_RUN_TEXT "启动 Keepr"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

Function .onInit
  SetShellVarContext current
FunctionEnd

Section "Keepr" SecKeepr
  SectionIn RO
  SetOutPath "$INSTDIR"
  File /r "..\..\dist\Keepr\*"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  Delete "$INSTDIR\Keepr.vbs"

  WriteRegStr HKCU "Software\Keepr" "InstallDir" "$INSTDIR"

  CreateDirectory "$SMPROGRAMS\Keepr"
  CreateShortCut "$SMPROGRAMS\Keepr\Keepr.lnk" "$INSTDIR\runtime\pythonw.exe" '"$INSTDIR\app\launcher.py" --open' "$INSTDIR\icon.ico" 0 SW_SHOWNORMAL "" "Keepr 本地下载与直播录制"
  CreateShortCut "$DESKTOP\Keepr.lnk" "$INSTDIR\runtime\pythonw.exe" '"$INSTDIR\app\launcher.py" --open' "$INSTDIR\icon.ico" 0 SW_SHOWNORMAL "" "Keepr 本地下载与直播录制"

  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Keepr" "DisplayName" "Keepr"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Keepr" "DisplayVersion" "1.0.2"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Keepr" "Publisher" "Keepr"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Keepr" "DisplayIcon" "$INSTDIR\icon.ico"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Keepr" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Keepr" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Keepr" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Keepr" "NoModify" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Keepr" "NoRepair" 1
SectionEnd

Section "Uninstall"
  SetShellVarContext current
  Delete "$DESKTOP\Keepr.lnk"
  RMDir /r "$SMPROGRAMS\Keepr"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Keepr"
  DeleteRegKey HKCU "Software\Keepr"
  RMDir /r "$INSTDIR"
SectionEnd
