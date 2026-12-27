# Keepr Windows 安装包构建说明

目标产物：`release/Keepr-Setup-1.0.5-x64.exe`

安装包自带 Python 运行时、依赖、FFmpeg、Playwright Chromium；安装到当前用户目录，不需要管理员权限，不需要用户另外装 Python / Node / FFmpeg。

> 必须在 Windows 10/11 x64 上构建。不能复制 macOS 的 `.venv` 到 Windows。
> 没有 Windows 机器时，可以把仓库放到 GitHub 并用下面的 GitHub Actions 方式构建。

## 1. 构建机准备

- Windows 10/11 x64
- PowerShell 5.1+（系统自带）
- 构建时能联网（下载 Python embeddable、pip 包和 Playwright）
- Inno Setup 6：

```powershell
winget install --id JRSoftware.InnoSetup -e --accept-source-agreements --accept-package-agreements
```

如果 winget 不可用，可从 https://jrsoftware.org/isdl.php 安装 Inno Setup 6。

如果 `bin\ffmpeg.exe` 存在，构建脚本会直接使用；不存在时会自动下载 Windows 版 FFmpeg。构建机不需要事先安装 Python 或 FFmpeg。

## 2. 一键构建

在仓库根目录打开 PowerShell：

```powershell
powershell -ExecutionPolicy Bypass -File .\packaging\windows\build.ps1 `
  -AppVersion 1.0.5 `
  -WithASRModels
```

输出：

```text
release\Keepr-Setup-1.0.5-x64.exe
```

常用参数：

| 参数 | 作用 |
| --- | --- |
| `-AppVersion 1.0.5` | 安装包版本号 |
| `-WithASRModels` | 把语音识别所需的 X-ASR、标点模型、Whisper 模型也打进安装包，实现完全离线 |
| `-WhisperModel small` | 指定更小的 Whisper 模型；默认 `large-v3-turbo` |
| `-NoInstaller` | 只生成 `dist\Keepr` 暂存目录，不调用 Inno Setup |

只构建基础包（语音转文字首次使用会联网下模型）：

```powershell
powershell -ExecutionPolicy Bypass -File .\packaging\windows\build.ps1
```

> 若要求“无网络也能使用全部功能”，请加 `-WithASRModels`。模型体积较大。
> `tools\prepare_asr.py` 会从 GitHub 下载 X-ASR/标点模型；Whisper 模型默认从 `hf-mirror.com` 下载。

## 3. 脚本做了什么

`build.ps1` 按以下顺序执行：

1. 下载官方 `python-3.12.10-embed-amd64.zip` 到 `build\windows\runtime`，开启 `import site` 并加入 `Lib\site-packages`
2. 用 `get-pip.py` 给嵌入式 Python 安装 pip
3. 安装 `requirements.txt`；加 `-WithASRModels` 时再安装 `requirements-asr.txt`
4. 在 `PLAYWRIGHT_BROWSERS_PATH=build\windows\ms-playwright` 下执行 `playwright install chromium`
5. 下载 ASR 模型（可选）
6. 只复制运行需要的白名单文件到 `dist\Keepr\app`，并检查绝不能打包的隐私文件是否误入
7. 复制运行库、Chromium、启动器；调用 Inno Setup 编译安装包
8. 输出 `release\Keepr-Setup-1.0.5-x64.exe`

最终目录结构：

```text
dist\Keepr\
  app\
    launcher.py
    server.py
    core\
    web\
    bin\ffmpeg.exe
    ...
  runtime\
    python.exe
    pythonw.exe
    Lib\site-packages\...
  ms-playwright\
  icon.ico
```

快捷方式直接调用 `runtime\pythonw.exe` 启动 `app\launcher.py --open`（无黑窗口）。`launcher.py` 会设置相对路径的 `PLAYWRIGHT_BROWSERS_PATH`，等待 `http://127.0.0.1:8766/api/ping` 通过后，用内置 Chromium 的 `--app` 模式打开独立应用窗口；内置浏览器缺失或启动失败时回退到默认浏览器。如果 Keepr 已经在运行，则只重新打开应用窗口。

