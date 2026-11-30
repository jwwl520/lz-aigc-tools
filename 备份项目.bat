@echo off
chcp 65001 >nul
rem ============================================
rem  项目备份脚本
rem  用法1: 双击运行, 备份到脚本同级的"项目备份"文件夹
rem  用法2: 拖拽任意U盘/移动硬盘文件夹到此脚本上
rem  只备份源码和配置, 排除虚拟环境/构建产物/缓存
rem ============================================

set SRC=%~dp0
set DST=%~1
if "%DST%"=="" set "DST=%~dp0..\飞书聊天记录_备份"

echo 源目录: %SRC%
echo 目标目录: %DST%
echo.
echo 正在备份, 请稍候...
echo.

robocopy "%SRC%" "%DST%" /MIR /XD .venv .venv-1 build dist __pycache__ /XF *.pyc *.log /R:2 /W:1 /NFL /NDL

if %errorlevel% LSS 8 (
    echo.
    echo [成功] 备份完成！目标文件夹: %DST%
    echo 可以直接把该文件夹拷贝到U盘或移动硬盘。
) else (
    echo.
    echo [失败] 备份过程中出现错误, 请检查路径和权限。
)

echo.
pause
