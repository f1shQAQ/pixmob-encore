"""labels_1030.json + work/features.npz -> kaitak_1030.json (per-song lighting table).

Usage: python3 generate_show.py
Colors come from the venue-wide hue histogram of saturated, bright pixels (stage + wristband glow),
sampled ~1x per second, so effects faster than ~0.5 Hz are inferred, not measured.
"""
from __future__ import annotations

import colorsys
import json
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
A = np.load(ROOT / "work" / "features.npz")["A"]
labels = json.loads((ROOT / "labels_1030.json").read_text(encoding="utf-8"))["segments"]
setlist = json.loads((ROOT / "setlist_1030.json").read_text(encoding="utf-8"))["songs"]
HUE_NAMES = ["红", "橙", "黄", "黄绿", "绿", "青绿", "青", "天蓝", "蓝", "紫", "品红", "玫红"]

t = A[:, 0]
hist = A[:, 10:22]
val = A[:, 8]
lit = A[:, 7]
bright = A[:, 4:7]


def bin_rgb(k: int, hist_row: np.ndarray | None = None) -> list[int]:
    r, g, b = colorsys.hsv_to_rgb((k + 0.5) / 12, 1.0, 1.0)
    return [int(r * 255), int(g * 255), int(b * 255)]


def palette_of(mask: np.ndarray, max_n: int = 4) -> list[dict]:
    h = hist[mask].sum(0)
    if h.sum() <= 0:
        return []
    h = h / h.sum()
    out = []
    for k in np.argsort(-h)[:max_n]:
        if h[k] < 0.08 and out:
            break
        out.append({"rgb": bin_rgb(int(k)), "name": HUE_NAMES[k], "share": round(float(h[k]), 3)})
    # near-white wash (bright but unsaturated): add white if venue was bright yet little saturated light
    wash = float(np.mean((val[mask] > np.quantile(val, 0.7)) & (lit[mask] < np.quantile(lit, 0.3))))
    if wash > 0.25 and len(out) < max_n:
        out.append({"rgb": [255, 240, 225], "name": "白", "share": round(wash, 3)})
    return out


def effect_of(mask: np.ndarray) -> dict:
    h = hist[mask]
    dom = h.argmax(1)
    valid = h.sum(1) > 0
    sw = float(np.mean(dom[1:][valid[1:] & valid[:-1]] != dom[:-1][valid[1:] & valid[:-1]])) if valid.sum() > 2 else 0.0
    v = val[mask]
    cv = float(v.std() / (v.mean() + 1e-6))
    dv = float(np.mean(np.abs(np.diff(v))) / (v.mean() + 1e-6)) if len(v) > 2 else 0.0
    if sw > 0.40:
        kind = "beat_cycle"      # 每个鼓点换色
    elif dv > 0.30:
        kind = "strobe"          # 亮度剧烈跳变 → 重拍爆闪
    elif cv > 0.18:
        kind = "pulse"           # 跟鼓点明暗脉冲
    else:
        kind = "breathe"         # 稳定色慢呼吸
    return {"kind": kind, "color_switch_rate": round(sw, 3), "brightness_cv": round(cv, 3), "brightness_jump": round(dv, 3)}


songs_out = []
titles = {str(s["n"]): s for s in setlist}
for s in setlist:
    key = str(s["n"])
    segs = [x for x in labels if x["label"] == key]
    entry = {"n": s["n"], "title": s["title"], "captured": bool(segs)}
    if s.get("note"):
        entry["note"] = s["note"]
    if segs:
        start, end = min(x["start"] for x in segs), max(x["end"] for x in segs)
        mask = np.zeros(len(t), bool)
        for x in segs:
            mask |= (t >= x["start"]) & (t < x["end"])
        entry.update({
            "clock": f'{segs[0]["t"].split("–")[0]}',
            "duration": int(sum(x["end"] - x["start"] for x in segs)),
            "palette": palette_of(mask),
            "effect": effect_of(mask),
            "sections": [],
        })
        for x in segs:
            m = (t >= x["start"]) & (t < x["end"])
            if m.sum() < 5:
                continue
            entry["sections"].append({"offset": int(x["start"] - start), "duration": int(x["end"] - x["start"]),
                                      "palette": palette_of(m, 3), "effect": effect_of(m)["kind"]})
    songs_out.append(entry)

# fill songs with no footage from nearest captured neighbours (marked estimated)
for i, e in enumerate(songs_out):
    if e["captured"]:
        continue
    for d in range(1, len(songs_out)):
        for j in (i - d, i + d):
            if 0 <= j < len(songs_out) and songs_out[j]["captured"]:
                e.update({"palette": songs_out[j]["palette"], "effect": songs_out[j]["effect"], "sections": [],
                          "duration": titles[str(e["n"])]["est"], "estimated_from": songs_out[j]["title"]})
                break
        if "palette" in e:
            break

out = {
    "show": "The Weeknd · After Hours Til Dawn · 香港启德主场馆 2026-10-30",
    "method": "现场 4K 视频逐秒取色（饱和高亮像素色相直方图）+ 人工核对歌曲分段；效果类型由 ~1fps 采样推断",
    "songs": songs_out,
}
(ROOT / "kaitak_1030.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

other = {}
for x in labels:
    if not x["label"].isdigit():
        other[x["label"]] = other.get(x["label"], 0) + x["end"] - x["start"]
print("non-song seconds:", other)
for e in songs_out:
    pal = " ".join(f'{p["name"]}{round(p["share"] * 100)}%' for p in e.get("palette", []))
    tag = "" if e["captured"] else f'  (无视频，参考 {e.get("estimated_from")})'
    print(f'{e["n"]:02d} {e["title"][:26]:26s} {e.get("clock", "--:--:--"):>8s} {e.get("duration", 0):4d}s '
          f'{e.get("effect", {}).get("kind", ""):10s} {len(e.get("sections", []))}段  {pal}{tag}')
print("written", ROOT / "kaitak_1030.json")
