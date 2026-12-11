#!/usr/bin/env bash
# 在 macOS 上生成 dist/PixMob-Encore-macOS.dmg（内含 PixMob Encore.app）
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m venv .venv_build
source .venv_build/bin/activate
python -m pip install --upgrade pip
python -m pip install -r desktop_app/requirements.txt pyinstaller
pyinstaller --noconfirm --clean packaging/pixmob.spec
# 未签名的 app 做 ad-hoc 签名，Apple Silicon 上才能启动
codesign --force --deep --sign - "dist/PixMob Encore.app"
rm -rf dist/dmg && mkdir -p dist/dmg
cp -R "dist/PixMob Encore.app" dist/dmg/
ln -s /Applications dist/dmg/Applications
hdiutil create -volname "PixMob Encore" -srcfolder dist/dmg -ov -format UDZO dist/PixMob-Encore-macOS.dmg
echo "完成：dist/PixMob-Encore-macOS.dmg"
