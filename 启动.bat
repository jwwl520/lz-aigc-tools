@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8

echo 启动 LZ AIGC Tools...

set BACKEND_PORT=8765
set BIND_HOST=0.0.0.0
set LAN_IP=

for /f %%i in ('powershell -NoProfile -Command "(Get-NetIPAddress -AddressFamily IPv4 ^| Where-Object { $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -ne '127.0.0.1' } ^| Select-Object -First 1 -ExpandProperty IPAddress)"') do set LAN_IP=%%i
if not defined LAN_IP set LAN_IP=127.0.0.1

:: 检查 Python
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [错误] 未检测到 Python，请先安装并加入 PATH。
    pause
    exit /b 1
)

:: 检查 uvicorn 是否可用，不可用则安装后端基础依赖
python -m uvicorn --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [安装依赖] pip install fastapi uvicorn[standard] pydantic
    pip install fastapi "uvicorn[standard]" pydantic
)

:: 检查端口是否已占用，若占用则 kill 旧进程
netstat -ano | findstr ":%BACKEND_PORT% " >nul 2>&1
if %errorlevel%==0 (
    echo [提示] 端口 %BACKEND_PORT% 已被占用，正在关闭旧进程...
    for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":%BACKEND_PORT% "') do (
        taskkill /PID %%p /F >nul 2>&1
    )
    timeout /t 1 >nul
)

netsh advfirewall firewall show rule name="LZ_AIGC_%BACKEND_PORT%" >nul 2>&1
if %errorlevel% neq 0 (
    netsh advfirewall firewall add rule name="LZ_AIGC_%BACKEND_PORT%" dir=in action=allow protocol=TCP localport=%BACKEND_PORT% profile=private >nul 2>&1
)

echo 本机访问:         http://127.0.0.1:%BACKEND_PORT%
echo 局域网访问:       http://%LAN_IP%:%BACKEND_PORT%
echo 边栏插件地址:     http://%LAN_IP%:%BACKEND_PORT%/plugin
:: Tailscale IP
set TAILSCALE_IP=
for /f %%i in ('tailscale ip -4 2^>nul') do set TAILSCALE_IP=%%i
if defined TAILSCALE_IP (
    echo Tailscale 访问:   http://%TAILSCALE_IP%:%BACKEND_PORT%
)
echo.
start "LZ AIGC Tools" cmd /k "cd /d ""%~dp0"" && .venv\Scripts\activate && python -m uvicorn main:app --host %BIND_HOST% --port %BACKEND_PORT% --reload"

timeout /t 2 >nul
start "" "http://127.0.0.1:%BACKEND_PORT%/plugin"

endlocal
exit /b 0
