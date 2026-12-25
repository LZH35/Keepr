
[CmdletBinding()]
param(
  [string]$PythonVersion = "3.12.10",
  [string]$AppVersion = "1.0.3",
  [switch]$WithASRModels,
  [string]$WhisperModel = "large-v3-turbo",
  [switch]$NoInstaller
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $Root

$Work    = Join-Path $Root "build\windows"
$Stage   = Join-Path $Root "dist\Keepr"
$Runtime = Join-Path $Work "runtime"
$App     = Join-Path $Stage "app"
$Release = Join-Path $Root "release"

Remove-Item -Recurse -Force $Work, $Stage -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $Work, $Stage, $Release | Out-Null

Write-Host "[1/8] Download official Python embeddable runtime $PythonVersion (x64)..."
$zip = Join-Path $Work "python-embed.zip"
Invoke-WebRequest -UseBasicParsing -Uri "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip" -OutFile $zip
Expand-Archive -Path $zip -DestinationPath $Runtime -Force

# Enable site-packages in the embedded interpreter.
$pth = Get-ChildItem -Path $Runtime -Filter "python*._pth" | Select-Object -First 1
if (-not $pth) { throw "python*._pth not found in embedded runtime" }
$lines = @(Get-Content -LiteralPath $pth.FullName)
$lines = @($lines | ForEach-Object { $_ -replace '^\s*#\s*import site\s*$', 'import site' })
if (-not ($lines -contains 'Lib\site-packages')) { $lines += 'Lib\site-packages' }
Set-Content -LiteralPath $pth.FullName -Value $lines -Encoding ASCII
New-Item -ItemType Directory -Force (Join-Path $Runtime "Lib\site-packages") | Out-Null

$py = Join-Path $Runtime "python.exe"
$pyw = Join-Path $Runtime "pythonw.exe"
if (-not (Test-Path -LiteralPath $py)) { throw "Embedded python.exe not found: $py" }

Write-Host "[2/8] Bootstrap pip in embedded Python..."
$getpip = Join-Path $Work "get-pip.py"
Invoke-WebRequest -UseBasicParsing -Uri "https://bootstrap.pypa.io/get-pip.py" -OutFile $getpip
& $py $getpip --no-warn-script-location
if ($LASTEXITCODE -ne 0) { throw "get-pip failed" }

Write-Host "[3/8] Install Python dependencies into the embedded runtime..."
& $py -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed" }
& $py -m pip install --no-warn-script-location -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "requirements.txt install failed" }
if ($WithASRModels) {
  & $py -m pip install --no-warn-script-location -r requirements-asr.txt
  if ($LASTEXITCODE -ne 0) { throw "requirements-asr.txt install failed" }
}

Write-Host "[4/8] Install Playwright Chromium inside the app bundle..."
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $Work "ms-playwright"
& $py -m playwright install chromium
if ($LASTEXITCODE -ne 0) { throw "playwright install chromium failed" }

if ($WithASRModels) {
  Write-Host "[5/8] Prepare local X-ASR and Whisper models (internet needed on the build machine)..."
  $env:HF_ENDPOINT = "https://hf-mirror.com"
  & $py (Join-Path $Root "tools\prepare_asr.py")
  if ($LASTEXITCODE -ne 0) { throw "prepare_asr.py failed" }
  $whisperFolder = "whisper-" + $WhisperModel
  $code = "from faster_whisper.utils import download_model; download_model('" + $WhisperModel + "', output_dir=r'.transcription-models/" + $whisperFolder + "')"
  & $py -c $code
  if ($LASTEXITCODE -ne 0) { throw "Whisper model download failed" }
}

