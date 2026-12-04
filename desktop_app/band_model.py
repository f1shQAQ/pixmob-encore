"""PixMob Wave2 手环的「真实观感」模型：亮度曲线 + ESP32 发射时序 + 手环自身的保持/渐暗。

两件事：
1. BandCalibration —— 屏幕和 LED 的亮度换算。
   引擎算出来的是「看起来多亮」(感知亮度, 和屏幕显示一致)，LED 却是按占空比线性发光，
   所以发给手环前要按伽马曲线换算成线性光，再映射到 6-bit 的可见区间 [dead, 252]。
2. BandSimulator —— 按固件的真实规则模拟「手环此刻是什么样子」，给虚拟手环预览用：
   - ESP32 每发一帧要阻塞 50 ms，期间收到的多条指令只有最后一条会被发出去；
   - 帧发完 (46.08 ms 位流) 手环才收到，所以手环天生比屏幕晚 50~100 ms；
   - 有颜色时固件每 90 ms 自动重发同色续帧；
   - 手环收到帧后按 attack / hold / release 自己淡入、保持、渐暗。
   各档 hold / release 的毫秒数手环厂商没有公开，默认值是估计，
   通过控制台「手环校准」对照真实手环调准后保存在 ~/.pixmob_calibration.json。
"""
from __future__ import annotations

import json
import math
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path

CAL_FILE = Path.home() / ".pixmob_calibration.json"

# 估计值 (未校准)。下标 = 帧里的 3-bit 档位 0..7，单位 ms
DEFAULT_ATTACK_MS = [0, 40, 80, 150, 250, 400, 650, 1000]
DEFAULT_HOLD_MS = [0, 30, 70, 110, 160, 230, 320, 450]
DEFAULT_RELEASE_MS = [0, 60, 150, 300, 500, 800, 1200, 2000]


def q4(v: float) -> int:
    """量化到手环真实 6-bit 步长 (固件发送时 >>2)。"""
    return max(0, min(252, int(round(v / 4.0)) * 4))


