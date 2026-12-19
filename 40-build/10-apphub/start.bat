@echo off
rem apphub launcher (Windows). Double click or run from a terminal.
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%~dp0..\..\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

echo.
echo   apphub 应用与服务中枢
echo   默认浏览器网页模式；桌面窗口：start.bat --mode window
echo   监听地址与访问令牌见 config\console-settings.json
echo   关闭本窗口会停止本轮拉起的子进程
echo.

"%PY%" -m apphub.host.main %*
set "RC=%ERRORLEVEL%"

if not "%RC%"=="0" (
  echo.
  echo 启动失败，退出码 %RC%
  echo 若提示缺少依赖，请先执行: python -m pip install -e .
  pause
)
endlocal