$Ffmpeg = Join-Path $Root "bin\ffmpeg.exe"
if (-not (Test-Path -LiteralPath $Ffmpeg)) {
  Write-Host "Windows FFmpeg is not present; downloading it for this build..."
  $FfmpegZip = Join-Path $Work "ffmpeg.zip"
  $FfmpegExtract = Join-Path $Work "ffmpeg"
  Invoke-WebRequest -UseBasicParsing `
    -Uri "https://github.com/BtbN/FFmpeg-Builds/releases/latest/download/ffmpeg-master-latest-win64-gpl.zip" `
    -OutFile $FfmpegZip
  Expand-Archive -Path $FfmpegZip -DestinationPath $FfmpegExtract -Force
  $FfmpegDownloaded = Get-ChildItem -LiteralPath $FfmpegExtract -Recurse -Filter "ffmpeg.exe" |
    Select-Object -First 1
  if (-not $FfmpegDownloaded) { throw "ffmpeg.exe not found in the downloaded archive" }
  New-Item -ItemType Directory -Force (Split-Path -Parent $Ffmpeg) | Out-Null
  Copy-Item -LiteralPath $FfmpegDownloaded.FullName -Destination $Ffmpeg -Force
}

Write-Host "[6/8] Stage app files (explicit allowlist; never copy personal data)..."
New-Item -ItemType Directory -Force $App | Out-Null
foreach ($f in @("launcher.py","server.py","requirements.txt","requirements-asr.txt","icon.ico")) {
  Copy-Item -LiteralPath (Join-Path $Root $f) -Destination $App -Force
}
Get-ChildItem -LiteralPath $Root -Filter "README*.txt" -File | Copy-Item -Destination $App -Force
foreach ($d in @("core","web","docs","tools")) {
  Copy-Item -LiteralPath (Join-Path $Root $d) -Destination $App -Recurse -Force
}
New-Item -ItemType Directory -Force (Join-Path $App "bin") | Out-Null
Copy-Item -LiteralPath (Join-Path $Root "bin\ffmpeg.exe") -Destination (Join-Path $App "bin\ffmpeg.exe") -Force
if ($WithASRModels) {
  Copy-Item -LiteralPath (Join-Path $Root ".transcription-models") -Destination (Join-Path $App ".transcription-models") -Recurse -Force
}
Get-ChildItem -LiteralPath $App -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force

# Explicit privacy check: never ship local login/state files.
foreach ($bad in @("cookie.txt","following.json","settings.json","live_history.json","live_jobs.json","live_follow_cache.json","live_monitors.json","radar.json",".launcher_state.json","logs","img_cache",".venv",".venv-transcribe")) {
  if (Test-Path -LiteralPath (Join-Path $App $bad)) { throw "Refusing to package personal/runtime data: $bad" }
}

Copy-Item -LiteralPath $Runtime -Destination $Stage -Recurse -Force
Copy-Item -LiteralPath (Join-Path $Work "ms-playwright") -Destination $Stage -Recurse -Force
Copy-Item -LiteralPath (Join-Path $Root "icon.ico") -Destination $Stage -Force

foreach ($need in @("app\launcher.py","app\server.py","app\core\douyin.py","app\web\index.html","app\bin\ffmpeg.exe","runtime\python.exe","runtime\pythonw.exe","ms-playwright","icon.ico")) {
  if (-not (Test-Path -LiteralPath (Join-Path $Stage $need))) { throw "Staging incomplete: $need" }
}

if (-not $NoInstaller) {
  Write-Host "[7/8] Compile Inno Setup installer..."
  $candidates = @(
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
    (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
  )
  $iscc = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
  if (-not $iscc) {
    $cmd = Get-Command iscc -ErrorAction SilentlyContinue
    if ($cmd) { $iscc = $cmd.Source }
  }
  if (-not $iscc) { throw "ISCC.exe not found. Install Inno Setup 6 first: winget install JRSoftware.InnoSetup" }
  & $iscc "/DAppVersion=$AppVersion" (Join-Path $PSScriptRoot "installer.iss")
  if ($LASTEXITCODE -ne 0) { throw "Inno Setup compile failed" }
  Get-ChildItem -LiteralPath $Release -Filter "Keepr-Setup-$AppVersion-x64.exe" | ForEach-Object { Write-Host "Installer: $($_.FullName)" }
} else {
  Write-Host "[7/8] Skipped installer build (-NoInstaller). Stage: $Stage"
}

Write-Host "[8/8] Done. Stage: $Stage"
if (-not $NoInstaller) { Write-Host "Release: $Release" }
