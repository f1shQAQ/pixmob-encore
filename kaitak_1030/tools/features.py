"""Per-second color + audio features from extract.sh output.

Usage: python3 features.py <work_dir>
Writes <work_dir>/features.npz (t = seconds since 20:00:00 local).
"""
import sys
import wave
from pathlib import Path

import numpy as np

S = Path(sys.argv[1])
W, H = 160, 90
CLIPS = {  # id -> local start time (from filename, UTC+8)
    "0033": "20:21:52", "0034": "20:51:01", "0035": "21:04:55",
    "0036": "21:39:56", "0037": "21:53:50",
}


def t0(hms):
    h, m, s = map(int, hms.split(":"))
    return (h - 20) * 3600 + m * 60 + s


def rgb_to_hsv(a):
    a = a.astype(np.float32) / 255.0
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    mx, mn = a.max(-1), a.min(-1)
    d = mx - mn + 1e-6
    h = np.where(mx == r, (g - b) / d % 6, np.where(mx == g, (b - r) / d + 2, (r - g) / d + 4)) / 6.0
    s = np.where(mx > 0, (mx - mn) / (mx + 1e-6), 0)
    return h, s, mx


rows = []
for cid, start in CLIPS.items():
    raw = S / "raw" / f"{cid}.rgb"
    if not raw.exists():
        print("missing", cid)
        continue
    frames = np.fromfile(raw, dtype=np.uint8)
    frames = frames[: len(frames) // (W * H * 3) * W * H * 3].reshape(-1, H, W, 3)
    with wave.open(str(S / "audio" / f"{cid}.wav")) as w:
        sr = w.getframerate()
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    nsec = len(pcm) // sr
    rms = np.sqrt((pcm[: nsec * sr].reshape(nsec, sr) ** 2).mean(1))
    base = t0(start)
    for i, f in enumerate(frames):
        h, s, v = rgb_to_hsv(f)
        lit = (v > 0.30) & (s > 0.35)
        hist = np.histogram(h[lit], bins=12, range=(0, 1), weights=v[lit])[0]
        bright = f[v > np.quantile(v, 0.9)].mean(0)
        ts = i * 1.001  # keyframes every 1.001 s (29.97 fps GOP)
        k = int(ts)
        rows.append([base + ts, *f.reshape(-1, 3).mean(0), *bright, lit.mean(), v.mean(),
                     rms[k] if k < nsec else 0, *hist, int(cid)])

A = np.array(rows, dtype=np.float32)
np.savez(S / "features.npz", A=A)
print(A.shape, "t range", A[0, 0], A[-1, 0])
