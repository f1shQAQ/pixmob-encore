#!/usr/bin/env bash
# 在 Linux 上生成 dist/PixMob-Encore-Linux-x86_64.tar.gz（内含单文件可执行程序）
# 运行时需要：sudo apt install libportaudio2 libegl1 libxcb-cursor0
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m venv .venv_build
source .venv_build/bin/activate
python -m pip install --upgrade pip
python -m pip install -r desktop_app/requirements.txt pyinstaller
pyinstaller --noconfirm --clean packaging/pixmob.spec
ARCH="$(uname -m)"
rm -rf dist/linux && mkdir -p "dist/linux/PixMob-Encore"
cp "dist/PixMob Encore" "dist/linux/PixMob-Encore/PixMob Encore"
chmod +x "dist/linux/PixMob-Encore/PixMob Encore"
tar -C dist/linux -czf "dist/PixMob-Encore-Linux-${ARCH}.tar.gz" PixMob-Encore
echo "完成：dist/PixMob-Encore-Linux-${ARCH}.tar.gz"