@dataclass
class BandCalibration:
    dead: int = 16                 # 最低可见值 (8-bit 刻度，4 的倍数)：低于它手环基本不亮
    gamma: float = 2.2             # 感知亮度 -> LED 线性光 的伽马
    wb: list[float] = field(default_factory=lambda: [1.0, 0.82, 0.85])  # LED 白平衡 (绿/蓝灯珠偏亮)
    attack_ms: list[float] = field(default_factory=lambda: list(DEFAULT_ATTACK_MS))
    hold_ms: list[float] = field(default_factory=lambda: list(DEFAULT_HOLD_MS))
    release_ms: list[float] = field(default_factory=lambda: list(DEFAULT_RELEASE_MS))
    extra_delay_ms: float = 0.0    # 预览额外延后 (USB/屏幕等未建模的延迟)
    calibrated_brightness: bool = False
    calibrated_timing: bool = False

    # ---------- 存取 ----------
    @classmethod
    def load(cls, path: Path = CAL_FILE) -> "BandCalibration":
        cal = cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cal
        for k, v in data.items():
            if hasattr(cal, k):
                setattr(cal, k, v)
        cal._sanitize()
        return cal

    def save(self, path: Path = CAL_FILE) -> Path:
        self._sanitize()
        path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=1), encoding="utf-8")
        return path

    def copy_from(self, other: "BandCalibration") -> None:
        for k, v in asdict(other).items():
            setattr(self, k, list(v) if isinstance(v, list) else v)

    def reset_defaults(self) -> None:
        self.copy_from(BandCalibration())

    def _sanitize(self) -> None:
        self.dead = q4(max(4, min(80, int(self.dead))))
        self.gamma = float(max(1.0, min(4.0, float(self.gamma))))
        for name, default in (("attack_ms", DEFAULT_ATTACK_MS), ("hold_ms", DEFAULT_HOLD_MS),
                              ("release_ms", DEFAULT_RELEASE_MS)):
            vals = list(getattr(self, name))
            if len(vals) != 8:
                vals = list(default)
            setattr(self, name, [float(max(0.0, min(5000.0, v))) for v in vals])
        if len(self.wb) != 3:
            self.wb = [1.0, 0.82, 0.85]
        self.extra_delay_ms = float(max(0.0, min(300.0, self.extra_delay_ms)))

    @property
    def is_calibrated(self) -> bool:
        return bool(self.calibrated_brightness and self.calibrated_timing)

    # ---------- 亮度换算 ----------
    def encode(self, rgb: tuple[int, int, int]) -> tuple[int, int, int]:
        """感知颜色 (0..255，屏幕上看到的样子) -> 发给手环的 8-bit 值 (4 的倍数)。"""
        span = 252 - self.dead
        out = []
        for c, w in zip(rgb, self.wb):
            if c < 6:
                out.append(0)
                continue
            lin = (min(255, c) / 255.0) ** self.gamma * w
            out.append(min(252, self.dead + q4(lin * span)))
        if max(out) == 0 and max(rgb) > 0:  # 整体极暗时保住一点可见的底光
            i = max(range(3), key=lambda k: rgb[k])
            out[i] = self.dead
        return out[0], out[1], out[2]

    def band_to_light(self, band: tuple[int, int, int]) -> tuple[float, float, float]:
        """手环 8-bit 值 -> 手环实际发出的线性光 (0..1，已去掉白平衡)。"""
        span = 252 - self.dead + 2
        out = []
        for v, w in zip(band, self.wb):
            if v < self.dead:
                out.append(0.0)
            else:
                out.append(min(1.0, (v - self.dead + 2) / span / max(0.05, w)))
        return out[0], out[1], out[2]

    def light_to_display(self, light: tuple[float, float, float]) -> tuple[int, int, int]:
        """线性光 -> 屏幕显示值 (屏幕自带伽马，显示出来的明暗感 ≈ 手环)。"""
        inv = 1.0 / self.gamma
        return tuple(int(round(255 * (max(0.0, min(1.0, x)) ** inv))) for x in light)  # type: ignore[return-value]

    def gamma_from_half(self, half_value: int) -> float | None:
        """由「看起来正好一半亮」的手环值反推伽马。"""
        x = (half_value - self.dead + 2) / (252 - self.dead + 2)
        if not 0.0 < x < 1.0:
            return None
        return max(1.0, min(4.0, math.log(x) / math.log(0.5)))


