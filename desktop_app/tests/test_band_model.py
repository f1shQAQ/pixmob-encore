"""手环模型自检：python3 desktop_app/tests/test_band_model.py

1. 亮度换算：感知值 -> 手环值 -> 线性光 -> 屏幕显示值，应基本还原
2. 新旧曲线对比：同样的暗部，旧版发给手环的值偏高多少
3. 模拟器时序：发射延迟、50 ms 内连发只剩最后一条、续帧、单闪渐暗
"""
import py_compile
import sys
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
for f in ("app.py", "audio_engine.py", "band_model.py", "band_calibration_dialog.py",
          "pixmob_serial.py", "kaitak_show.py"):
    py_compile.compile(str(APP / f), doraise=True)
print("compile ok")

from band_model import BandCalibration, BandSimulator  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    fails += not cond
    print(("  ok   " if cond else "  FAIL ") + msg)


cal = BandCalibration()

print("\n[1] 亮度换算往返 (红色通道，感知值 -> 手环 -> 屏幕)")
for p in (20, 40, 64, 90, 128, 180, 255):
    band = cal.encode((p, 0, 0))[0]
    disp = cal.light_to_display(cal.band_to_light((band, 0, 0)))[0]
    print(f"    感知 {p:3d} -> 手环 {band:3d} -> 屏幕 {disp:3d}")
    check(abs(disp - p) <= max(12, p * 0.12), f"感知 {p} 往返误差 {disp - p:+d}")

print("\n[2] 新旧曲线：同一感知亮度发给手环的值 (红色)")


def old_quantize(ch):  # 旧版 quantize_hw
    return 0 if ch <= 0 else min(252, ((16 + int(ch / 255 * 236)) // 4) * 4)


for pct in (8, 20, 35, 50, 75, 100):
    p = int(255 * pct / 100)
    old, new = old_quantize(p), cal.encode((p, 0, 0))[0]
    print(f"    感知 {pct:3d}%  旧版 {old:3d} ({old / 252:4.0%} 占空比)   新版 {new:3d} ({new / 252:4.0%})")
check(cal.encode((89, 0, 0))[0] < old_quantize(89) * 0.6, "爆闪暗拍 (35%) 新版明显更暗")
check(cal.encode((255, 0, 0))[0] == 252, "满亮仍是 252")
check(cal.encode((20, 0, 0))[0] >= cal.dead, "极暗也保住最低可见值")

print("\n[3] 模拟器时序")
T = 100.0


def run(sim, until):
    sim.advance(T + until)


# a) 延迟：t=0 发一条 C，手环约 48 ms 后才亮
sim = BandSimulator(cal)
sim.submit("C", (252, 0, 0, 0, 2, 1), t=T)
run(sim, 0.040)
d40 = sim.display_rgb(T + 0.040)[0]
run(sim, 0.060)
d60 = sim.display_rgb(T + 0.060)[0]
print(f"    40 ms 时 {d40}，60 ms 时 {d60}")
check(d40 == 0 and d60 > 200, "手环比发出指令晚约 48 ms 才亮 (预览同样延后)")

# b) 发射中连发：第一帧在发，期间两条只剩最后一条
sim = BandSimulator(cal)
sim.submit("C", (252, 0, 0, 0, 2, 1), t=T)          # 立即开始发 (红)
sim.submit("C", (0, 252, 0, 0, 2, 1), t=T + 0.010)   # 发射中到达 (绿) —— 会被覆盖
sim.submit("C", (0, 0, 252, 0, 2, 1), t=T + 0.020)   # 发射中到达 (蓝)
run(sim, 0.200)
greens = [sim.display_rgb(T + k / 1000)[1] for k in range(0, 200, 2)]
blue_after = sim.display_rgb(T + 0.110)[2]
print(f"    发出帧数 {sim.frames_sent}，期间绿色最大 {max(greens)}，110 ms 时蓝 {blue_after}")
check(max(greens) == 0, "发射中被覆盖的那条 (绿) 手环根本收不到")
check(blue_after > 200, "最后一条 (蓝) 在下一帧发出")

# c) 常亮续帧：发一次后固件每 ~90 ms 自动续帧
sim = BandSimulator(cal)
sim.submit("C", (252, 0, 0, 0, 2, 1), t=T)
run(sim, 1.0)
print(f"    1 秒内发出 {sim.frames_sent} 帧")
check(7 <= sim.frames_sent <= 9, "续帧：上一帧发完 (50 ms) 再等 90 ms，约每 140 ms 一帧")

# d) 单闪：只发一帧，按 hold/release 熄灭，之后不再发帧
sim = BandSimulator(cal)
sim.submit("FLASH", (252, 0, 0, 0, 2, 3), t=T)
run(sim, 1.5)
t_rx = T + 0.002 + 0.04608
h, r = cal.hold_ms[2] / 1000, cal.release_ms[3] / 1000
mid = sim.display_rgb(t_rx + h + r / 2)[0]
end = sim.display_rgb(t_rx + h + r + 0.02)[0]
print(f"    帧数 {sim.frames_sent}，渐暗一半时 {mid}，结束后 {end}")
check(sim.frames_sent == 1, "FLASH 只发 1 帧")
check(60 < mid < 230 and end == 0, "按 hold + release 自然熄灭")

# e) 校准文件存取
tmp = APP / "tests" / "_tmp_cal.json"
cal2 = BandCalibration(dead=24, gamma=2.4)
cal2.release_ms[1] = 90
cal2.save(tmp)
cal3 = BandCalibration.load(tmp)
tmp.unlink()
check(cal3.dead == 24 and abs(cal3.gamma - 2.4) < 1e-6 and cal3.release_ms[1] == 90, "校准文件保存/读取")
check(abs(cal.gamma_from_half(cal.encode((int(255 * 0.5), 0, 0))[0]) - cal.gamma) < 0.15, "一半亮度反推伽马")

print("\nFAILS", fails)
sys.exit(1 if fails else 0)
