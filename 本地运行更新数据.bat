@echo off
chcp 65001 >nul
title 龙头打板复盘终端 V4.1 - 一键抓取当日真实数据

where python >nul 2>nul
if not errorlevel 1 (
    python scripts\daily_review_runner.py --export-html
    goto :after
)

where py >nul 2>nul
if not errorlevel 1 (
    py scripts\daily_review_runner.py --export-html
    goto :after
)

echo [错误] 未检测到可用的 Python 环境。
pause
exit /b 1

:after
if exist output (
    explorer output
)
echo.
pause
