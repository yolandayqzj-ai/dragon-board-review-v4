@echo off
chcp 65001 >nul
title 龙头打板复盘终端 V4.1 - 本地网页预览服务

echo 正在启动本地服务 http://127.0.0.1:8765/index.html ...
echo （关闭本窗口即可停止服务）
start "" http://127.0.0.1:8765/index.html

where python >nul 2>nul
if not errorlevel 1 (
    python -m http.server 8765
    goto :eof
)
py -m http.server 8765
