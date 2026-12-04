"""「手环校准」向导：对照真实手环，调准亮度曲线和闪烁/渐暗时长。

① 亮度曲线：找「最低可见值」和「看起来正好一半亮」的值，算出死区和伽马。
② 闪烁与渐暗：手环和预览每 1.6 秒同时单闪一次 (新固件 FLASH 指令，只发 1 帧不续帧)，
   拖滑块直到预览亮多久、暗得多快和手环一样。
所有改动实时生效；「保存校准」写入 ~/.pixmob_calibration.json，「取消」还原。
"""
from __future__ import annotations

import time
from typing import Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from band_model import BandCalibration, BandSimulator, q4

TEST_COLORS = {
    "白": (1.0, 1.0, 1.0),
    "红": (1.0, 0.0, 0.0),
    "绿": (0.0, 1.0, 0.0),
    "蓝": (0.0, 0.0, 1.0),
}

# (说明, hold 档, release 档, 要调的参数)
TIMING_TESTS = [
    ("保持时长 · hold 2 档（音乐律动每一帧都用它）", 2, 0, ("hold_ms", 2)),
    ("渐暗 1 档 · 标准律动 / 爆闪的暗拍", 2, 1, ("release_ms", 1)),
    ("渐暗 2 档 · 标准律动的弱拍", 2, 2, ("release_ms", 2)),
    ("渐暗 3 档 · 柔和渐变 / 慢呼吸", 2, 3, ("release_ms", 3)),
]


