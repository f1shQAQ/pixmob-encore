"""「启德 10/30」灯光模式：按现场视频还原的逐首歌灯光表 (kaitak_1030/kaitak_1030.json)。

每首歌有一组调色板 + 一种效果；歌曲内部按现场时间分成若干段 (sections)，
从选中这首歌开始计时，到了下一段的时间点就换成那一段的颜色。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

# 打包后 (PyInstaller) 数据文件在 sys._MEIPASS 下；源码运行时在仓库根目录
_DATA_ROOT = Path(getattr(sys, "_MEIPASS", "")) if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
SHOW_FILE = _DATA_ROOT / "kaitak_1030" / "kaitak_1030.json"

EFFECT_NAMES = {
    "beat_cycle": "鼓点换色",
    "strobe": "重拍爆闪",
    "pulse": "鼓点脉冲",
    "breathe": "慢呼吸",
}


class KaitakShow:
    def __init__(self, path: Path = SHOW_FILE) -> None:
        self.path = path
        self.songs: list[dict] = []
        self.index = 0
        self.auto_advance = False
        self._song_t0 = time.monotonic()
        self.load()

    # ---------- 数据 ----------
    def load(self) -> bool:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.songs = []
            return False
        self.songs = [s for s in data.get("songs", []) if s.get("palette")]
        self.index = min(self.index, max(0, len(self.songs) - 1))
        return bool(self.songs)

    @property
    def available(self) -> bool:
        return bool(self.songs)

    @property
    def song(self) -> dict:
        return self.songs[self.index]

    # ---------- 切歌 ----------
    def select(self, index: int) -> None:
        if not self.songs:
            return
        self.index = max(0, min(index, len(self.songs) - 1))
        self._song_t0 = time.monotonic()

    def next(self) -> None:
        self.select(self.index + 1)

    def prev(self) -> None:
        self.select(self.index - 1)

    def restart_song(self) -> None:
        self._song_t0 = time.monotonic()

    def elapsed(self) -> float:
        return time.monotonic() - self._song_t0

    # ---------- 当前灯光 ----------
    def current(self) -> tuple[list[tuple[int, int, int]], str, int, int]:
        """-> (调色板 RGB 列表, 效果 kind, 段序号(从1起), 总段数)"""
        song = self.song
        el = self.elapsed()
        if self.auto_advance and el >= song.get("duration", 1e9) and self.index < len(self.songs) - 1:
            self.next()
            song, el = self.song, 0.0
        sections = song.get("sections") or []
        sec_idx = 0
        for i, sec in enumerate(sections):
            if el >= sec["offset"]:
                sec_idx = i
        if sections and sections[sec_idx].get("palette"):
            pal = sections[sec_idx]["palette"]
            kind = sections[sec_idx].get("effect") or song["effect"]["kind"]
        else:
            pal = song["palette"]
            kind = song["effect"]["kind"]
        # 按占比展开成循环序列：占比大的颜色在鼓点换色时出现得更多
        seq: list[tuple[int, int, int]] = []
        for p in pal:
            seq += [tuple(p["rgb"])] * max(1, round(p["share"] * 6))
        return seq or [(255, 0, 40)], kind, sec_idx + 1, max(1, len(sections))

    def status_text(self) -> str:
        if not self.songs:
            return "未找到 kaitak_1030.json"
        _, kind, sec, nsec = self.current()
        el = int(self.elapsed())
        dur = int(self.song.get("duration", 0))
        tag = "" if self.song.get("captured", True) else " · 无视频·推测"
        return (f"{self.song['n']:02d}. {self.song['title']} · {EFFECT_NAMES.get(kind, kind)}"
                f" · 第 {sec}/{nsec} 段 · {el // 60}:{el % 60:02d} / {dur // 60}:{dur % 60:02d}{tag}")
