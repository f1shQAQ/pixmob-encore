#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR/desktop_app"

# 优先使用已有的 Python 3.10+ (兼容 Homebrew Apple Silicon / Intel / 官方安装包)
PY_BIN=""
for candidate in \
    /opt/homebrew/bin/python3 \
    /usr/local/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
    "$(command -v python3 || true)"; do
    if [ -n "$candidate" ] && [ -x "$candidate" ]; then
        PY_BIN="$candidate"
        break
    fi
done

if [ -z "$PY_BIN" ]; then
    echo "[错误] 未找到 python3，请先运行: brew install python"
    read -r -p "按回车键退出..."
    exit 1
fi

VENV_DIR="$SCRIPT_DIR/.venv_mac"
if [ ! -d "$VENV_DIR" ]; then
    echo "[首次启动] 正在创建独立虚拟环境 .venv_mac ..."
    "$PY_BIN" -m venv "$VENV_DIR"
fi

source "$VENV_DIR/bin/activate"

# 检查核心依赖，缺啥自动装啥
if ! python -c "import PySide6, numpy, serial, ScreenCaptureKit" >/dev/null 2>&1; then
    echo "[首次启动] 正在安装依赖 (PySide6, numpy, pyserial, sounddevice, pyobjc) ..."
    python -m pip install --upgrade pip
    python -m pip install -r "$SCRIPT_DIR/desktop_app/requirements.txt"
fi

echo "[启动] 正在打开 PixMob Wave2 桌面控制台 (macOS) ..."
exec python "$SCRIPT_DIR/desktop_app/app.py"
