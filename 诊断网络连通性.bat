@echo off
chcp 65001 >nul
title 龙头打板复盘终端 V4.1 - 网络连通性诊断

where python >nul 2>nul
if not errorlevel 1 (
    python scripts\daily_review_runner.py --diag
    goto :end
)
py scripts\daily_review_runner.py --diag

:end
echo.
pause
