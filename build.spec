# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec — LZ AIGC Tools 启动器（轻量版）
#
# 架构：纯 GUI 启动器，运行时调用 .venv\Scripts\python.exe 启动 main.py
# 输出 exe 仅含 tkinter + pystray + pillow，< 30 MB
#
# 部署结构（exe 同目录）：
#   LZ_AIGC_Tools.exe
#   .venv\              ← 虚拟环境（含 torch/cv2/uvicorn 等）
#   main.py             ← 以及其他所有 .py 脚本
#   favicon.ico / *.html

import os

block_cipher = None

a = Analysis(
    ['tray_app.py'],
    pathex=['.'],
    binaries=[],
    datas=[
        ('favicon.ico', '.'),
    ],
    hiddenimports=[
        'pystray._win32',
        'PIL._imaging',
        'PIL._tkinter_finder',
        'winreg',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # 全部排除重型依赖（运行时通过子进程 .venv/python 调用）
        'torch', 'torchvision', 'cv2', 'numpy', 'scipy',
        'uvicorn', 'fastapi', 'starlette', 'anyio',
        'faster_whisper', 'ctranslate2', 'whisper',
        'bitsandbytes', 'transformers', 'pandas',
        'matplotlib', 'IPython', 'notebook',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='LZ_AIGC_Tools',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,      # 无黑窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='favicon.ico',
)


import os
import importlib.util

block_cipher = None


def _pkg_dir(name: str) -> str:
    """返回已安装包的目录"""
    spec = importlib.util.find_spec(name)
    if spec and spec.submodule_search_locations:
        return list(spec.submodule_search_locations)[0]
    raise FileNotFoundError(f"找不到包: {name}")


# faster_whisper assets（silero_vad_v6.onnx 等）
_fw_assets = os.path.join(_pkg_dir("faster_whisper"), "assets")

# ctranslate2 附带的模型/库目录（可选）
try:
    _ct2_dir = _pkg_dir("ctranslate2")
    _ct2_datas = [(_ct2_dir, "ctranslate2")]
except FileNotFoundError:
    _ct2_datas = []

# 同时分析两个入口，确保采集工具的依赖也被打包
a = Analysis(
    ['tray_app.py', '水印样本采集工具.py'],
    pathex=['.'],
    binaries=[],
    datas=[
        # 静态资源（随 exe 一起解包到 _MEIPASS）
        ('favicon.ico',       '.'),
        ('monitor.html',      '.'),
        ('plugin.html',       '.'),
        ('background.html',   '.'),
        # 采集工具源文件（运行时 importlib 动态加载）
        ('水印样本采集工具.py', '.'),
        # 模型文件（如果存在）
        *([('watermark_model_cnn.pth', '.')] if os.path.exists('watermark_model_cnn.pth') else []),
        # faster_whisper VAD 模型（silero_vad_v6.onnx 等）
        (_fw_assets, 'faster_whisper/assets'),
        # ctranslate2 全量（含 AVX2/AVX512 等 CPU kernel .dll）
        *_ct2_datas,
    ],
    hiddenimports=[
        'pystray._win32',
        'PIL._imaging',
        'PIL._tkinter_finder',
        'winreg',
        'uvicorn.logging',
        'uvicorn.loops',
        'uvicorn.loops.asyncio',
        'uvicorn.protocols',
        'uvicorn.protocols.http',
        'uvicorn.protocols.http.auto',
        'uvicorn.protocols.websockets',
        'uvicorn.protocols.websockets.auto',
        'uvicorn.lifespan',
        'uvicorn.lifespan.on',
        'anyio._backends._asyncio',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'matplotlib', 'scipy', 'pandas', 'IPython', 'notebook',
        'pytest', 'setuptools', 'distutils',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='LZ_AIGC_Tools',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,         # 无黑窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='favicon.ico',
)
