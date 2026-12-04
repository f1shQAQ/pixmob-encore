"""
Real-time music FFT analyzer & lighting mapper tailored for PixMob Wave2 Gen3 (~14 Hz RF).
"""

from __future__ import annotations

import colorsys
import time
from collections import deque
from dataclasses import dataclass

import numpy as np

from band_model import BandCalibration

THEMES: dict[str, dict] = {
    "afterhours": {
        "title": "After Hours",
        "subtitle": "暗红 / 暖金鼓点脉冲",
        "accent": "#ff1e42",
        "palette": [
            (255, 0, 20),
            (255, 45, 0),
            (255, 145, 0),
            (200, 0, 50),
            (255, 0, 100),
        ],
    },
    "dawnfm": {
        "title": "Dawn FM",
        "subtitle": "冰蓝 / 赛博青 / 霓虹紫",
        "accent": "#00d4ff",
        "palette": [
            (0, 180, 255),
            (90, 0, 255),
            (0, 255, 220),
            (185, 40, 255),
            (35, 130, 255),
        ],
    },
    "blinding": {
        "title": "Blinding Lights",
        "subtitle": "重鼓瞬切高对比霓虹",
        "accent": "#ff9e00",
        "palette": [
            (255, 0, 48),
            (255, 168, 0),
            (210, 0, 255),
            (0, 225, 255),
            (255, 240, 220),
        ],
    },
    "rainbow": {
        "title": "全彩频谱",
        "subtitle": "随旋律流动的 360° 霓虹",
        "accent": "#b84dff",
        "palette": [],
    },
    "kaitak1030": {
        "title": "启德 10/30",
        "subtitle": "还原现场逐首灯光",
        "accent": "#ff2d55",
        "palette": [],
    },
    "custom": {
        "title": "自定义单色脉冲",
        "subtitle": "锁定指定颜色跟拍呼吸",
        "accent": "#ff4081",
        "palette": [],
    },
}


@dataclass
class AnalysisFrame:
    rgb: tuple[int, int, int]           # 感知颜色 (屏幕上应该看到的样子)
    release_code: int
    bars: list[float]       # 24 根可视化频谱柱 (0.0 ~ 1.0)
    bass: float             # 0.0 ~ 1.0
    mid: float              # 0.0 ~ 1.0
    high: float             # 0.0 ~ 1.0
    level: float            # 综合亮度 (0.0 ~ 1.0)
    is_beat: bool
    is_silent: bool
    bpm: float
    band_rgb: tuple[int, int, int] = (0, 0, 0)  # 经亮度校准、实际发给手环的值


