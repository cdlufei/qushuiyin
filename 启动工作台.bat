@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 解析去水印 · 本地工作台
echo.
echo   正在启动「解析去水印 · 本地工作台」...
echo   启动后浏览器会自动打开 http://127.0.0.1:8765
echo   关闭本窗口即可停止服务
echo.
python app.py
if errorlevel 1 (
  echo.
  echo [启动失败] 请确认已安装 Python 3.10+ 与 httpx：
  echo   pip install httpx
  pause
)
