"""「灯效设置」弹窗：每个 agent 场景亮不亮、什么颜色、怎么闪、闪多久，都可以自己改。

设置存进 ~/.pixmob_config.json 的 light_scenes，hook 和 MCP 每次发灯都会重新读取，保存后立即生效。
"""
from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from local_bridge import LocalFxRunner, load_desktop_config, save_light_settings
from pixmob_cloud_client import (
    BAND_IDLE_DEFAULT_S,
    BAND_IDLE_MAX_S,
    DONE_DEFAULT_MIN_TURN_S,
    HOLD_SCENES,
    LIGHT_EFFECTS,
    LIGHT_MAX_S,
    LIGHT_MIN_S,
    LIGHT_SCENES,
    LIGHT_SPEEDS,
    band_idle_s,
    light_payload,
    light_scene_settings,
)

GROUPS = [
    ("自动亮（接入 agent 后就有）", ("waiting", "escalated", "approved", "rejected", "expired", "done")),
    ("agent 主动发（需要另外挂 MCP）", ("info", "notable", "urgent")),
]
FIELDS = ("enabled", "effect", "color", "speed", "duration_s")
HOLD_TRY_S = 5.0  # 等待灯会一直亮，试灯时只亮几秒


class LightSceneDialog(QDialog):
    def __init__(
        self,
        parent: QWidget,
        preview_cls,
        try_light: Callable[[str], str],
        on_log: Callable[[str], None],
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("灯效设置")
        self.setMinimumWidth(680)
        self._try_light = try_light
        self._on_log = on_log
        self._rows: dict[str, dict[str, Any]] = {}
        self._fx = LocalFxRunner()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(10)
        title = QLabel("🎨 灯效设置")
        title.setObjectName("TitleLabel")
        outer.addWidget(title)
        self.preview = preview_cls()
        outer.addWidget(self.preview)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(0, 1)
        line = 0
        for group, keys in GROUPS:
            heads = (group, "颜色", "闪法", "快慢", "时长")
            for col, text in enumerate(heads):
                lbl = QLabel(text)
                lbl.setObjectName("CardTitle")
                grid.addWidget(lbl, line, col)
            line += 1
            for key in keys:
                self._add_row(grid, line, key)
                line += 1
        outer.addLayout(grid)

        done_row = QHBoxLayout()
        self.spin_done = QSpinBox()
        self.spin_done.setRange(1, 3600)
        self.spin_done.setSuffix(" 秒")
        self.spin_done.setFixedWidth(100)
        done_row.addWidget(QLabel("「任务做完了」只在一轮工作超过"))
        done_row.addWidget(self.spin_done)
        done_row.addWidget(QLabel("时才亮（设成 1 秒 = 每次做完都亮）"))
        done_row.addStretch(1)
        outer.addLayout(done_row)

        idle_row = QHBoxLayout()
        self.spin_idle = QSpinBox()
        self.spin_idle.setRange(1, BAND_IDLE_MAX_S // 60)
        self.spin_idle.setSuffix(" 分钟")
        self.spin_idle.setFixedWidth(100)
        self.spin_idle.setToolTip("睡着后再叫醒约 40 秒；给 agent 发消息时会自动提前叫醒")
        idle_row.addWidget(QLabel("agent 都做完后，手环保持清醒"))
        idle_row.addWidget(self.spin_idle)
        idle_row.addWidget(QLabel("再休眠（越短越省电）"))
        idle_row.addStretch(1)
        outer.addLayout(idle_row)

        self.lbl_status = QLabel()
        self.lbl_status.setObjectName("SubLabel")
        self.lbl_status.setWordWrap(True)
        outer.addWidget(self.lbl_status)

        btn_reset = QPushButton("恢复默认")
        btn_reset.clicked.connect(self._reset)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        self.btn_save = QPushButton("💾 保存")
        self.btn_save.setObjectName("PrimaryBtn")
        self.btn_save.clicked.connect(self._save)
        row = QHBoxLayout()
        row.addWidget(btn_reset)
        row.addStretch(1)
        row.addWidget(btn_cancel)
        row.addWidget(self.btn_save)
        for b in (btn_reset, btn_cancel, self.btn_save):
            b.setMinimumHeight(34)
            b.setAutoDefault(False)
        outer.addLayout(row)

        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._tick)
        self.load()

    def _add_row(self, grid: QGridLayout, line: int, key: str) -> None:
        enabled = QCheckBox(LIGHT_SCENES[key]["label"])
        if key == "escalated":
            enabled.setToolTip("关掉后不再变急促，继续保持「等你批准」的灯")
        color = QPushButton()
        color.setFixedWidth(84)
        color.clicked.connect(lambda: self._pick_color(key))
        effect = QComboBox()
        for value, text in LIGHT_EFFECTS.items():
            effect.addItem(text, value)
        speed = QComboBox()
        for value, text in LIGHT_SPEEDS.items():
            speed.addItem(text, value)
        row: dict[str, Any] = {"enabled": enabled, "color_btn": color, "color": "", "effect": effect, "speed": speed}
        if key in HOLD_SCENES:
            duration: QWidget = QLabel("亮到有结果")
        else:
            duration = QDoubleSpinBox()
            duration.setRange(LIGHT_MIN_S, LIGHT_MAX_S)
            duration.setSingleStep(0.5)
            duration.setDecimals(1)
            duration.setSuffix(" 秒")
            row["duration"] = duration
        duration.setMinimumWidth(84)
        btn_try = QPushButton("试灯")
        btn_try.clicked.connect(lambda: self._try(key))
        for b in (color, btn_try):
            b.setAutoDefault(False)
        row["try"] = btn_try
        for col, w in enumerate((enabled, color, effect, speed, duration, btn_try)):
            grid.addWidget(w, line, col)
        self._rows[key] = row
        enabled.toggled.connect(lambda _on: self._sync(key))
        effect.currentIndexChanged.connect(lambda _i: self._sync(key))

    def _sync(self, key: str) -> None:
        """关掉的场景变灰；常亮没有快慢。"""
        row = self._rows[key]
        on = row["enabled"].isChecked()
        for name in ("color_btn", "effect", "duration", "try"):
            if name in row:
                row[name].setEnabled(on)
        row["speed"].setEnabled(on and row["effect"].currentData() != "solid")

    def _set_color(self, key: str, hex6: str) -> None:
        row = self._rows[key]
        row["color"] = hex6
        dark_text = QColor(f"#{hex6}").lightnessF() > 0.45
        row["color_btn"].setText(f"#{hex6}")
        row["color_btn"].setStyleSheet(
            f"QPushButton:enabled {{ background-color: #{hex6}; color: {'#0b0c12' if dark_text else '#ffffff'}; }}"
        )

    def _pick_color(self, key: str) -> None:
        chosen = QColorDialog.getColor(QColor(f"#{self._rows[key]['color']}"), self, "选择颜色")
        if chosen.isValid():
            self._set_color(key, chosen.name()[1:].upper())
            self._try(key)

    def _show(self, key: str, s: dict[str, Any]) -> None:
        row = self._rows[key]
        row["enabled"].setChecked(s["enabled"])
        row["effect"].setCurrentIndex(row["effect"].findData(s["effect"]))
        row["speed"].setCurrentIndex(row["speed"].findData(s["speed"]))
        if "duration" in row:
            row["duration"].setValue(s["duration_s"])
        self._set_color(key, s["color"])
        self._sync(key)

    def settings(self, key: str) -> dict[str, Any]:
        row = self._rows[key]
        return {
            "enabled": row["enabled"].isChecked(),
            "effect": row["effect"].currentData(),
            "color": row["color"],
            "speed": row["speed"].currentData(),
            "duration_s": row["duration"].value() if "duration" in row else LIGHT_SCENES[key]["duration_s"],
        }

    def load(self) -> None:
        """从配置文件读出当前设置。"""
        cfg = load_desktop_config()
        for key in self._rows:
            self._show(key, light_scene_settings(key, cfg))
        try:
            done_min = int(float(cfg.get("done_min_turn_s", DONE_DEFAULT_MIN_TURN_S)))
        except (TypeError, ValueError):
            done_min = DONE_DEFAULT_MIN_TURN_S
        if done_min <= 0:  # 以前手动写 0 表示关闭完成灯
            self._rows["done"]["enabled"].setChecked(False)
            done_min = DONE_DEFAULT_MIN_TURN_S
        self.spin_done.setValue(done_min)
        self.spin_idle.setValue(max(1, round(band_idle_s(cfg) / 60)))
        self.lbl_status.setText("点「试灯」看效果，改完点「保存」才会生效。")

    def _reset(self) -> None:
        for key in self._rows:
            self._show(key, LIGHT_SCENES[key])
        self.spin_done.setValue(DONE_DEFAULT_MIN_TURN_S)
        self.spin_idle.setValue(BAND_IDLE_DEFAULT_S // 60)
        self.lbl_status.setText("已恢复成默认灯效，点「保存」生效。")

    def _save(self) -> None:
        # 只存改过的场景：没改的以后跟着程序的默认值走
        changed = {}
        for key in self._rows:
            s = self.settings(key)
            if any(s[f] != LIGHT_SCENES[key][f] for f in FIELDS):
                changed[key] = s
        try:
            save_light_settings(changed, self.spin_done.value(), self.spin_idle.value() * 60)
        except OSError as exc:
            self.lbl_status.setText(f"保存失败：{exc}")
            return
        self._on_log("[灯效设置] 已保存，下一次亮灯开始生效")
        self.accept()

    def _try(self, key: str) -> None:
        payload, _ = light_payload(key, self.settings(key))
        if key in HOLD_SCENES:
            ms = int(HOLD_TRY_S * 1000)
            payload = payload.replace(",20000", f",{ms}").replace(":20000:", f":{ms}:")
        self._fx.start(payload)
        self._timer.start()
        self.lbl_status.setText(f"正在试「{LIGHT_SCENES[key]['label']}」：{self._try_light(payload)}。")

    def _tick(self) -> None:
        active, rgb, _ = self._fx.sample()
        self.preview.set_state(rgb, False, "试灯中" if active else "待机中")
        if not active:
            self._timer.stop()

    def done(self, result: int) -> None:
        self._fx.active = False
        self._timer.stop()
        self.preview.set_state((0, 0, 0), False, "待机中")
        super().done(result)
