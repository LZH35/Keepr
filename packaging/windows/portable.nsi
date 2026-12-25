Unicode true
!include "MUI2.nsh"

Name "Keepr Portable"
OutFile "..\..\release\Keepr.exe"
InstallDir "$LOCALAPPDATA\Programs\Keepr"
RequestExecutionLevel user
BrandingText "Keepr Portable"
ShowInstDetails show

Icon "..\..\icon.ico"
VIProductVersion "1.0.2.0"
VIAddVersionKey /LANG=1033 "ProductName" "Keepr Portable"
VIAddVersionKey /LANG=1033 "FileDescription" "Keepr Portable Launcher"
VIAddVersionKey /LANG=1033 "FileVersion" "1.0.2.0"
VIAddVersionKey /LANG=1033 "ProductVersion" "1.0.2"
VIAddVersionKey /LANG=1033 "CompanyName" "Keepr"

!define MUI_ABORTWARNING
!define MUI_ICON "..\..\icon.ico"
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

Function .onInit
  SetShellVarContext current
  ; Already extracted at the same standard per-user location: just start it.
  IfFileExists "$INSTDIR\runtime\python.exe" 0 extract
  IfFileExists "$INSTDIR\app\launcher.py" 0 extract
  Exec '"$INSTDIR\runtime\pythonw.exe" "$INSTDIR\app\launcher.py" --open'
  Quit
extract:
FunctionEnd

Section "Keepr" SecKeepr
  SectionIn RO
  SetOutPath "$INSTDIR"
  File /r "..\..\dist\Keepr\*"
  Delete "$INSTDIR\Keepr.vbs"
  Exec '"$INSTDIR\runtime\pythonw.exe" "$INSTDIR\app\launcher.py" --open'
SectionEnd
