@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "NO_PROXY=127.0.0.1,localhost,%NO_PROXY%"
set "PYTHONIOENCODING=utf-8"
set "STUDIO_DATA_DIR=%~dp0studio-data"
set "STUDIO_MEDIA_DIR=%~dp0downloads"
set "COLLECTOR_OUTDIR=%~dp0downloads"
set "BILIFETCH_OUTDIR=%~dp0downloads"
set "SOURCING_WORKFLOW_ROOT=%~dp0media-engine"
set "MAOWANG_PRIVATE_DIR=%~dp0private-data"

if not exist "%STUDIO_DATA_DIR%" mkdir "%STUDIO_DATA_DIR%"
if not exist "%STUDIO_MEDIA_DIR%" mkdir "%STUDIO_MEDIA_DIR%"

echo [魔王工作台 v2.1] 正在启动全部三大开源引擎（免 Electron，直接浏览器使用）...
start "魔王-解析下载/直播录制/离线文案(8860)" /D "%~dp0collector-engine" python collector_server.py --host 127.0.0.1 --port 8860
start "魔王-视频寻源与去水印(8848)" /D "%~dp0media-engine\web" python server.py --host 127.0.0.1 --port 8848
start "魔王-AI创作画布(8765)" /D "%~dp0studio-backend" python studio_server.py --host 127.0.0.1 --port 8765

timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:8860/"
start "" "http://127.0.0.1:8848/"
start "" "http://127.0.0.1:8765/"
echo 已打开全部工作台：
echo   多平台解析下载与文案提取: http://127.0.0.1:8860/
echo   直播监控与无损录制:       http://127.0.0.1:8860/?view=live
echo   视频寻源与智能去水印:     http://127.0.0.1:8848/
echo   AI 长视频节点创作画布:    http://127.0.0.1:8765/
pause
