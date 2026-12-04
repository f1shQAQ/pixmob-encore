"""Build the per-segment review page for the 2026-10-30 Kai Tak recording.

Usage:
    python build_review.py <work_dir> <video_dir>

<work_dir> must contain features.npz (from features.py) and thumb/<clip>/NNNNN.jpg.
Output goes to kaitak_1030/review/ (index.html + img/ + audio/), next to this tools folder.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np

WORK = Path(sys.argv[1])
VIDEO_DIR = Path(sys.argv[2])
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "review"

CLIPS = {  # clip id -> (local start "HH:MM:SS", filename)
    "0033": "20:21:52", "0034": "20:51:01", "0035": "21:04:55",
    "0036": "21:39:56", "0037": "21:53:50",
}
WIN, MINGAP, QUANT = 15, 25, 0.72
HUE_NAMES = ["红", "橙", "黄", "黄绿", "绿", "青绿", "青", "天蓝", "蓝", "紫", "品红", "玫红"]


def hms_to_s(hms: str) -> int:
    h, m, s = map(int, hms.split(":"))
    return (h - 20) * 3600 + m * 60 + s


def s_to_hms(s: float) -> str:
    s = int(round(s))
    return f"{20 + s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def hue_rgb(k: int) -> str:
    import colorsys
    r, g, b = colorsys.hsv_to_rgb((k + 0.5) / 12, 0.9, 1.0)
    return f"#{int(r * 255):02x}{int(g * 255):02x}{int(b * 255):02x}"


def locate(t: float) -> tuple[str, float]:
    """global second -> (clip id, offset seconds inside that clip)"""
    best = None
    for cid, st in CLIPS.items():
        off = t - hms_to_s(st)
        if off >= 0 and (best is None or off < best[1]):
            best = (cid, off)
    return best


# ---------- segmentation ----------
A = np.load(WORK / "features.npz")["A"]
t = A[:, 0].astype(int)
T0, n = t.min(), t.max() - t.min() + 1
F = np.full((n, 15), np.nan)
hist = A[:, 10:22] / (A[:, 10:22].sum(1, keepdims=True) + 1e-6)
mean = A[:, 1:4] / (A[:, 1:4].sum(1, keepdims=True) + 1e-6)
F[t - T0] = np.hstack([hist, mean])
BR = np.full((n, 3), np.nan); BR[t - T0] = A[:, 4:7]
for i in range(1, n):
    if np.isnan(F[i, 0]):
        F[i] = F[i - 1]; BR[i] = BR[i - 1]
score = np.zeros(n)
for i in range(WIN, n - WIN):
    score[i] = np.abs(F[i - WIN:i].mean(0) - F[i:i + WIN].mean(0)).sum()
thr = np.quantile(score, QUANT)
picked: list[int] = []
for i in np.argsort(-score):
    if score[i] < thr:
        break
    if all(abs(i - p) >= MINGAP for p in picked):
        picked.append(int(i))
bounds = [0] + sorted(picked) + [n]

segs = []
for a, b in zip(bounds[:-1], bounds[1:]):
    h = F[a:b, :12].mean(0)
    top = [int(k) for k in np.argsort(-h)[:3] if h[k] > 0.08]
    br = np.nanmean(BR[a:b], 0)
    segs.append({
        "start": T0 + a, "end": T0 + b, "dur": int(b - a),
        "hues": [{"name": HUE_NAMES[k], "pct": round(float(h[k]) * 100), "hex": hue_rgb(k)} for k in top],
        "bright": "#%02x%02x%02x" % tuple(int(min(255, c)) for c in br),
        "edge": round(float(score[a]), 2),
    })

# ---------- prefill: monotonic DP alignment to setlist by duration ----------
setlist = json.loads((ROOT / "setlist_1030.json").read_text(encoding="utf-8"))["songs"]
labels = [{"key": "pre", "title": "候场 / 开场前", "est": 40}] + \
         [{"key": str(s["n"]), "title": f'{s["n"]:02d}. {s["title"]}', "est": s["est"]} for s in setlist] + \
         [{"key": "post", "title": "散场 / 结束后", "est": 60}]
M, N = len(segs), len(labels)
d = np.array([s["dur"] for s in segs], float)
cum = np.concatenate([[0], np.cumsum(d)])
INF = 1e18
dp = np.full((N + 1, M + 1), INF); dp[0, 0] = 0
back = np.zeros((N + 1, M + 1), int)
for i in range(1, N + 1):
    est = labels[i - 1]["est"]
    for j in range(i, M + 1):
        for k in range(i - 1, j):
            if dp[i - 1, k] >= INF:
                continue
            dur = cum[j] - cum[k]
            c = dp[i - 1, k] + ((dur - est) / est) ** 2 - 0.15 * segs[k]["edge"]
            if c < dp[i, j]:
                dp[i, j] = c; back[i, j] = k
j = M
for i in range(N, 0, -1):
    k = back[i, j]
    for s in range(k, j):
        segs[s]["guess"] = labels[i - 1]["key"]
    j = k

# ---------- assets ----------
if OUT.exists():
    shutil.rmtree(OUT)
(OUT / "img").mkdir(parents=True); (OUT / "audio").mkdir()
for idx, s in enumerate(segs):
    s["id"] = idx
    s["t"] = f'{s_to_hms(s["start"])}–{s_to_hms(s["end"])}'
    imgs = []
    for q in (0.12, 0.38, 0.62, 0.88):
        cid, off = locate(s["start"] + q * s["dur"])
        src = WORK / "thumb" / cid / f"{int(off // 5) + 1:05d}.jpg"
        if src.exists():
            name = f"{idx:03d}_{len(imgs)}.jpg"
            shutil.copy(src, OUT / "img" / name)
            imgs.append(f"img/{name}")
    s["imgs"] = imgs
    mid = s["start"] + s["dur"] / 2
    cid, off = locate(mid - min(7.5, s["dur"] / 2))
    video = next(VIDEO_DIR.glob(f"DJI_*_{cid}_D.MP4"))
    length = min(15, s["dur"])
    aout = OUT / "audio" / f"{idx:03d}.m4a"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", f"{off:.2f}", "-t", str(length),
                    "-i", str(video), "-vn", "-ac", "2", "-c:a", "aac", "-b:a", "128k", str(aout)], check=True)
    s["audio"] = f"audio/{idx:03d}.m4a"
    s["clip"] = cid
    s["clip_offset"] = round(s["start"] - hms_to_s(CLIPS[cid]), 1) if cid == locate(s["start"])[0] else None
    print(f"[{idx + 1}/{M}] {s['t']} {s['guess']}", flush=True)

data = {"segments": segs, "labels": labels}
html = (Path(__file__).parent / "review_template.html").read_text(encoding="utf-8")
(OUT / "index.html").write_text(html.replace("/*__DATA__*/null", json.dumps(data, ensure_ascii=False, default=lambda o: o.item())), encoding="utf-8")
print("segments:", M, "->", OUT / "index.html")
