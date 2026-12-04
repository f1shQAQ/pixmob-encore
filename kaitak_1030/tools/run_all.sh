#!/bin/bash
# 一键：提取 -> 逐秒特征 -> 生成核对页 -> 启动本地核对服务 (http://127.0.0.1:8777/)
set -e
VID="$(cd "${1:?用法: bash run_all.sh <现场视频文件夹>}" && pwd)"
cd "$(dirname "$0")"
WORK="$(cd .. && pwd)/work"
bash extract.sh "$VID" "$WORK"
python3 features.py "$WORK"
python3 build_review.py "$WORK" "$VID"
echo "REVIEW READY $(date +%T)"
python3 review_server.py 8777
