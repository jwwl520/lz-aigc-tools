@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8

echo 字幕翻译工具
echo ============
echo.

REM 优先找有 torch 的 Python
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
echo 启动字幕生成工具 UI...
echo.

"%PYTHON_EXE%" "%~dp0字幕生成.py"

endlocal
exit /b %errorlevel%