class MusicLightEngine:
    """将实时 PCM 音频块转为可视化频谱 + 适合 PixMob RF 的 RGB 灯光帧。"""

    def __init__(self, num_bars: int = 24) -> None:
        self.num_bars = num_bars
        self.theme: str = "afterhours"
        self.custom_rgb: tuple[int, int, int] = (255, 0, 64)
        self.sensitivity: float = 1.0
        self.min_brightness: float = 0.08
        self.smooth_mode: int = 1  # 0=极快爆闪, 1=标准律动, 2=柔和渐变
        self.show = None  # KaitakShow，主题为 kaitak1030 时使用
        self._show_kind: str = ""
        self.cal = BandCalibration()  # 手环亮度校准 (app 会换成从校准文件读取的那份)

        self._peak_env: float = 0.08
        self._bar_peak: float = 0.15
        self._smooth_level: float = 0.0
        self._smooth_bars = np.zeros(num_bars, dtype=np.float32)
        self._bass_history: deque[float] = deque(maxlen=28)
        self._beat_times: deque[float] = deque(maxlen=10)
        self._last_beat_time: float = 0.0
        self._palette_idx: int = 0
        self._hue: float = 0.0
        self._bpm: float = 0.0

    def reset(self) -> None:
        self._peak_env = 0.08
        self._smooth_level = 0.0
        self._smooth_bars.fill(0.0)
        self._bass_history.clear()
        self._beat_times.clear()
        self._bpm = 0.0

    def process(self, mono_samples: np.ndarray, sample_rate: int) -> AnalysisFrame:
        now = time.monotonic()
        n = len(mono_samples)
        if n < 64:
            return AnalysisFrame((0, 0, 0), 1, [0.0] * self.num_bars, 0.0, 0.0, 0.0, 0.0, False, True, self._bpm)

        rms = float(np.sqrt(np.mean(mono_samples * mono_samples)))
        if rms < 0.0022:
            self._smooth_level *= 0.72
            self._smooth_bars *= 0.72
            if self._smooth_level < 0.015:
                self._smooth_level = 0.0
            return AnalysisFrame(
                (0, 0, 0),
                1,
                self._smooth_bars.tolist(),
                0.0,
                0.0,
                0.0,
                self._smooth_level,
                False,
                True,
                self._bpm,
            )

        window = np.hanning(n).astype(np.float32)
        spec = np.abs(np.fft.rfft(mono_samples * window)) / (n * 0.25)
        freqs = np.fft.rfftfreq(n, d=1.0 / sample_rate)

        # 计算 24 段对数频谱柱 (30 Hz ~ 12000 Hz)
        edges = np.geomspace(30.0, min(12000.0, sample_rate * 0.45), self.num_bars + 1)
        raw_bars = np.zeros(self.num_bars, dtype=np.float32)
        for i in range(self.num_bars):
            mask = (freqs >= edges[i]) & (freqs < edges[i + 1])
            if np.any(mask):
                raw_bars[i] = float(np.max(spec[mask]))
        self._bar_peak = max(float(np.max(raw_bars)), self._bar_peak * 0.985, 0.05)
        norm_bars = np.clip((raw_bars * self.sensitivity) / self._bar_peak, 0.0, 1.0)
        self._smooth_bars = np.maximum(norm_bars, self._smooth_bars * 0.78)

        bass_mask = (freqs >= 28) & (freqs <= 165)
        mid_mask = (freqs > 165) & (freqs <= 1400)
        high_mask = (freqs > 1400) & (freqs <= 6500)

        bass_raw = float(np.mean(spec[bass_mask])) if np.any(bass_mask) else 0.0
        mid_raw = float(np.mean(spec[mid_mask])) if np.any(mid_mask) else 0.0
        high_raw = float(np.mean(spec[high_mask])) if np.any(high_mask) else 0.0

        energy = (bass_raw * 1.7 + mid_raw * 0.85 + high_raw * 0.55) * self.sensitivity
        self._peak_env = max(energy, self._peak_env * 0.986, 0.03)
        norm_energy = min(1.0, energy / self._peak_env)

        bass_n = min(1.0, (bass_raw * 1.8 * self.sensitivity) / self._peak_env)
        mid_n = min(1.0, (mid_raw * 1.6 * self.sensitivity) / self._peak_env)
        high_n = min(1.0, (high_raw * 1.8 * self.sensitivity) / self._peak_env)

        # 平滑系数随模式调整
        if self.smooth_mode == 0:
            up_k, down_k = 0.88, 0.45
        elif self.smooth_mode == 2:
            up_k, down_k = 0.55, 0.18
        else:
            up_k, down_k = 0.76, 0.30

        if norm_energy > self._smooth_level:
            self._smooth_level = self._smooth_level * (1.0 - up_k) + norm_energy * up_k
        else:
            self._smooth_level = self._smooth_level * (1.0 - down_k) + norm_energy * down_k

        # 低音鼓点检测
        avg_bass = (sum(self._bass_history) / len(self._bass_history)) if self._bass_history else bass_raw
        self._bass_history.append(bass_raw)
        is_beat = (
            bass_raw > avg_bass * 1.36
            and bass_n > 0.30
            and (now - self._last_beat_time) > 0.22
        )
        if is_beat:
            if self._last_beat_time > 0:
                dt = now - self._last_beat_time
                if 0.24 <= dt <= 1.5:
                    self._beat_times.append(dt)
                    if len(self._beat_times) >= 3:
                        med = float(np.median(list(self._beat_times)))
                        bpm = 60.0 / med
                        while bpm < 70:
                            bpm *= 2
                        while bpm > 190:
                            bpm /= 2
                        self._bpm = bpm
            self._last_beat_time = now
            self._palette_idx += 1
            self._hue = (self._hue + 0.13) % 1.0

        # 拉大动态对比度：弱拍暗下去、强拍和鼓点猛冲上去，实拍手环更有“呼吸感”
        dynamic = self._smooth_level ** 1.75
        brightness = self.min_brightness + (1.0 - self.min_brightness) * dynamic
        if is_beat:
            brightness = min(1.0, max(brightness * 1.45, 0.78))

        if self.theme == "rainbow":
            self._hue = (self._hue + 0.005 + 0.015 * high_n) % 1.0
            rf, gf, bf = colorsys.hsv_to_rgb(self._hue, 1.0, brightness)
            r, g, b = int(rf * 255), int(gf * 255), int(bf * 255)
        elif self.theme == "custom":
            cr, cg, cb = self.custom_rgb
            r = int(cr * brightness)
            g = int(cg * brightness)
            b = int(cb * brightness)
        elif self.theme == "kaitak1030" and self.show is not None and self.show.available:
            seq, kind, _, _ = self.show.current()
            self._show_kind = kind
            if kind == "beat_cycle":
                base = seq[self._palette_idx % len(seq)]
            elif kind == "pulse":
                # 主色为主，每 8 拍点缀一次副色
                base = seq[(self._palette_idx // 8) % len(seq)] if self._palette_idx % 8 == 7 else seq[0]
            else:
                base = seq[0]
            if kind == "strobe":
                # 重拍满亮，其余压暗，拉开爆闪对比
                brightness = 1.0 if is_beat else max(self.min_brightness, brightness * 0.35)
            elif kind == "breathe":
                # 不跟鼓点猛冲，只随整体响度缓慢起伏
                brightness = self.min_brightness + (1.0 - self.min_brightness) * (0.30 + 0.70 * self._smooth_level)
            r, g, b = (int(c * brightness) for c in base)
        else:
            palette = THEMES.get(self.theme, THEMES["afterhours"])["palette"]
            br, bg, bb = palette[self._palette_idx % len(palette)]
            sparkle = min(0.28, high_n * 0.20)
            r = int(min(255, (br + (255 - br) * sparkle) * brightness))
            g = int(min(255, (bg + (255 - bg) * sparkle) * brightness))
            b = int(min(255, (bb + (255 - bb) * sparkle) * brightness))

        # (r, g, b) 是「看起来该多亮」的感知颜色，和屏幕显示一致；
        # 发给手环前由校准曲线换算成 LED 线性光：伽马 + 白平衡 + 6-bit 可见区间 [dead, 252]
        r, g, b = (max(0, min(255, int(c))) for c in (r, g, b))
        if max(r, g, b) < 10 and self.min_brightness <= 0.01:
            r = g = b = 0
        band_rgb = self.cal.encode((r, g, b)) if max(r, g, b) > 0 else (0, 0, 0)

        if self.smooth_mode == 0:
            rel = 0 if is_beat else 1
        elif self.smooth_mode == 2:
            rel = 2 if is_beat else 3
        else:
            rel = 1 if is_beat else 2
        if self.theme == "kaitak1030" and self._show_kind == "strobe":
            rel = 0 if is_beat else 1
        elif self.theme == "kaitak1030" and self._show_kind == "breathe":
            rel = 3

        return AnalysisFrame(
            rgb=(r, g, b),
            release_code=rel,
            bars=self._smooth_bars.tolist(),
            bass=bass_n,
            mid=mid_n,
            high=high_n,
            level=brightness,
            is_beat=is_beat,
            is_silent=False,
            bpm=self._bpm,
            band_rgb=band_rgb,
        )
