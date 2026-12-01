@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "NO_PROXY=127.0.0.1,localhost,%NO_PROXY%"
set "PYTHONIOENCODING=utf-8"
set "STUDIO_DATA_DIR=%~dp0studio-data"
set "STUDIO_MEDIA_DIR=%~dp0downloads"
set "BILIFETCH_OUTDIR=%~dp0downloads"
set "SOURCING_WORKFLOW_ROOT=%~dp0media-engine"

if not exist "%STUDIO_DATA_DIR%" mkdir "%STUDIO_DATA_DIR%"
if not exist "%STUDIO_MEDIA_DIR%" mkdir "%STUDIO_MEDIA_DIR%"

echo [魔王工作台] 正在启动双引擎（无需 Electron，直接浏览器使用）...
start "魔王-AI创作画布(8765)" /D "%~dp0studio-backend" python studio_server.py --host 127.0.0.1 --port 8765
start "魔王-视频寻源与去水印(8848)" /D "%~dp0media-engine\web" python server.py --host 127.0.0.1 --port 8848

timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:8765/"
start "" "http://127.0.0.1:8848/"
echo 已打开浏览器：AI 创作画布 http://127.0.0.1:8765/  |  多媒体工作台 http://127.0.0.1:8848/
pause