class BandCalibrationDialog(QDialog):
    def __init__(
        self,
        parent: QWidget,
        cal: BandCalibration,
        sim: BandSimulator,
        serial,
        preview_cls,
        wrap_card: Callable,
        has_flash: Callable[[], bool | None],
        request_ping: Callable[[], None],
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("手环校准 · 让预览 = 手环真实观感")
        self.setMinimumWidth(600)
        self.cal = cal
        self.sim = sim
        self.serial = serial
        self._has_flash = has_flash
        self._request_ping = request_ping
        self._preview_cls = preview_cls
        self._snapshot = BandCalibration()
        self._snapshot.copy_from(cal)
        self._touched_brightness = False
        self._touched_timing = False
        self._mode = ""            # "", "dead", "half", "flash"
        self._half_phase = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(10)
        title = QLabel("🎚 手环校准")
        title.setObjectName("TitleLabel")
        sub = QLabel("把手环放在屏幕旁边对照着调。先确认手环已唤醒、ESP32 已连接；校准期间会暂停音乐监听。")
        sub.setObjectName("SubLabel")
        sub.setWordWrap(True)
        outer.addWidget(title)
        outer.addWidget(sub)
        self.lbl_conn = QLabel()
        self.lbl_conn.setWordWrap(True)
        outer.addWidget(self.lbl_conn)

        tabs = QTabWidget()
        tabs.addTab(self._build_brightness_tab(wrap_card), "① 亮度曲线")
        tabs.addTab(self._build_timing_tab(wrap_card), "② 闪烁与渐暗")
        tabs.currentChanged.connect(lambda _i: self._stop_tests())
        outer.addWidget(tabs, 1)

        btn_reset = QPushButton("恢复默认")
        btn_cancel = QPushButton("取消")
        btn_save = QPushButton("💾 保存校准")
        btn_save.setObjectName("PrimaryBtn")
        btn_reset.clicked.connect(self._on_reset)
        btn_cancel.clicked.connect(self.reject)
        btn_save.clicked.connect(self._on_save)
        row = QHBoxLayout()
        row.addWidget(btn_reset)
        row.addStretch(1)
        row.addWidget(btn_cancel)
        row.addWidget(btn_save)
        for b in (btn_reset, btn_cancel, btn_save):
            b.setMinimumHeight(34)
        outer.addLayout(row)

        self._half_timer = QTimer(self)
        self._half_timer.setInterval(1200)
        self._half_timer.timeout.connect(self._on_half_tick)
        self._flash_timer = QTimer(self)
        self._flash_timer.setInterval(1600)
        self._flash_timer.timeout.connect(self._fire_flash)
        self._preview_timer = QTimer(self)
        self._preview_timer.setInterval(16)
        self._preview_timer.timeout.connect(self._on_preview_tick)
        self._preview_timer.start()
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(1000)
        self._status_timer.timeout.connect(self._refresh_status)
        self._status_timer.start()

        self._load_from_cal()
        self._refresh_status()
        self._request_ping()

    # ======================== ① 亮度曲线 ========================
    def _build_brightness_tab(self, wrap_card: Callable) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(10)

        color_row = QHBoxLayout()
        color_row.addWidget(QLabel("测试颜色"))
        self.combo_color = QComboBox()
        self.combo_color.addItems(list(TEST_COLORS))
        self.combo_color.currentIndexChanged.connect(lambda _i: self._resend_static())
        color_row.addWidget(self.combo_color)
        color_row.addStretch(1)
        lay.addLayout(color_row)

        g1 = QGridLayout()
        tip1 = QLabel("点「点亮这一档」，手环会常亮在这个值。把滑块慢慢往左拖，"
                      "停在手环<b>刚好还能看出一点亮</b>的那一档。")
        tip1.setWordWrap(True)
        self.slider_dead = QSlider(Qt.Orientation.Horizontal)
        self.slider_dead.setRange(1, 20)          # ×4 → 4..80
        self.lbl_dead = QLabel()
        self.btn_dead = QPushButton("点亮这一档")
        self.btn_dead.setCheckable(True)
        g1.addWidget(tip1, 0, 0, 1, 3)
        g1.addWidget(self.slider_dead, 1, 0)
        g1.addWidget(self.lbl_dead, 1, 1)
        g1.addWidget(self.btn_dead, 1, 2)
        g1.setColumnStretch(0, 1)
        lay.addWidget(wrap_card("第 1 步 · 最低可见值（死区）", g1))

        g2 = QGridLayout()
        tip2 = QLabel("点「开始对比」，手环每 1.2 秒在<b>满亮</b>和<b>这一档</b>之间来回切。"
                      "调到暗的那一下看起来<b>正好是满亮的一半亮</b>。")
        tip2.setWordWrap(True)
        self.slider_half = QSlider(Qt.Orientation.Horizontal)
        self.slider_half.setRange(2, 62)          # ×4 → 8..248
        self.lbl_half = QLabel()
        self.btn_half = QPushButton("开始对比")
        self.btn_half.setCheckable(True)
        g2.addWidget(tip2, 0, 0, 1, 3)
        g2.addWidget(self.slider_half, 1, 0)
        g2.addWidget(self.lbl_half, 1, 1)
        g2.addWidget(self.btn_half, 1, 2)
        g2.setColumnStretch(0, 1)
        lay.addWidget(wrap_card("第 2 步 · 一半亮度（伽马）", g2))

        self.lbl_bright_result = QLabel()
        self.lbl_bright_result.setWordWrap(True)
        self.lbl_bright_result.setStyleSheet("color: #7ee787; font-weight: 600;")
        lay.addWidget(self.lbl_bright_result)
        lay.addStretch(1)

        self.slider_dead.valueChanged.connect(self._on_dead_changed)
        self.slider_half.valueChanged.connect(self._on_half_changed)
        self.btn_dead.toggled.connect(lambda on: self._set_mode("dead" if on else ""))
        self.btn_half.toggled.connect(lambda on: self._set_mode("half" if on else ""))
        return page

    def _color_value(self, v: int) -> tuple[int, int, int]:
        unit = TEST_COLORS[self.combo_color.currentText()]
        return tuple(q4(v * k) for k in unit)  # type: ignore[return-value]

    def _send_static(self, v: int) -> None:
        r, g, b = self._color_value(v)
        self.serial.send_rgb(r, g, b, 0, 7, 2, force=True)

    def _resend_static(self) -> None:
        if self._mode == "dead":
            self._send_static(self.slider_dead.value() * 4)
        elif self._mode == "half":
            self._on_half_tick(advance=False)

    def _on_dead_changed(self, _v: int) -> None:
        self.cal.dead = self.slider_dead.value() * 4
        self._touched_brightness = True
        if self.slider_half.value() * 4 <= self.cal.dead:
            self.slider_half.setValue(self.cal.dead // 4 + 1)
        self._recompute_gamma()
        if self._mode == "dead":
            self._send_static(self.cal.dead)

    def _on_half_changed(self, _v: int) -> None:
        self._touched_brightness = True
        self._recompute_gamma()
        if self._mode == "half":
            self._on_half_tick(advance=False)

    def _recompute_gamma(self) -> None:
        half = self.slider_half.value() * 4
        g = self.cal.gamma_from_half(half)
        if g is not None:
            self.cal.gamma = round(g, 2)
        self.lbl_dead.setText(f"{self.cal.dead:>3d}")
        self.lbl_half.setText(f"{half:>3d}")
        self.lbl_bright_result.setText(
            f"当前结果：最低可见值 {self.cal.dead} · 伽马 {self.cal.gamma:.2f}"
            f"（一般 LED 在 2.0~2.6 之间；旧版软件相当于伽马 1.0，所以暗部在手环上偏亮）")

    def _on_half_tick(self, advance: bool = True) -> None:
        if advance:
            self._half_phase = not self._half_phase
        self._send_static(252 if self._half_phase else self.slider_half.value() * 4)

    # ======================== ② 闪烁与渐暗 ========================
    def _build_timing_tab(self, wrap_card: Callable) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(10)

        self.lbl_fw = QLabel()
        self.lbl_fw.setWordWrap(True)
        btn_ping = QPushButton("重新检测固件")
        btn_ping.clicked.connect(self._request_ping)
        fw_row = QHBoxLayout()
        fw_row.addWidget(self.lbl_fw, 1)
        fw_row.addWidget(btn_ping)
        lay.addLayout(fw_row)

        g = QGridLayout()
        tip = QLabel("点「开始对照闪烁」后，手环和下面的预览每 1.6 秒同时单闪一下（预览已算上无线发射的延迟）。"
                     "拖滑块，直到预览<b>亮多久、暗下去多快</b>和手环一样。四档都对一遍。")
        tip.setWordWrap(True)
        self.combo_test = QComboBox()
        self.combo_test.addItems([t[0] for t in TIMING_TESTS])
        self.slider_ms = QSlider(Qt.Orientation.Horizontal)
        self.slider_ms.setRange(0, 200)           # ×10 ms
        self.lbl_ms = QLabel()
        self.btn_flash = QPushButton("开始对照闪烁")
        self.btn_flash.setCheckable(True)
        self.slider_delay = QSlider(Qt.Orientation.Horizontal)
        self.slider_delay.setRange(0, 30)         # ×10 ms
        self.lbl_delay = QLabel()
        g.addWidget(tip, 0, 0, 1, 3)
        g.addWidget(QLabel("测哪一档"), 1, 0)
        g.addWidget(self.combo_test, 1, 1, 1, 2)
        g.addWidget(QLabel("时长"), 2, 0)
        g.addWidget(self.slider_ms, 2, 1)
        g.addWidget(self.lbl_ms, 2, 2)
        g.addWidget(QLabel("额外延迟"), 3, 0)
        g.addWidget(self.slider_delay, 3, 1)
        g.addWidget(self.lbl_delay, 3, 2)
        g.addWidget(self.btn_flash, 4, 0, 1, 3)
        g.setColumnStretch(1, 1)
        lay.addWidget(wrap_card("对照单闪", g))

        self.preview = preview_widget = self._make_preview()
        lay.addWidget(wrap_card("预览（模拟手环）", self._wrap_widget(preview_widget)))
        lay.addStretch(1)

        self.combo_test.currentIndexChanged.connect(self._on_test_changed)
        self.slider_ms.valueChanged.connect(self._on_ms_changed)
        self.slider_delay.valueChanged.connect(self._on_delay_changed)
        self.btn_flash.toggled.connect(lambda on: self._set_mode("flash" if on else ""))
        return page

    def _make_preview(self) -> QWidget:
        w = self._preview_cls()  # 和主界面同款虚拟手环
        w.setMinimumHeight(124)
        return w

    @staticmethod
    def _wrap_widget(w: QWidget):
        lay = QVBoxLayout()
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(w)
        return lay

    def _current_test(self) -> tuple:
        return TIMING_TESTS[self.combo_test.currentIndex()]

    def _on_test_changed(self, _i: int) -> None:
        _, _, _, (name, idx) = self._current_test()
        self.slider_ms.blockSignals(True)
        self.slider_ms.setValue(int(round(getattr(self.cal, name)[idx] / 10)))
        self.slider_ms.blockSignals(False)
        self._update_timing_labels()
        if self._mode == "flash":
            self._fire_flash()

    def _on_ms_changed(self, v: int) -> None:
        _, _, _, (name, idx) = self._current_test()
        vals = list(getattr(self.cal, name))
        vals[idx] = float(v * 10)
        setattr(self.cal, name, vals)
        self._touched_timing = True
        self._update_timing_labels()

    def _on_delay_changed(self, v: int) -> None:
        self.cal.extra_delay_ms = float(v * 10)
        self._touched_timing = True
        self._update_timing_labels()

    def _update_timing_labels(self) -> None:
        _, _, _, (name, idx) = self._current_test()
        self.lbl_ms.setText(f"{int(getattr(self.cal, name)[idx]):>4d} ms")
        self.lbl_delay.setText(f"{int(self.cal.extra_delay_ms):>3d} ms")

    def _fire_flash(self) -> None:
        _, hold, rel, _ = self._current_test()
        self.serial.send_flash(252, 0, 0, 0, hold, rel)

    def _on_preview_tick(self) -> None:
        now = time.monotonic()
        self.sim.advance(now)
        if self._mode == "flash":
            label = "对照单闪中 · 和手环比一比"
        elif self._mode:
            label = "手环测试中（这一步只看手环）"
        else:
            label = "待机"
        self.preview.set_state(self.sim.display_rgb(now), False, label)

    # ======================== 公共 ========================
    def _set_mode(self, mode: str) -> None:
        # 三个测试互斥
        for btn, m in ((self.btn_dead, "dead"), (self.btn_half, "half"), (self.btn_flash, "flash")):
            if m != mode and btn.isChecked():
                btn.blockSignals(True)
                btn.setChecked(False)
                btn.blockSignals(False)
        self._half_timer.stop()
        self._flash_timer.stop()
        self._mode = mode
        self.btn_flash.setText("■ 停止" if mode == "flash" else "开始对照闪烁")
        self.btn_half.setText("■ 停止" if mode == "half" else "开始对比")
        self.btn_dead.setText("■ 关灯" if mode == "dead" else "点亮这一档")
        if mode == "dead":
            self._send_static(self.cal.dead)
        elif mode == "half":
            self._half_phase = True
            self._on_half_tick(advance=False)
            self._half_timer.start()
        elif mode == "flash":
            self.serial.send_off()
            QTimer.singleShot(400, self._fire_flash)
            self._flash_timer.start()
        else:
            self.serial.send_off()

    def _stop_tests(self) -> None:
        if self._mode:
            self._set_mode("")

    def _refresh_status(self) -> None:
        if self.serial.is_connected:
            self.lbl_conn.setText("✓ ESP32 已连接")
            self.lbl_conn.setStyleSheet("color: #22c55e;")
        else:
            self.lbl_conn.setText("⚠ 没连 ESP32：滑块和预览照样能动，但手环不会亮，没法对照。")
            self.lbl_conn.setStyleSheet("color: #fbbf24;")
        flash = self._has_flash()
        if flash:
            self.lbl_fw.setText("✓ 固件支持单次闪光 (FLASH)")
            self.lbl_fw.setStyleSheet("color: #22c55e;")
        elif flash is None:
            self.lbl_fw.setText("正在检测固件…")
            self.lbl_fw.setStyleSheet("color: #9aa3c2;")
        else:
            self.lbl_fw.setText("⚠ 当前固件不支持单次闪光：这一步需要先用 Arduino IDE 烧录新版 "
                                "pixmob_esp32.ino，重连后点「重新检测固件」。预览仍可演示。")
            self.lbl_fw.setStyleSheet("color: #fbbf24;")

    def _load_from_cal(self) -> None:
        for s in (self.slider_dead, self.slider_half, self.slider_delay):
            s.blockSignals(True)
        self.slider_dead.setValue(self.cal.dead // 4)
        # 由当前伽马反推「一半亮」的值，让滑块从现有设置出发
        half = self.cal.dead - 2 + (0.5 ** self.cal.gamma) * (252 - self.cal.dead + 2)
        self.slider_half.setValue(max(self.cal.dead // 4 + 1, int(round(half / 4))))
        self.slider_delay.setValue(int(round(self.cal.extra_delay_ms / 10)))
        for s in (self.slider_dead, self.slider_half, self.slider_delay):
            s.blockSignals(False)
        self.lbl_dead.setText(f"{self.cal.dead:>3d}")
        self.lbl_half.setText(f"{self.slider_half.value() * 4:>3d}")
        self.lbl_bright_result.setText(f"当前结果：最低可见值 {self.cal.dead} · 伽马 {self.cal.gamma:.2f}")
        self._on_test_changed(self.combo_test.currentIndex())

    def _on_reset(self) -> None:
        self.cal.reset_defaults()
        self._touched_brightness = self._touched_timing = False
        self._load_from_cal()

    def _on_save(self) -> None:
        if self._touched_brightness:
            self.cal.calibrated_brightness = True
        if self._touched_timing:
            self.cal.calibrated_timing = True
        self.cal.save()
        self.accept()

    def reject(self) -> None:
        self.cal.copy_from(self._snapshot)
        super().reject()

    def done(self, result: int) -> None:
        for t in (self._half_timer, self._flash_timer, self._preview_timer, self._status_timer):
            t.stop()
        if self._mode:
            self.serial.send_off()
        super().done(result)
