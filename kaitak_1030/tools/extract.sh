#!/bin/bash
# 从 5 段 DJI 视频提取：每个关键帧(约1s)一张 160x90 RGB、每 5s 一张 480x270 缩略图、8kHz 单声道音频。
# 原视频只读。用法: bash extract.sh <视频目录> <输出目录>
VID="$1"; OUT="$2"
mkdir -p "$OUT/raw" "$OUT/thumb" "$OUT/audio"
for id in 0033 0034 0035 0036 0037; do
  if [ -s "$OUT/audio/$id.wav" ] && [ -f "$OUT/raw/$id.done" ]; then echo "skip $id"; continue; fi
  f=$(ls "$VID"/DJI_*_${id}_D.MP4)
  mkdir -p "$OUT/thumb/$id"
  echo "start $id $(date +%T)"
  ffmpeg -hide_banner -loglevel error -y -skip_frame nokey -i "$f" \
    -filter_complex "[0:v:0]split=2[a][b];[a]scale=160:90:flags=area,format=rgb24[r];[b]fps=1/5,scale=480:270[t]" \
    -map "[r]" -vsync passthrough -f rawvideo "$OUT/raw/$id.rgb" \
    -map "[t]" -q:v 4 "$OUT/thumb/$id/%05d.jpg" \
    -map 0:a:0 -ac 1 -ar 8000 "$OUT/audio/$id.wav" 2>&1 | grep -v "PPS changed"
  touch "$OUT/raw/$id.done"
  echo "done $id $(date +%T)"
done
echo ALLDONE
