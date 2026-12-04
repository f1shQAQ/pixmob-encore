"""Smoke test: compile the app and drive the engine in kaitak1030 mode with a synthetic kick track."""
import py_compile
import sys
from pathlib import Path

import numpy as np

APP = Path(__file__).resolve().parents[2] / "desktop_app"
for f in ("app.py", "audio_engine.py", "kaitak_show.py"):
    py_compile.compile(str(APP / f), doraise=True)
print("compile ok")

sys.path.insert(0, str(APP))
from audio_engine import MusicLightEngine  # noqa: E402
from kaitak_show import KaitakShow  # noqa: E402

show = KaitakShow()
assert show.available, "kaitak_1030.json missing"
eng = MusicLightEngine()
eng.theme = "kaitak1030"
eng.show = show
sr, blk = 48000, 1024
tt = np.arange(blk) / sr
fails = 0
for i, song in enumerate(show.songs):
    show.select(i)
    colors, rels = set(), set()
    for k in range(120):  # ~2.5 s of 120 BPM kicks
        on = (k % 23) < 3
        x = (0.6 * np.sin(2 * np.pi * 60 * tt) if on else 0.02 * np.sin(2 * np.pi * 440 * tt)).astype(np.float32)
        x += 0.01 * np.random.randn(blk).astype(np.float32)
        import time as _t
        _t.sleep(0.0)
        eng._last_beat_time -= 0.25  # simulate real-time spacing so beats can fire
        fr = eng.process(x, sr)
        if max(fr.rgb) > 40:
            r, g, b = fr.rgb
            colors.add("RGB"[int(np.argmax([r, g * 1.22, b * 1.18]))])
        rels.add(fr.release_code)
    seq, kind, _, _ = show.current()
    expect = "RGB"[int(np.argmax(seq[0]))]
    ok = expect in colors
    fails += not ok
    print(f"{song['n']:02d} {song['title'][:22]:22s} {kind:10s} main={expect} seen={''.join(sorted(colors))} rel={sorted(rels)} {'ok' if ok else 'MISMATCH'}")
print("status:", show.status_text())
print("FAILS", fails)
