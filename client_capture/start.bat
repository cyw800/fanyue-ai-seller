@echo off
setlocal EnableDelayedExpansion
chcp 936 >nul
REM =============================================
REM  凡越AI卖货机器人 - 抖音弹幕采集端 一键启动
REM  每次开播：双击本文件 - 粘贴本次直播间地址/ID - 回车即启动
REM =============================================
cd /d "%~dp0"

REM 优先使用系统 Python 3.10（已装依赖），否则 fallback 到 PATH 里的 python
set "PY=%LocalAppData%\Programs\Python\Python310\python.exe"
if not exist "%PY%" set "PY=python"

echo 检查依赖（缺则自动安装）...
"%PY%" -m pip show requests >nul 2>nul || "%PY%" -m pip install -r requirements.txt
"%PY%" -m pip show websocket-client >nul 2>nul || "%PY%" -m pip install -r requirements.txt

:input
echo.
set "LIVE_INPUT="
set /p "LIVE_INPUT=请输入本次直播间地址或ID（例: https://live.douyin.com/123456789012 或 123456789012）: "
if not defined LIVE_INPUT (
  echo [提示] 未输入内容，请重新输入
  goto input
)

REM 提取直播间 ID：结果写临时文件再读回，绕开 cmd 对 & ? = 等特殊字符的解析
set "LIVE_ID="
"%PY%" "%~dp0extract_live.py" "!LIVE_INPUT!" > "%TEMP%\fanyue_live_id.tmp" 2>nul
set /p LIVE_ID=<"%TEMP%\fanyue_live_id.tmp" 2>nul
del "%TEMP%\fanyue_live_id.tmp" >nul 2>nul

if not defined LIVE_ID (
  echo [错误] 无法从输入中识别直播间 ID，请重新输入
  goto input
)

echo.
echo ============================================
echo  识别到直播间 ID: %LIVE_ID%
echo  启动弹幕采集（按 Ctrl+C 停止）...
echo ============================================
"%PY%" capture.py --live %LIVE_ID% --room %LIVE_ID%
pause
