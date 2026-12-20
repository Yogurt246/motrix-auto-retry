@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY="
py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PY=py -3"
if not defined PY (
  python -c "import sys" >nul 2>nul
  if not errorlevel 1 set "PY=python"
)
if not defined PY (
  echo [错误] 没有找到 Python 3，请先安装 Python 并勾选 Add to PATH。
  echo 下载: https://www.python.org/downloads/windows/
  pause
  exit /b 1
)

set "CFG="
if exist "config.json" set "CFG=--config config.json"

echo 正在启动 Motrix 自动重试服务...
echo 日志: %~dp0logs\retry-service.log
echo 停止: 按 Ctrl+C
echo.
%PY% retry_service.py %CFG%
echo.
echo 服务已退出。
pause
