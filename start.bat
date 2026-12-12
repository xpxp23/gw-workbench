@echo off
setlocal EnableExtensions
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0" || exit /b 1
set "APP_VERSION=未标记"
if exist VERSION set /p APP_VERSION=<VERSION
title 公文与材料智能工作台 (GW-Workbench v%APP_VERSION%)
echo 公文与材料智能工作台 (GW-Workbench v%APP_VERSION%)
echo 请保持此控制台运行，按 Ctrl+C 安全退出。

rem 每个解释器探测后单独检查即时退出码，不在括号块中展开旧的 errorlevel。
python -c "import sys; sys.exit(sys.version_info < (3, 8))" >nul 2>&1
if not errorlevel 1 goto :python
py -3 -c "import sys; sys.exit(sys.version_info < (3, 8))" >nul 2>&1
if not errorlevel 1 goto :launcher
echo [错误] 未找到可用的 Python 3.8+，请检查 Python 或 py -3。
pause
exit /b 1

:python
python -u gw_runtime.py --windows
goto :result
:launcher
py -3 -u gw_runtime.py --windows
:result
if not errorlevel 1 exit /b 0
echo [提示] 未能正常启动，请查看上述错误。
pause
exit /b 1
