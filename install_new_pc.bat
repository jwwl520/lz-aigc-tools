@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8

echo ============================================
echo  LZ AIGC Tools - 新电脑联网安装脚本
echo ============================================
echo.

where py >nul 2>&1
if %errorlevel% neq 0 (
    echo [错误] 未检测到 Python 启动器 py。
    echo 请先安装 Python 3.13（安装时勾选 Add Python to PATH）。
    pause
    exit /b 1
)

if not exist requirements-lock.txt (
    echo [错误] 未找到 requirements-lock.txt
    echo 请确认你已从旧电脑拷贝完整项目目录。
    pause
    exit /b 1
)

echo [1/5] 创建虚拟环境 .venv ...
py -3.13 -m venv .venv
if %errorlevel% neq 0 (
    echo [错误] 创建虚拟环境失败，请确认已安装 Python 3.13 x64
    pause
    exit /b 1
)

echo [2/5] 升级 pip/setuptools/wheel ...
call .venv\Scripts\activate.bat
set PIP_COMMON=--retries 10 --timeout 120 --progress-bar off
python -m pip install -U pip setuptools wheel %PIP_COMMON%
if %errorlevel% neq 0 (
    echo [错误] pip 基础工具升级失败
    pause
    exit /b 1
)

echo [3/5] 安装项目依赖（首次可能较慢）...
set INSTALL_OK=0
for /L %%i in (1,1,3) do (
    echo [信息] 第 %%i/3 次安装依赖...
    python -m pip install -r requirements-lock.txt %PIP_COMMON%
    if !errorlevel! equ 0 (
        set INSTALL_OK=1
        goto :deps_done
    )
    echo [警告] 第 %%i 次安装失败，准备重试...
)

if %INSTALL_OK% neq 1 (
    echo [信息] 尝试先单独安装 OpenCV 大包后再重试整体安装...
    python -m pip install opencv-contrib-python==4.10.0.84 opencv-python-headless==4.10.0.84 %PIP_COMMON%
    if !errorlevel! neq 0 (
        echo [错误] OpenCV 大包单独安装失败（可能是网络不稳定），请稍后重试。
        pause
        exit /b 1
    )

    python -m pip install -r requirements-lock.txt %PIP_COMMON%
    if !errorlevel! neq 0 (
        echo [错误] 依赖安装失败，请检查网络后重试。
        pause
        exit /b 1
    )
)

:deps_done

echo [4/5] 检查 FFmpeg ...
where ffmpeg >nul 2>&1
if %errorlevel% neq 0 (
    echo [警告] 未检测到 ffmpeg，请安装并加入 PATH：
    echo         https://www.gyan.dev/ffmpeg/builds/
    echo         安装后重开终端再启动项目。
) else (
    ffmpeg -version | findstr /C:"ffmpeg version"
)

echo [5/5] 预下载字幕与翻译模型（服务端缓存）...
echo [信息] 这一步会把 Whisper / NLLB / Qwen 预拉到 D:\AI模型缓存
python 字幕翻译\subtitle_tool\download_models.py --with-qwen
if %errorlevel% neq 0 (
    echo [错误] 模型预下载失败，请检查网络后重试。
    pause
    exit /b 1
)

echo [完成] 模型缓存已就绪。

echo [6/6] 安装完成，准备启动...
echo.
echo 你可以双击 启动.bat 启动服务
echo 或执行：python -m uvicorn main:app --host 0.0.0.0 --port 8765 --reload
echo 局域网访问时请使用主机IP，例如：http://192.168.1.10:8765/monitor
echo.
pause
endlocal
exit /b 0
