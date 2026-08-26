@echo off
chcp 65001 >nul
cd /d "%~dp0"

set PY=py -3
%PY% --version >nul 2>&1 || set PY=python

if not exist ".venv\Scripts\python.exe" (
    echo 首次运行：正在创建虚拟环境并安装依赖，大概几分钟…
    %PY% -m venv .venv
    if errorlevel 1 goto fail
    .venv\Scripts\python.exe -m pip install --upgrade pip
    .venv\Scripts\python.exe -m pip install -r requirements.txt
    if errorlevel 1 goto fail
    .venv\Scripts\python.exe -m playwright install chromium
    if errorlevel 1 goto fail
)

echo 控制台地址：http://127.0.0.1:8787
.venv\Scripts\python.exe -m sparkflow
goto end

:fail
echo.
echo 装依赖失败了。先确认装了 Python 3.10 以上：https://www.python.org/downloads/
echo 安装 Python 的时候记得勾上 Add Python to PATH。
pause
exit /b 1

:end
