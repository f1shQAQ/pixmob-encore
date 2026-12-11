# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 打包配置：Windows 生成单文件 PixMob Encore.exe，Linux 生成单文件 PixMob Encore，macOS 生成 PixMob Encore.app
# 用法：在仓库根目录运行  pyinstaller --noconfirm packaging/pixmob.spec
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
APP_NAME = "PixMob Encore"
IS_MAC = sys.platform == "darwin"

hidden = ["serial.tools.list_ports", "certifi"]  # certifi: 打包后 HTTPS 校验用的根证书
if IS_MAC or sys.platform.startswith("linux"):
    hidden.append("sounddevice")
if IS_MAC:
    hidden += ["mac_system_audio", "objc", "Foundation", "CoreMedia", "ScreenCaptureKit", "dispatch"]

a = Analysis(
    [str(ROOT / "desktop_app" / "app.py")],
    pathex=[str(ROOT / "desktop_app"), str(ROOT / "agents")],
    datas=[(str(ROOT / "kaitak_1030" / "kaitak_1030.json"), "kaitak_1030")],
    hiddenimports=hidden,
    excludes=["tkinter", "matplotlib", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
              "PySide6.Qt3DCore", "PySide6.QtQuick3D", "PySide6.QtMultimedia", "PySide6.QtPdf"],
    noarchive=False,
)
pyz = PYZ(a.pure)

if IS_MAC:
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name=APP_NAME,
              console=False, argv_emulation=False, upx=False)
    coll = COLLECT(exe, a.binaries, a.datas, name=APP_NAME, upx=False)
    app = BUNDLE(
        coll,
        name=f"{APP_NAME}.app",
        bundle_identifier="com.pixmob.encore",
        info_plist={
            "CFBundleDisplayName": APP_NAME,
            "CFBundleShortVersionString": "1.0.1",
            "NSHighResolutionCapable": True,
            "NSMicrophoneUsageDescription": "用于采集音乐音频，让手环跟随节奏变色。",
            "NSScreenCaptureUsageDescription": "用于内录电脑播放的系统声音，让手环跟随音乐节奏变色（不会录制画面）。",
            "LSMinimumSystemVersion": "11.0",
        },
    )
else:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name=APP_NAME,
              console=False, upx=False, runtime_tmpdir=None)
