Keepr · 项目源码
================
打包日期：2026-12-24

启动方式：
  python launcher.py --open
  Windows 安装版会打开独立应用窗口；开发运行也可用浏览器打开 http://127.0.0.1:8766

安装依赖：
  pip install -r requirements.txt
  （语音转文字为可选组件：pip install -r requirements-asr.txt）

说明：
  1. 压缩包已内置 Windows 版 bin/ffmpeg.exe 和 macOS arm64 版 bin/ffmpeg，
     不需要另外下载 FFmpeg。
  2. 解压后在本机运行即可；需要登录的页面按界面提示登录。若解压后 bin/ffmpeg 丢了执行权限，
     程序会自动修复，无需手动 chmod。
  3. 为保护隐私，未打包 cookie.txt、following.json、settings.json、live_jobs.json、
     live_follow_cache.json、radar.json、.launcher_state.json、logs/、img_cache/、
     .venv/ 和 __pycache__/。
  4. 首次运行时会在当前用户的「视频」目录下使用默认下载目录，也可以稍后在界面里改。
  5. 主播专属设置保存在当前界面的本地存储里；独立窗口使用单独的 Chromium 配置，不会自动迁移原浏览器里的设置。