class BandSimulator:
    """模拟 ESP32 发射循环 + 手环包络，回答「此刻手环看起来是什么颜色」。

    submit() 可在任意线程调用 (只往队列里追加)；advance()/display_rgb() 只在 UI 线程调用。
    """

    TX_MS = 50.0          # 每帧发射阻塞时长 (FRAME_PERIOD_US)
    BITS_MS = 46.08       # 位流时长：手环在这之后才收到完整帧
    KEEPALIVE_MS = 90.0   # 有颜色时的续帧间隔 (KEEP_ALIVE_MS)
    LOOP_MS = 2.0         # 两帧之间的最小间隔 (MIN_FRAME_INTERVAL_MS)
    SERIAL_MS = 2.0       # 串口 + 解析延迟
    STEP_S = 0.001

    def __init__(self, cal: BandCalibration) -> None:
        self.cal = cal
        self._inbox: deque[tuple[float, str, tuple]] = deque()
        self.reset()

    def reset(self) -> None:
        self._t: float | None = None
        self._tx_end = -1e9
        self._keep = False
        self._dirty = False
        self._cur: tuple = ((0, 0, 0), 0, 7, 2)
        self._off_burst = 0
        self._rx: deque[tuple] = deque()
        self._envs: deque[tuple] = deque(maxlen=48)
        self.frames_sent = 0

    # ---------- 输入：桌面端发出的串口指令 ----------
    def submit(self, kind: str, args: tuple = (), t: float | None = None) -> None:
        self._inbox.append((time.monotonic() if t is None else t, kind, args))

    # ---------- 推进模拟时钟 ----------
    def advance(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if self._t is None or now - self._t > 2.0:
            # 首次 / 长时间没刷新：从最早一条待处理指令开始模拟 (最多回溯 2 秒)
            start = now - self.STEP_S
            if self._inbox:
                start = min(start, max(self._inbox[0][0], now - 2.0) - self.STEP_S)
            self._t = start
            self._tx_end = min(self._tx_end, self._t)
        t = self._t
        tx_gap = self.LOOP_MS / 1000.0
        while t < now:
            t += self.STEP_S
            while self._rx and self._rx[0][0] <= t:
                self._receive(*self._rx.popleft())
            if t < self._tx_end + tx_gap:
                continue  # 固件正在阻塞发射，串口指令要等这一帧发完才被读取
            while self._inbox and self._inbox[0][0] + self.SERIAL_MS / 1000.0 <= t:
                self._apply(self._inbox.popleft(), t)
                if t < self._tx_end:  # FLASH 会在指令处理里直接发帧
                    break
            if t < self._tx_end:
                continue
            if self._off_burst > 0:
                self._start_tx(t, (0, 0, 0), 0, 0, 0)
                self._off_burst -= 1
            elif self._keep and (self._dirty or (t - self._tx_end) * 1000.0 >= self.KEEPALIVE_MS):
                self._start_tx(t, *self._cur)
                self._dirty = False
        self._t = now

    def _apply(self, item: tuple, t: float) -> None:
        _, kind, args = item
        if kind == "C":
            rgb, a, h, r = tuple(args[:3]), args[3], args[4], args[5]
            self._cur = (rgb, a, h, r)
            if max(rgb) < 4:
                self._keep = False
                self._off_burst = 1   # C 指令走 quiet 分支：补 1 帧黑
            else:
                self._keep = True
                self._off_burst = 0
                self._dirty = True
        elif kind in ("o", "off"):
            self._keep = False
            self._off_burst = 3
        elif kind == "sleep":
            self._keep = False
            self._off_burst = 5
        elif kind == "K":
            self._keep = False
            self._off_burst = 3       # 3 帧不发光黑帧
        elif kind == "FLASH":
            rgb, a, h, r = tuple(args[:3]), args[3], args[4], args[5]
            self._keep = False
            self._dirty = False
            self._off_burst = 0
            self._start_tx(t, rgb, a, h, r)

    def _start_tx(self, t: float, rgb: tuple, a: int, h: int, r: int) -> None:
        self._tx_end = t + self.TX_MS / 1000.0
        self._rx.append((t + self.BITS_MS / 1000.0, rgb, a, h, r))
        self.frames_sent += 1

    # ---------- 手环包络 ----------
    def _receive(self, t0: float, rgb: tuple, a: int, h: int, r: int) -> None:
        start = self._light_at(t0)
        target = self.cal.band_to_light(rgb)
        A = self.cal.attack_ms[a & 7] / 1000.0
        H = self.cal.hold_ms[h & 7] / 1000.0
        R = self.cal.release_ms[r & 7] / 1000.0
        self._envs.append((t0, start, target, A, H, R))

    def _light_at(self, t: float) -> tuple[float, float, float]:
        env = None
        for e in reversed(self._envs):
            if e[0] <= t:
                env = e
                break
        if env is None:
            return 0.0, 0.0, 0.0
        t0, start, target, A, H, R = env
        dt = t - t0
        if A > 0 and dt < A:
            k = dt / A
            return tuple(s + (g - s) * k for s, g in zip(start, target))  # type: ignore[return-value]
        dt -= A
        if dt < H:
            return target
        dt -= H
        if R > 0 and dt < R:
            k = 1.0 - dt / R
            return tuple(g * k for g in target)  # type: ignore[return-value]
        return 0.0, 0.0, 0.0

    # ---------- 输出 ----------
    def display_rgb(self, now: float | None = None) -> tuple[int, int, int]:
        now = time.monotonic() if now is None else now
        return self.cal.light_to_display(self._light_at(now - self.cal.extra_delay_ms / 1000.0))
