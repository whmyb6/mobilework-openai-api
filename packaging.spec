# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：mobilework-openai-api（单文件 GUI 托盘服务端）。

用法：
    cd 项目目录
    _pack_env/Scripts/pyinstaller.exe packaging.spec --noconfirm
"""

import os

project_root = os.path.abspath(SPECPATH)  # noqa: F821  # PyInstaller 内置: spec 所在目录
assets_dir = os.path.join(project_root, "assets")

a = Analysis(
    ["launcher.py"],
    pathex=[project_root],
    binaries=[],
    datas=[
        (os.path.join(assets_dir, "app.ico"), "assets"),
        (os.path.join(assets_dir, "tray_16.png"), "assets"),
        (os.path.join(assets_dir, "tray_32.png"), "assets"),
        (os.path.join(assets_dir, "app_256.png"), "assets"),
    ],
    hiddenimports=[
        "pystray",
        "pystray._win32",
        "PIL",
        "PIL.Image",
        "win32ctypes.core",
        "single_instance",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["test", "tests"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="mobilework-openai-api",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,          # GUI 应用：无控制台窗口
    disable_windowed_traceback=False,
    icon=os.path.join(assets_dir, "app.ico"),
)