## 4. 安装包行为

- 默认安装到 `%LOCALAPPDATA%\Programs\Keepr`（每用户安装，不需要管理员权限）
- 安装后创建开始菜单和桌面快捷方式
- 安装完成页可勾选「启动 Keepr」
- 覆盖安装前会关闭安装目录中仍在运行的 Keepr 进程，再替换程序文件
- 会自动创建卸载程序
- `-WithASRModels` 时，语音识别模型也随安装包安装，首次使用不再下载
- 不打包你的登录 Cookie、关注列表、下载目录设置、日志、缓存、历史录制记录
  - `cookie.txt`
  - `following.json` / `settings.json`
  - `live_*.json` / `radar.json`
  - `logs/` / `img_cache/` / `.venv/`
  - `.launcher_state.json`

## 5. 在全新 Windows 虚拟机中验收

1. 把整个仓库（包含 `bin\ffmpeg.exe`）放在 Windows 构建机，执行上面的构建命令
2. 另起一台/一块没有 Python、Node、FFmpeg 的 Windows 10/11 x64 虚拟机
3. 双击 `release\Keepr-Setup-1.0.5-x64.exe`
   - 不需要安装 Python 或勾选 PATH
   - 安装到当前用户目录时不需要管理员权限
4. 双击桌面 `Keepr`
5. 独立应用窗口自动打开 `http://127.0.0.1:8766/`，窗口中不显示浏览器地址栏和书签栏
6. 逐项验证：
   - 首页能打开；`/api/ping` 返回 200
   - 一次普通视频下载
   - 一次直播录制 + 停止 + 录制信息 / 编辑信息
   - 一次小红书链接（验证自带 Playwright Chromium）
   - 加 `-WithASRModels` 时：一次本地语音转文字（断网后仍能转）
7. 控制面板卸载程序能卸载

无窗口静默安装（可选）：

```powershell
.\Keepr-Setup-1.0.5-x64.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART
```

## 6. 可选：代码签名

不签名安装包也能安装，但 Windows SmartScreen 可能提示“Windows 已保护你的电脑”。如果有 Authenticode 证书：

```powershell
signtool sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 ^
  /f C:\path\cert.pfx /p 证书密码 ^
  release\Keepr-Setup-1.0.5-x64.exe
```

若使用 `signtool` 的 Inno Setup 自动签名，在 `installer.iss` 里打开 `SignTool=signtool` 和 `SignedUninstaller=yes` 两行，并配置 Inno Setup 的 `Tools > Sign Tools`。

## 7. 没有 Windows 机器：GitHub Actions

在仓库根目录增加 `.github/workflows/windows-setup.yml`：

```yaml
name: windows-setup
on: workflow_dispatch
jobs:
  build:
    runs-on: windows-latest
    steps:
      - uses: actions/checkout@v4
      - name: Install Inno Setup
        run: choco install innosetup -y --no-progress
      - name: Build installer
        shell: powershell
        run: |
          powershell -ExecutionPolicy Bypass -File .\packaging\windows\build.ps1 -AppVersion 1.0.5 -WithASRModels
      - uses: actions/upload-artifact@v4
        with:
          name: Keepr-Setup-Windows
          path: release\Keepr-Setup-1.0.5-x64.exe
```

触发 `workflow_dispatch` 后，从 artifact 下载安装包。

## 8. 说明

- 不要在 macOS 上执行 pip 安装后把 `.venv` 拷到 Windows；其中的二进像是 macOS 的，无法运行。
- 构建脚本不会复制整个仓库，而是按白名单复制，避免把 `cookie.txt` 等隐私文件打进安装包。
- 安装路径在 `%LOCALAPPDATA%`，程序运行时会往自己的目录写设置和缓存，因此不需要管理员权限，也不会遇到 Program Files 权限问题。
- 若用户原先已有旧版 Keepr、且想保留历史数据，请升级时不要删除 `%LOCALAPPDATA%\Programs\Keepr` 里的 `settings.json` 等数据；当前安装包默认会覆盖程序文件，卸载时 `[UninstallDelete]` 会移除整个 `{app}`，请先备份。
