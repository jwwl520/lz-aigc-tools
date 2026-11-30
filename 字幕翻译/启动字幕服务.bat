@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8

title 字幕翻译服务 (端口 8766)
set SUBTITLE_PORT=8766
set LAN_IP=

for /f %%i in ('powershell -NoProfile -Command "(Get-NetIPAddress -AddressFamily IPv4 ^| Where-Object { $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -ne '127.0.0.1' } ^| Select-Object -First 1 -ExpandProperty IPAddress)"') do set LAN_IP=%%i
if not defined LAN_IP set LAN_IP=127.0.0.1

netsh advfirewall firewall show rule name="LZ_SUBTITLE_%SUBTITLE_PORT%" >nul 2>&1
if !errorlevel! neq 0 (
    netsh advfirewall firewall add rule name="LZ_SUBTITLE_%SUBTITLE_PORT%" dir=in action=allow protocol=TCP localport=%SUBTITLE_PORT% profile=private >nul 2>&1
)

echo ================================================
echo   字幕翻译服务
echo   本机访问:   http://127.0.0.1:%SUBTITLE_PORT%
echo   局域网访问: http://%LAN_IP%:%SUBTITLE_PORT%
echo   Ctrl+C 停止服务
echo ================================================
echo.

REM 找有 torch 的 Python
set "PYTHON_EXE="
for %%P in (
    "C:\Python313\python.exe"
    "C:\Python312\python.exe"
    "C:\Python311\python.exe"
    "C:\Python310\python.exe"
) do (
    if not defined PYTHON_EXE (
        if exist %%P (
            %%P -c "import torch" >nul 2>&1
            if !errorlevel! == 0 set "PYTHON_EXE=%%~P"
        )
    )
)

if not defined PYTHON_EXE (
    echo [提示] 未找到安装了 torch 的 Python，使用系统默认 Python
    set "PYTHON_EXE=python"
)

echo Python: %PYTHON_EXE%
echo.

"%PYTHON_EXE%" "%~dp0subtitle_tool\subtitle_service.py"

if errorlevel 1 (
    echo.
    echo [错误] 服务异常退出，请检查依赖是否安装完整
    pause
)

endlocal
