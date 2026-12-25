; Inno Setup 6 installer for Keepr (Windows x64, per-user, no admin needed).
; Build:  ISCC.exe /DAppVersion=1.0.3 installer.iss
#ifndef AppVersion
  #define AppVersion "1.0.3"
#endif

#define MyAppName "Keepr"

[Setup]
AppId={{8B379BE0-4141-4DED-9AC2-38234DF36D46}
AppName={#MyAppName}
AppVersion={#AppVersion}
AppPublisher=Keepr
DefaultDirName={localappdata}\Programs\Keepr
DefaultGroupName=Keepr
DisableDirPage=yes
DisableProgramGroupPage=yes
OutputDir=..\..\release
OutputBaseFilename=Keepr-Setup-{#AppVersion}-x64
SetupIconFile=..\..\icon.ico
UninstallDisplayIcon={app}\icon.ico
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
RestartApplications=no
; Uncomment when using a code-signing certificate:
; SignTool=signtool
; SignedUninstaller=yes

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[InstallDelete]
Type: files; Name: "{app}\Keepr.vbs"

[Files]
Source: "..\..\dist\Keepr\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Keepr"; Filename: "{app}\runtime\pythonw.exe"; Parameters: """{app}\app\launcher.py"" --open"; WorkingDir: "{app}"; IconFilename: "{app}\icon.ico"; Comment: "Keepr 本地下载与直播录制"
Name: "{autodesktop}\Keepr"; Filename: "{app}\runtime\pythonw.exe"; Parameters: """{app}\app\launcher.py"" --open"; WorkingDir: "{app}"; IconFilename: "{app}\icon.ico"

[Run]
Filename: "{app}\runtime\pythonw.exe"; Parameters: """{app}\app\launcher.py"" --open"; WorkingDir: "{app}"; Description: "启动 Keepr"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}"
