@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8

set "TOOL_BAT=d:\临时\自动脚本\飞书聊天记录\字幕翻译\启动字幕服务.bat"

if not exist "%TOOL_BAT%" (
    echo [错误] 未找到字幕工具目录: %TOOL_BAT%
    pause
    exit /b 1
)

echo 跳转到字幕翻译工具...
call "%TOOL_BAT%"

endlocal
exit /b %errorlevel%