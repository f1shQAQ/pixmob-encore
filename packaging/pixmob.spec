# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 打包配置：Windows 生成单文件 PixMob Encore.exe，Linux 生成单文件 PixMob Encore，macOS 生成 PixMob Encore.app
# 用法：在仓库根目录运行  pyinstaller --noconfirm packaging/pixmob.spec
import hashlib
import shutil
import sys
import tarfile
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
APP_NAME = "PixMob Encore"
IS_MAC = sys.platform == "darwin"

hidden = ["serial.tools.list_ports", "certifi"]  # certifi: 打包后 HTTPS 校验用的根证书
if IS_MAC or sys.platform.startswith("linux"):
    hidden.append("sounddevice")
if IS_MAC:
    hidden += ["mac_system_audio", "objc", "Foundation", "CoreMedia", "ScreenCaptureKit", "dispatch"]

# agent 的 hook 程序：每次工具调用都会启动，所以单独打成只含标准库的小程序（主程序启动太慢）。
# 压成一个 tar.gz 放进主程序，接入 agent 时由 install_hooks.py 解压到用户目录。
hook_a = Analysis(
    [str(ROOT / "agents" / "pixmob_hook.py")],
    pathex=[str(ROOT / "agents")],
    hiddenimports=["pixmob_cloud_client", "certifi"],
    excludes=["tkinter", "numpy", "PySide6"],
)
hook_exe = EXE(PYZ(hook_a.pure), hook_a.scripts, [], exclude_binaries=True, name="pixmob_hook",
               console=True, upx=False)
hook_dir = COLLECT(hook_exe, hook_a.binaries, hook_a.datas, name="pixmob_hook", upx=False)
hook_archive = Path(workpath) / "pixmob_hook.tar.gz"
with tarfile.open(hook_archive, "w:gz") as tar:
    tar.add(hook_dir.name, arcname=".")
shutil.rmtree(hook_dir.name)  # 已经压进 tar.gz，dist 里不留中间产物

# 版本号只由 hook 的源码决定：源码没变时重新打包，客户端不会要求用户重新接入 agent
hook_src = b"".join((ROOT / "agents" / name).read_bytes().replace(b"\r\n", b"\n")
                    for name in ("pixmob_hook.py", "pixmob_cloud_client.py"))
hook_version = Path(workpath) / "pixmob_hook.version"
hook_version.write_text(hashlib.sha256(hook_src).hexdigest()[:10], encoding="ascii")

INTEGRATIONS = ROOT / "agents" / "integrations"
agent_datas = [(str(hook_archive), "agents"), (str(hook_version), "agents")] + [
    (str(INTEGRATIONS / name), "agents/integrations")
    for name in ("claude-code.settings.json", "codex.hooks.json", "antigravity.hooks.json", "grok-build.pixmob.json")
] + [
    (str(ROOT / "agents" / "grok" / name), "agents/grok")
    for name in ("GROK_INSTALL_PROMPT_NOFILE.md", "GROK_UPDATE_PROMPT.md")
]

a = Analysis(
    [str(ROOT / "desktop_app" / "app.py")],
    pathex=[str(ROOT / "desktop_app"), str(ROOT / "agents"), str(INTEGRATIONS)],
    datas=[(str(ROOT / "kaitak_1030" / "kaitak_1030.json"), "kaitak_1030")] + agent_datas,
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
            "CFBundleShortVersionString": "1.2.0",
            "NSHighResolutionCapable": True,
            "NSMicrophoneUsageDescription": "用于采集音乐音频，让手环跟随节奏变色。",
            "NSScreenCaptureUsageDescription": "用于内录电脑播放的系统声音，让手环跟随音乐节奏变色（不会录制画面）。",
            "LSMinimumSystemVersion": "11.0",
        },
    )
else:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name=APP_NAME,
              console=False, upx=False, runtime_tmpdir=None)
