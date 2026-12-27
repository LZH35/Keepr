; Inno Setup 6 installer for Keepr (Windows x64, per-user, no admin needed).
; Build:  ISCC.exe /DAppVersion=1.0.6 installer.iss
#ifndef AppVersion
  #define AppVersion "1.0.6"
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
CloseApplications=force
RestartApplications=no
; Uncomment when using a code-signing certificate:
; SignTool=signtool
; SignedUninstaller=yes

[Languages]
Name: "chinesesimplified"; MessagesFile: "ChineseSimplified.isl"

[InstallDelete]
Type: files; Name: "{app}\Keepr.vbs"

[Files]
Source: "..\..\dist\Keepr\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "stop-keepr.ps1"; DestDir: "{tmp}"; Flags: dontcopy

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
  Parameters: String;
begin
  ExtractTemporaryFile('stop-keepr.ps1');
  Parameters := '-NoProfile -ExecutionPolicy Bypass -File "' +
    ExpandConstant('{tmp}\stop-keepr.ps1') + '" -AppDir "' +
    ExpandConstant('{app}') + '"';
  if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    Parameters, '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Result := '无法启动 Keepr 进程清理工具，请重新运行安装程序。'
  else if ResultCode <> 0 then
    Result := '旧版 Keepr 仍在运行。请关闭 Keepr 后重试，或重新启动电脑后再安装。';
end;

[Icons]
Name: "{autoprograms}\Keepr"; Filename: "{app}\runtime\pythonw.exe"; Parameters: """{app}\app\launcher.py"" --open"; WorkingDir: "{app}"; IconFilename: "{app}\icon.ico"; Comment: "Keepr 本地下载与直播录制"
Name: "{autodesktop}\Keepr"; Filename: "{app}\runtime\pythonw.exe"; Parameters: """{app}\app\launcher.py"" --open"; WorkingDir: "{app}"; IconFilename: "{app}\icon.ico"

[Run]
Filename: "{app}\runtime\pythonw.exe"; Parameters: """{app}\app\launcher.py"" --open"; WorkingDir: "{app}"; Description: "启动 Keepr"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}"
