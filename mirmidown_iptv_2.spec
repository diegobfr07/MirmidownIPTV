# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec — Mirmidown IPTV 2.0 (Single-file portatil com PyWebView + WebView2 + libmpv)."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

project_root = Path(SPECPATH).resolve()
mpv_dll = project_root / "libs" / "mpv" / "libmpv-2.dll"
icon_ico = project_root / "assets" / "mirmidown.ico"
splash_png = project_root / "assets" / "splash_mirmidown.png"

binaries = []
if mpv_dll.exists():
    binaries.append((str(mpv_dll), "libs/mpv"))

binaries += collect_dynamic_libs("webview")
binaries += collect_dynamic_libs("clr_loader")
binaries += collect_dynamic_libs("pythonnet")

datas = [
    (str(project_root / "web"), "web"),
    (str(project_root / "assets" / "logo_mirmidown.png"), "assets"),
    (str(project_root / "assets" / "mirmidown.ico"), "assets"),
    (str(project_root / "assets" / "mirmidown_icon.png"), "assets"),
    (str(splash_png), "assets"),
]
datas += collect_data_files("webview")
datas += collect_data_files("clr_loader")
datas += collect_data_files("pythonnet")

hiddenimports = [
    "keyring.backends.Windows",
    "win32ctypes.pywin32",
    "clr",
    "pythonnet",
    "clr_loader",
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
]
hiddenimports += collect_submodules("webview")

a = Analysis(
    [str(project_root / "app" / "main.py")],
    pathex=[str(project_root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["PySide6", "PyQt5", "PyQt6", "tkinter", "matplotlib", "numpy", "scipy"],
    noarchive=False,
)

pyz = PYZ(a.pure)

splash = Splash(
    str(splash_png),
    binaries=a.binaries,
    datas=a.datas,
    text_pos=None,
    minify_script=True,
    always_on_top=True,
)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    splash,
    splash.binaries,
    [],
    name="MirmidownIPTV-2.0",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(icon_ico) if icon_ico.exists() else None,
)
