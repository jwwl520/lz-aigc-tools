@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================
echo  LZ AIGC Tools - 打包脚本
echo ============================================
echo.

rem 激活虚拟环境
call .venv\Scripts\activate.bat
if errorlevel 1 (
    echo [ERROR] 无法激活虚拟环境，请确保 .venv 存在
    pause
    exit /b 1
)

rem 安装/更新打包依赖
echo [1/3] 检查依赖...
pip install pystray pillow pyinstaller --quiet
if errorlevel 1 (
    echo [ERROR] 依赖安装失败
    pause
    exit /b 1
)

rem 清理旧输出
echo [2/3] 清理旧产物...
if exist dist\LZ_AIGC_Tools.exe del /f /q dist\LZ_AIGC_Tools.exe
if exist build rmdir /s /q build

rem 执行打包
echo [3/3] 打包中（首次较慢，约 2-5 分钟）...
pyinstaller build.spec --noconfirm
if errorlevel 1 (
    echo.
    echo [ERROR] 打包失败，请查看上方错误信息
    pause
    exit /b 1
)

echo.
echo ============================================
echo  打包成功！
echo  输出文件：dist\LZ_AIGC_Tools.exe
echo ============================================
echo.

rem 询问是否立即运行测试
set /p RUNTEST=是否立即启动测试？(y/N): 
if /i "%RUNTEST%"=="y" (
    start "" "dist\LZ_AIGC_Tools.exe"
)

pause
