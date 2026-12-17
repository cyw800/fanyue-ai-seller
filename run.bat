@echo off
REM 一键启动凡越AI直播卖货机器人（主服务 8000）
REM 依赖：Python 3.11+ 已安装依赖（pip install -r requirements.lock.txt）
REM 可选：设置环境变量 FANYUE_PYTHON 指定解释器绝对路径，否则用 PATH 里的 python
setlocal
cd /d "%~dp0"

if not defined FANYUE_PYTHON set "FANYUE_PYTHON=python"

"%FANYUE_PYTHON%" -c "import fastapi" 2>nul
if errorlevel 1 (
    echo [ERROR] 当前解释器缺少依赖：%FANYUE_PYTHON%
    echo   请先执行：pip install -r requirements.lock.txt
    echo   或设置 FANYUE_PYTHON 指向已装好依赖的 python.exe
    pause
    exit /b 1
)

echo [boot] starting %FANYUE_PYTHON% run.py
"%FANYUE_PYTHON%" run.py
endlocal