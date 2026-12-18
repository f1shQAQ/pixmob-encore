"""
PixMob Wave2 Gen3 桌面音乐灯光控制台 (PySide6) · 有线音乐律动 + 巴法云无线配网 & Grok Bot 联动版
适用于 The Weeknd 香港启德站 Wave2 Gen3 (922.36 MHz / ESP32 + CC1101)
"""

from __future__ import annotations

import sys
import threading
import time

import numpy as np
from PySide6.QtCore import QObject, QRectF, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from agent_connect_dialog import AgentConnectDialog
from audio_capture import (
    IS_MACOS,
    AudioCaptureDevice,
    AudioCapturer,
    audio_backend_label,
    list_audio_devices,
)
from audio_engine import AnalysisFrame, MusicLightEngine, THEMES
from band_calibration_dialog import BandCalibrationDialog
from band_model import BandCalibration, BandSimulator
from kaitak_show import KaitakShow
from light_scene_dialog import LightSceneDialog
from local_bridge import (
    LocalControlHttpServer,
    LocalFxRunner,
    PixMobCloudClient,
    generate_hmac_secret,
    import_old_settings,
    load_desktop_config,
    note_external_fx,
    payload_pulse,
    payload_wake,
    save_desktop_config,
)
from pixmob_cloud_client import band_forget, esp_problem
from pixmob_serial import PixMobSerialController, list_serial_ports


# ======================== 跨线程信号桥 ========================
class UiBridge(QObject):
    frame_ready = Signal(object)
    log_received = Signal(str)
    serial_lost = Signal(str)
    netstatus_received = Signal(dict)
    audio_started = Signal(str, int, int)
    audio_error = Signal(str)
    cloud_test_finished = Signal(bool, str)
    cloud_wake_failed = Signal(str)
    sleep_finished = Signal(bool, str)
    local_cmd_received = Signal(str)


# ======================== 虚拟手环实时光晕预览 ========================
class WristbandPreviewWidget(QWidget):
    """仿 PixMob Wave2 白色外壳 + 内部双 RGB LED 实时发光效果。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(124)
        self.setMaximumHeight(146)
        self._rgb = (0, 0, 0)
        self._beat_glow = 0.0
        self._status_text = "待机中"

    def set_state(self, rgb: tuple[int, int, int], beat: bool, status_text: str) -> None:
        # rgb 是「手环看起来的样子」(屏幕显示值)。不再按检测到的鼓点额外放大光晕——
        # 手环只按收到的帧发光，预览多出来的鼓点闪动会让人以为手环也该那样闪
        if rgb == self._rgb and status_text == self._status_text:
            return
        self._rgb = rgb
        self._status_text = status_text
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w, h = self.width(), self.height()
        r, g, b = self._rgb
        intensity = max(r, g, b) / 255.0

        # 深色舞台背景
        p.fillRect(self.rect(), QColor("#0c0d14"))

        # 表带轮廓
        strap_h = 34
        strap_rect = QRectF(28, (h - strap_h) / 2, w - 56, strap_h)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#1e202c"))
        p.drawRoundedRect(strap_rect, 12, 12)

        # 手环主体白色/半透明哑光外壳
        body_w, body_h = min(240, w - 90), 74
        bx, by = (w - body_w) / 2, (h - body_h) / 2
        body_rect = QRectF(bx, by, body_w, body_h)

        # 外部环境光晕 (随音乐与鼓点呼吸)
        if intensity > 0.02:
            glow_radius = body_w * 0.62
            grad = QRadialGradient(w / 2, h / 2, glow_radius)
            alpha = int(210 * intensity)  # 和亮度成正比，暗就是暗
            grad.setColorAt(0.0, QColor(r, g, b, alpha))
            grad.setColorAt(0.55, QColor(r, g, b, int(alpha * 0.35)))
            grad.setColorAt(1.0, QColor(r, g, b, 0))
            p.setBrush(grad)
            p.drawEllipse(
                QRectF(
                    w / 2 - glow_radius,
                    h / 2 - glow_radius * 0.55,
                    glow_radius * 2,
                    glow_radius * 1.1,
                )
            )

        # 外壳底色
        shell_grad = QLinearGradient(bx, by, bx, by + body_h)
        shell_grad.setColorAt(0.0, QColor("#2c2f3f"))
        shell_grad.setColorAt(1.0, QColor("#1a1c27"))
        p.setBrush(shell_grad)
        p.setPen(QPen(QColor("#434863"), 1.5))
        p.drawRoundedRect(body_rect, 20, 20)

        # 透光面板叠加 LED 漫射光
        if intensity > 0.02:
            inner = body_rect.adjusted(5, 5, -5, -5)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(r, g, b, 235))  # 颜色值本身已含明暗，不再叠加固定底亮
            p.drawRoundedRect(inner, 16, 16)

        # 左右两颗贴片 RGB LED (对应真实 CEMENT V1.1r3 的 LED1 & LED2)
        for lx in (bx + body_w * 0.28, bx + body_w * 0.72):
            ly = h / 2
            led_r = 24
            if intensity > 0.02:
                lg = QRadialGradient(lx, ly, led_r)
                hot = int(90 * intensity)  # 灯珠中心高光也随亮度缩放
                lg.setColorAt(0.0, QColor(min(255, r + hot), min(255, g + hot), min(255, b + hot), 255))
                lg.setColorAt(0.45, QColor(r, g, b, 220))
                lg.setColorAt(1.0, QColor(r, g, b, 0))
                p.setBrush(lg)
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QRectF(lx - led_r, ly - led_r, led_r * 2, led_r * 2))
            else:
                p.setBrush(QColor("#232635"))
                p.setPen(QPen(QColor("#383d54"), 1))
                p.drawEllipse(QRectF(lx - 9, ly - 9, 18, 18))

        # 底部状态文字
        p.setPen(QColor("#9aa3c2"))
        p.setFont(QFont("PingFang SC" if IS_MACOS else "Microsoft YaHei UI", 10 if IS_MACOS else 9))
        p.drawText(QRectF(0, h - 22, w, 20), Qt.AlignmentFlag.AlignCenter, self._status_text)


# ======================== 24 段实时频谱均衡器 ========================
class SpectrumVisualizerWidget(QWidget):
    """实时 24 段频谱柱 + 鼓点指示。"""

    def __init__(self, num_bars: int = 24, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(105)
        self.setMaximumHeight(130)
        self._bars = [0.0] * num_bars
        self._accent = QColor("#ff1e42")
        self._rgb = (255, 30, 66)

    def update_bars(self, bars: list[float], rgb: tuple[int, int, int], accent_hex: str) -> None:
        self._bars = bars
        self._rgb = rgb
        self._accent = QColor(accent_hex)
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        p.fillRect(self.rect(), QColor("#0f111a"))

        # 网格线
        p.setPen(QPen(QColor("#1e2235"), 1))
        for frac in (0.25, 0.5, 0.75):
            y = int(h * frac)
            p.drawLine(8, y, w - 8, y)

        n = len(self._bars)
        if n == 0:
            return
        pad_x = 12
        gap = 4
        bar_w = max(4.0, (w - pad_x * 2 - gap * (n - 1)) / n)
        r, g, b = self._rgb
        use_live_color = max(r, g, b) > 25

        for i, val in enumerate(self._bars):
            bh = max(4.0, val * (h - 18))
            x = pad_x + i * (bar_w + gap)
            y = h - 8 - bh
            grad = QLinearGradient(x, y, x, h - 8)
            if use_live_color:
                grad.setColorAt(0.0, QColor(min(255, r + 50), min(255, g + 50), min(255, b + 50)))
                grad.setColorAt(1.0, QColor(r, g, b, 130))
            else:
                grad.setColorAt(0.0, self._accent)
                grad.setColorAt(1.0, QColor(self._accent.red(), self._accent.green(), self._accent.blue(), 90))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(grad)
            p.drawRoundedRect(QRectF(x, y, bar_w, bh), 3, 3)


# ======================== 单行省略号标签 ========================
class ElidedLabel(QLabel):
    """永远单行显示，空间不够时末尾显示 “…”，完整文字放在悬停提示里；不会撑宽布局，也不会换行重叠。"""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setToolTip(text)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(40)

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self.setToolTip(text)

    def minimumSizeHint(self):  # noqa: N802
        hint = super().minimumSizeHint()
        hint.setWidth(40)
        return hint

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setPen(self.palette().color(self.foregroundRole()))
        p.setFont(self.font())
        rect = self.contentsRect()
        elided = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, rect.width())
        p.drawText(rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), elided)


# ======================== 可点击的状态徽章按钮 ========================
class StatusButton(QPushButton):
    """外观像状态徽章的按钮：文字自动加上 🌐 前缀和 ▾ 提示可点击。"""

    def setText(self, text: str) -> None:  # noqa: N802 (Qt 命名)
        super().setText(f"🌐 {text}  ▾")


# ======================== 主窗口 ========================
class PixMobDesktopWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("PixMob Wave2 桌面音乐 & Grok 无线灯光控制台 · After Hours Edition (922.36 MHz)")
        self.resize(980, 770)
        self.setMinimumSize(900, 600)

        self.bridge = UiBridge()
        self.engine = MusicLightEngine(num_bars=24)
        self.kaitak = KaitakShow()
        self.engine.show = self.kaitak
        # 手环亮度校准 + 真实观感模拟：引擎按校准曲线发值，预览按固件时序和手环渐暗来演
        self.band_cal = BandCalibration.load()
        self.engine.cal = self.band_cal
        self.band_sim = BandSimulator(self.band_cal)
        self.serial = PixMobSerialController(
            on_log=self.bridge.log_received.emit,
            on_disconnect=self.bridge.serial_lost.emit,
            on_netstatus=self.bridge.netstatus_received.emit,
        )
        self.serial.on_command = self.band_sim.submit
        self._fw_flash: bool | None = None   # 固件是否支持 FLASH 单闪 (PONG 里带 FLASH=1)
        self._calibrating = False
        self._preview_status = ""
        self.capturer: AudioCapturer | None = None
        self.audio_devices: list[AudioCaptureDevice] = []

        self._config = load_desktop_config()
        if not self._config.get("hmac_secret"):
            # 首次启动自动生成高强度密钥填入界面，防止空密钥裸奔
            self._config["hmac_secret"] = generate_hmac_secret()
        self._current_hmac_secret: str = str(self._config.get("hmac_secret", "")).strip()
        self._esp_bemfa_online: bool = False
        self._shown_problem = ""  # 没插 USB 时正在显示的 ESP32 故障
        self._usb_fault = ""
        self._unlock_requested = False

        self._listening = False
        self._waking = False
        self._cloud_wake_stop: threading.Event | None = None  # 非空表示正在走巴法云唤醒
        self._pc_rainbow = False
        self._pc_rainbow_hue = 0.0
        self._wake_start = 0.0
        self._wake_duration = 40.0
        self._last_keepalive = 0.0
        self._last_sent_silent = True
        self._last_sent_rgb = (0, 0, 0)
        self._fps_limit = 16.0
        self._keep_awake_on_pause = True

        # 本机 HTTP 受控接口 (127.0.0.1:8765) 与特效播放器
        self._local_fx = LocalFxRunner()
        self._local_http = LocalControlHttpServer(
            get_secret=lambda: self._current_hmac_secret,
            on_command=self.bridge.local_cmd_received.emit,
            on_log=self.bridge.log_received.emit,
            port=int(self._config.get("local_api_port", 8765)),
        )

        self._build_ui()
        self._apply_dark_theme()
        self._connect_signals()
        self._load_config_into_inputs()

        self._refresh_ports()
        self._refresh_audio_devices()

        # 唤醒 / 同步彩虹 / 本地 AI 特效 / 无线状态轮询定时器
        self._wake_timer = QTimer(self)
        self._wake_timer.setInterval(65)
        self._wake_timer.timeout.connect(self._on_wake_tick)

        self._rainbow_timer = QTimer(self)
        self._rainbow_timer.setInterval(75)
        self._rainbow_timer.timeout.connect(self._on_pc_rainbow_tick)

        self._local_fx_timer = QTimer(self)
        self._local_fx_timer.setInterval(55)
        self._local_fx_timer.timeout.connect(self._on_local_fx_tick)

        self._net_poll_timer = QTimer(self)
        self._net_poll_timer.setInterval(4000)
        self._net_poll_timer.timeout.connect(self._poll_esp_netstatus)
        self._net_poll_timer.start()

        # 虚拟手环 60 Hz 刷新：音乐监听时显示模拟器算出的「手环此刻的样子」
        self._preview_timer = QTimer(self)
        self._preview_timer.setInterval(16)
        self._preview_timer.timeout.connect(self._on_preview_tick)
        self._preview_timer.start()

        if self._local_http.start():
            self._append_log(
                f"[本地API] 已启动线程安全受控接口 http://127.0.0.1:{self._local_http.port}/api/command (Bearer HMAC 保护)"
            )

    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("Root")
        self.setCentralWidget(root)
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(16, 12, 16, 12)
        root_layout.setSpacing(10)

        # ---- 顶部标题栏 (固定在顶部，不随内容滚动) ----
        # 第一行: 标题 + 状态徽章；第二行: 副标题。标题/副标题单行省略，永不换行重叠
        header_box = QVBoxLayout()
        header_box.setSpacing(4)
        header = QHBoxLayout()
        header.setSpacing(8)
        title_lbl = ElidedLabel("PIXMOB WAVE2 · 音乐律动 & Grok 无线控制台")
        title_lbl.setObjectName("TitleLabel")
        audio_mode_tag = "macOS CoreAudio" if IS_MACOS else "有线 WASAPI"
        sub_lbl = ElidedLabel(f"启德站 CEMENT V1.1r3 · 922.36 MHz · {audio_mode_tag} + 巴法云双通道")
        sub_lbl.setObjectName("SubLabel")
        header.addWidget(title_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        # 云端状态徽章本身就是按钮：显示无线/巴法云状态，点击弹出联动设置窗口
        self.btn_wireless = StatusButton()
        self.btn_wireless.setText("巴法云: 未连接")
        self.btn_wireless.setObjectName("WirelessBtn")
        self.btn_wireless.setToolTip("点击打开：巴法云 & Grok Bot 安全联动 · 配网 / HMAC 密钥 / 云端实测 / 公网屏蔽")
        self.btn_wireless.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cloud_badge = self.btn_wireless
        self.btn_agents = QPushButton("🤖 接入 Agent")
        self.btn_agents.setObjectName("WirelessBtn")
        self.btn_agents.setToolTip("接入 Claude Code / Codex / Antigravity / Grok Bot：等你批准时手环自动亮灯")
        self.btn_agents.setCursor(Qt.CursorShape.PointingHandCursor)
        self.esp_badge = QLabel("ESP32 未连接")
        self.esp_badge.setObjectName("Badge")
        self.bpm_badge = QLabel("BPM --")
        self.bpm_badge.setObjectName("Badge")
        self.beat_badge = QLabel("● BEAT")
        self.beat_badge.setObjectName("BeatOff")
        for w in (self.btn_agents, self.btn_wireless, self.esp_badge, self.bpm_badge, self.beat_badge):
            header.addWidget(w, 0, Qt.AlignmentFlag.AlignVCenter)
        header_box.addLayout(header)
        header_box.addWidget(sub_lbl)
        root_layout.addLayout(header_box)

        # ---- 主体内容放入滚动区：窗口变小时整体滚动，而不是把控件互相挤压 ----
        scroll = QScrollArea()
        scroll.setObjectName("MainScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        page = QWidget()
        page.setObjectName("Page")
        main_layout = QVBoxLayout(page)
        main_layout.setContentsMargins(0, 0, 4, 0)
        main_layout.setSpacing(12)
        scroll.setWidget(page)
        root_layout.addWidget(scroll, 1)

        # ---- 顶部视觉预览区 (手环模拟 + 24段频谱) ----
        vis_row = QHBoxLayout()
        vis_row.setSpacing(12)

        self.preview = WristbandPreviewWidget()
        self.spectrum = SpectrumVisualizerWidget(24)

        vis_left = self._wrap_card("虚拟手环实时光效", self.preview)
        vis_right = self._wrap_card(f"电脑音频实时频谱 ({audio_backend_label()})", self.spectrum)
        vis_row.addWidget(vis_left, 4)
        vis_row.addWidget(vis_right, 6)
        main_layout.addLayout(vis_row)

        # ---- 中部双列控制区 ----
        body_row = QHBoxLayout()
        body_row.setSpacing(12)

        # === 左列: 串口连接 + 唤醒 + 监听开关 + 手动测色 ===
        left_col = QVBoxLayout()
        left_col.setSpacing(10)

        # 1. ESP32 连接卡片
        conn_inner = QVBoxLayout()
        port_row = QHBoxLayout()
        self.port_combo = QComboBox()
        self.btn_refresh_port = QPushButton("刷新")
        self.btn_refresh_port.setFixedWidth(64)
        self.btn_connect = QPushButton("连接 ESP32")
        self.btn_connect.setObjectName("PrimaryBtn")
        self.btn_connect.setMinimumWidth(100)
        port_row.addWidget(self.port_combo, 1)
        port_row.addWidget(self.btn_refresh_port)
        port_row.addWidget(self.btn_connect)
        conn_inner.addLayout(port_row)

        # 音频设备行
        audio_row = QHBoxLayout()
        audio_lbl = QLabel("音频源:" if IS_MACOS else "监听声卡:")
        self.audio_combo = QComboBox()
        self.btn_refresh_audio = QPushButton("刷新")
        self.btn_refresh_audio.setFixedWidth(64)
        audio_row.addWidget(audio_lbl)
        audio_row.addWidget(self.audio_combo, 1)
        audio_row.addWidget(self.btn_refresh_audio)
        conn_inner.addLayout(audio_row)

        # 唤醒与监听主按钮行
        action_row = QHBoxLayout()
        self.btn_wake = QPushButton("一键唤醒手环 (40s)")
        self.btn_wake.setObjectName("WarnBtn")
        self.btn_listen = QPushButton("▶ 开始音乐监听")
        self.btn_listen.setObjectName("StartBtn")
        self.btn_listen.setMinimumHeight(40)
        self.btn_wake.setMinimumHeight(40)
        action_row.addWidget(self.btn_wake, 1)
        action_row.addWidget(self.btn_listen, 1)
        conn_inner.addLayout(action_row)

        # 唤醒进度条 (默认隐藏)
        wake_bar_row = QHBoxLayout()
        self.wake_progress = QProgressBar()
        self.wake_progress.setRange(0, 100)
        self.wake_progress.setValue(0)
        self.btn_wake_done = QPushButton("手环已亮！立即切入监听")
        self.btn_wake_done.setObjectName("PrimaryBtn")
        wake_bar_row.addWidget(self.wake_progress, 1)
        wake_bar_row.addWidget(self.btn_wake_done)
        self.wake_panel = QWidget()
        self.wake_panel.setLayout(wake_bar_row)
        self.wake_panel.setVisible(False)
        conn_inner.addWidget(self.wake_panel)

        left_col.addWidget(self._wrap_card_layout("设备连接与音乐监听", conn_inner))

        # 2. 手动颜色 & 省电控制卡片
        manual_inner = QVBoxLayout()
        color_grid = QGridLayout()
        color_grid.setSpacing(6)
        quick_colors = [
            ("猩红", (255, 0, 20), "#ff0014"),
            ("暖金", (255, 150, 0), "#ff9600"),
            ("翠绿", (0, 255, 80), "#00e650"),
            ("冰蓝", (0, 175, 255), "#00afff"),
            ("霓虹紫", (180, 0, 255), "#b400ff"),
            ("赛博青", (0, 255, 220), "#00e8cc"),
            ("柔白", (200, 200, 200), "#d0d4e0"),
            ("自定义色", None, "#3a3f58"),
        ]
        for idx, (label, rgb, hex_c) in enumerate(quick_colors):
            btn = QPushButton(label)
            text_c = "#0c0d14" if label in ("暖金", "翠绿", "赛博青", "柔白") else "#ffffff"
            btn.setStyleSheet(
                f"QPushButton {{ background: {hex_c}; color: {text_c}; font-weight: 600; "
                f"border-radius: 6px; padding: 6px 4px; border: none; }}"
                f"QPushButton:hover {{ opacity: 0.85; border: 1px solid #ffffff; }}"
            )
            if rgb is not None:
                btn.clicked.connect(lambda _=False, c=rgb: self._send_manual_color(c))
            else:
                btn.clicked.connect(self._pick_custom_color)
            color_grid.addWidget(btn, idx // 4, idx % 4)
        manual_inner.addLayout(color_grid)

        power_row = QHBoxLayout()
        self.btn_demo = QPushButton("彩虹演示")
        self.btn_demo.setToolTip("板载彩虹演示 (demo)")
        self.btn_off = QPushButton("立即关灯")
        self.btn_sleep = QPushButton("休眠省电")
        self.btn_sleep.setToolTip("停止保活，手环约 15 秒后休眠；下次给 agent 发消息时自动唤醒。没插 USB 时走巴法云")
        self.btn_sleep.setObjectName("DangerBtn")
        power_row.addWidget(self.btn_demo)
        power_row.addWidget(self.btn_off)
        power_row.addWidget(self.btn_sleep)
        manual_inner.addLayout(power_row)

        left_col.addWidget(self._wrap_card_layout("手动调色与省电控制 · MODE 0x00 流式", manual_inner))
        left_col.addStretch(1)
        body_row.addLayout(left_col, 5)

        # === 右列: 灯光主题 + 实时调参 ===
        right_col = QVBoxLayout()
        right_col.setSpacing(10)

        theme_inner = QGridLayout()
        theme_inner.setSpacing(6)
        self.theme_buttons: dict[str, QPushButton] = {}
        for idx, (key, info) in enumerate(THEMES.items()):
            btn = QPushButton(f"{info['title']}\n{info['subtitle']}")
            btn.setCheckable(True)
            btn.setMinimumHeight(46)
            btn.clicked.connect(lambda _=False, k=key: self._select_theme(k))
            self.theme_buttons[key] = btn
            theme_inner.addWidget(btn, idx // 2, idx % 2)
        right_col.addWidget(self._wrap_card_layout("灯光律动主题", theme_inner))

        # 启德 10/30 逐首灯光（仅在该主题下显示）
        kt_inner = QVBoxLayout()
        kt_inner.setSpacing(6)
        self.combo_kaitak = QComboBox()
        for s in self.kaitak.songs:
            mark = "" if s.get("captured", True) else "（推测）"
            self.combo_kaitak.addItem(f"{s['n']:02d}. {s['title']}{mark}")
        kt_row = QHBoxLayout()
        self.btn_kt_prev = QPushButton("◀ 上一首")
        self.btn_kt_restart = QPushButton("⟲ 从头")
        self.btn_kt_next = QPushButton("下一首 ▶")
        for b in (self.btn_kt_prev, self.btn_kt_restart, self.btn_kt_next):
            kt_row.addWidget(b)
        self.chk_kt_auto = QCheckBox("按现场时长自动切歌")
        self.chk_kt_auto.setToolTip("播放这场演出的录音时使用：按现场每首时长自动切到下一首")
        self.lbl_kt_status = QLabel(self.kaitak.status_text())
        self.lbl_kt_status.setWordWrap(True)
        kt_inner.addWidget(self.combo_kaitak)
        kt_inner.addLayout(kt_row)
        kt_inner.addWidget(self.chk_kt_auto)
        kt_inner.addWidget(self.lbl_kt_status)
        self.card_kaitak = self._wrap_card_layout("启德 10/30 · 逐首灯光", kt_inner)
        self.card_kaitak.setVisible(False)
        right_col.addWidget(self.card_kaitak)
        self.combo_kaitak.currentIndexChanged.connect(self._on_kaitak_song)
        self.btn_kt_prev.clicked.connect(lambda: self.combo_kaitak.setCurrentIndex(max(0, self.combo_kaitak.currentIndex() - 1)))
        self.btn_kt_next.clicked.connect(
            lambda: self.combo_kaitak.setCurrentIndex(min(self.combo_kaitak.count() - 1, self.combo_kaitak.currentIndex() + 1)))
        self.btn_kt_restart.clicked.connect(self.kaitak.restart_song)
        self.chk_kt_auto.toggled.connect(lambda on: setattr(self.kaitak, "auto_advance", on))

        # 实时参数滑块
        param_inner = QGridLayout()
        param_inner.setSpacing(7)

        self.lbl_sens = QLabel("1.00x")
        self.slider_sens = QSlider(Qt.Orientation.Horizontal)
        self.slider_sens.setRange(40, 250)
        self.slider_sens.setValue(100)
        param_inner.addWidget(QLabel("音频灵敏度"), 0, 0)
        param_inner.addWidget(self.slider_sens, 0, 1)
        param_inner.addWidget(self.lbl_sens, 0, 2)

        self.lbl_floor = QLabel("8%")
        self.slider_floor = QSlider(Qt.Orientation.Horizontal)
        self.slider_floor.setRange(0, 35)
        self.slider_floor.setValue(8)
        param_inner.addWidget(QLabel("氛围底亮"), 1, 0)
        param_inner.addWidget(self.slider_floor, 1, 1)
        param_inner.addWidget(self.lbl_floor, 1, 2)

        self.lbl_fps = QLabel("16 Hz")
        self.slider_fps = QSlider(Qt.Orientation.Horizontal)
        self.slider_fps.setRange(8, 19)
        self.slider_fps.setValue(16)
        param_inner.addWidget(QLabel("RF 刷新率"), 2, 0)
        param_inner.addWidget(self.slider_fps, 2, 1)
        param_inner.addWidget(self.lbl_fps, 2, 2)

        self.combo_smooth = QComboBox()
        self.combo_smooth.addItems(["极快爆闪 (强鼓点)", "标准律动 (推荐)", "柔和渐变 (抒情)"])
        self.combo_smooth.setCurrentIndex(1)
        param_inner.addWidget(QLabel("响应风格"), 3, 0)
        param_inner.addWidget(self.combo_smooth, 3, 1, 1, 2)

        self.chk_keep_awake = QCheckBox("暂停时保持手环不休眠 (切歌秒亮)")
        self.chk_keep_awake.setChecked(True)
        param_inner.addWidget(self.chk_keep_awake, 4, 0, 1, 3)

        self.btn_band_cal = QPushButton("🎚 手环校准 (亮度 / 闪烁对照)")
        self.btn_band_cal.setToolTip("对照真实手环调准亮度曲线和保持/渐暗时长，让虚拟手环预览 = 手环真实观感")
        self.btn_band_cal.clicked.connect(self._open_band_calibration)
        param_inner.addWidget(self.btn_band_cal, 5, 0, 1, 3)

        param_inner.setColumnStretch(1, 1)
        right_col.addWidget(self._wrap_card_layout("实时律动调校", param_inner))
        right_col.addStretch(1)
        body_row.addLayout(right_col, 5)
        main_layout.addLayout(body_row)
        main_layout.addStretch(1)

        # ---- 无线 / 巴法云 & Grok Bot 安全联动：改为按钮弹窗，不占主界面 ----
        self.wireless_dialog = self._build_wireless_dialog()
        self.agent_dialog = AgentConnectDialog(
            self, self._wrap_card_layout, self._prepare_agent_config, self.bridge.log_received.emit,
            self._open_light_dialog, self._open_wireless_dialog, self._on_sleep_clicked,
        )
        self.light_dialog = LightSceneDialog(self, WristbandPreviewWidget, self._try_light, self._append_log)

        # ---- 底部串口与状态日志 (固定在底部) ----
        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setFixedHeight(84)
        self.log_box.setPlaceholderText("设备状态、无线配网与 ESP32 日志会显示在这里...")
        root_layout.addWidget(self.log_box)

        # 下拉框不按最长条目撑宽 (设备名很长时会把整行挤爆)
        for combo in (self.port_combo, self.audio_combo, self.combo_kaitak, self.combo_smooth):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(8)
            combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        self._select_theme("afterhours")

    def _build_wireless_dialog(self) -> QDialog:
        """无线 / 巴法云 & Grok Bot 安全联动弹窗 (非模态，可边看主界面边配置)。"""
        dlg = QDialog(self)
        dlg.setObjectName("WirelessDialog")
        dlg.setWindowTitle("无线 / 巴法云 & Grok Bot 安全联动")
        dlg.setModal(False)
        dlg.setMinimumWidth(560)
        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(12)

        title = QLabel("🌐 无线 / 巴法云 & Grok Bot 安全联动")
        title.setObjectName("TitleLabel")
        sub = QLabel("HMAC-SHA256 验签 · 免重烧配网 · 本地受控接口 127.0.0.1")
        sub.setObjectName("SubLabel")
        sub.setWordWrap(True)
        outer.addWidget(title)
        outer.addWidget(sub)

        # 实时状态卡片
        status_inner = QVBoxLayout()
        status_inner.setSpacing(8)
        self.lbl_net_detail = QLabel("ESP32 无线待查询 · 本地受控 127.0.0.1:8765 已就绪")
        self.lbl_net_detail.setWordWrap(True)
        self.lbl_net_detail.setStyleSheet("color: #7ee787; font-size: 13px;")
        self.chk_publock = QCheckBox("屏蔽公网无线指令 (上台独占)")
        self.chk_publock.setStyleSheet("color: #fbbf24; font-weight: 600;")
        status_inner.addWidget(self.lbl_net_detail)
        status_inner.addWidget(self.chk_publock)
        self.btn_unlock = QPushButton("🔓 解除公网屏蔽")
        self.btn_unlock.setObjectName("WarnBtn")
        self.btn_unlock.setMinimumHeight(36)
        self.btn_unlock.setAutoDefault(False)
        self.btn_unlock.setToolTip("屏蔽期间 ESP32 会丢弃 agent 发来的所有灯光，手环不会亮")
        self.btn_unlock.clicked.connect(self._on_unlock_clicked)
        self.btn_unlock.hide()
        status_inner.addWidget(self.btn_unlock)
        outer.addWidget(self._wrap_card_layout("实时状态", status_inner))

        # 配网表单
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        self.edit_wifi_ssid = QLineEdit()
        self.edit_wifi_ssid.setPlaceholderText("2.4 GHz Wi-Fi 名称")

        self.edit_wifi_pass = QLineEdit()
        self.edit_wifi_pass.setPlaceholderText("Wi-Fi 密码")
        self.edit_wifi_pass.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)

        self.edit_bemfa_uid = QLineEdit()
        self.edit_bemfa_uid.setPlaceholderText("巴法云控制台私钥 UID")
        self.edit_bemfa_uid.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)

        self.edit_bemfa_topic = QLineEdit()
        self.edit_bemfa_topic.setPlaceholderText("如 pixmob002 (字母数字)")

        self.edit_hmac_secret = QLineEdit()
        self.edit_hmac_secret.setPlaceholderText("32 位随机密钥 (防他人伪造推送)")
        self.btn_gen_secret = QPushButton("🎲 随机生成")

        grid.addWidget(QLabel("Wi-Fi 名称"), 0, 0)
        grid.addWidget(self.edit_wifi_ssid, 0, 1, 1, 2)
        grid.addWidget(QLabel("Wi-Fi 密码"), 1, 0)
        grid.addWidget(self.edit_wifi_pass, 1, 1, 1, 2)
        grid.addWidget(QLabel("巴法云 UID"), 2, 0)
        grid.addWidget(self.edit_bemfa_uid, 2, 1, 1, 2)
        grid.addWidget(QLabel("Topic"), 3, 0)
        grid.addWidget(self.edit_bemfa_topic, 3, 1, 1, 2)
        grid.addWidget(QLabel("HMAC 密钥"), 4, 0)
        grid.addWidget(self.edit_hmac_secret, 4, 1)
        grid.addWidget(self.btn_gen_secret, 4, 2)
        grid.setColumnStretch(1, 1)
        outer.addWidget(self._wrap_card_layout("Wi-Fi 配网 & 云端密钥", grid))

        # 底部操作按钮
        self.btn_save_wireless = QPushButton("💾 保存并写入 ESP32")
        self.btn_save_wireless.setObjectName("PrimaryBtn")
        self.btn_save_wireless.setToolTip("保存到本机 ~/.pixmob_config.json，并在已连接时一键写入 ESP32 闪存")
        self.btn_cloud_test = QPushButton("⚡ 云端链路实测")
        self.btn_cloud_test.setObjectName("TealBtn")
        self.btn_cloud_test.setToolTip("通过巴法云推送 3 秒赛博青霓虹脉冲，验证整条无线链路")
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(dlg.close)
        for b in (self.btn_save_wireless, self.btn_cloud_test, btn_close):
            b.setMinimumHeight(36)
        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        action_row.addWidget(self.btn_save_wireless, 1)
        action_row.addWidget(self.btn_cloud_test, 1)
        action_row.addWidget(btn_close)
        outer.addLayout(action_row)
        return dlg

    def _open_wireless_dialog(self) -> None:
        self._show_centered(self.wireless_dialog)

    def _open_agent_dialog(self) -> None:
        self.agent_dialog.refresh()
        self._show_centered(self.agent_dialog)

    def _open_light_dialog(self) -> None:
        if not self.light_dialog.isVisible():
            self.light_dialog.load()
        self._show_centered(self.light_dialog)

    def _try_light(self, payload: str) -> str:
        """灯效设置里的「试灯」：有线优先，否则走巴法云；都没有就只看窗口里的虚拟手环。"""
        if self.serial.is_connected:
            self._play_local_fx(payload)
            return "已通过 USB 发给手环"
        cfg = load_desktop_config()
        if not cfg.get("bemfa_uid"):
            return "没有连接 ESP32，只在上方虚拟手环预览"

        def worker() -> None:
            try:
                PixMobCloudClient(
                    bemfa_uid=cfg["bemfa_uid"], bemfa_topic=cfg["bemfa_topic"], hmac_secret=cfg["hmac_secret"]
                ).send_command(payload, prefer="cloud")
            except Exception as exc:
                self.bridge.log_received.emit(f"[试灯] 巴法云推送失败: {exc}")

        threading.Thread(target=worker, name="PixMobTryLight", daemon=True).start()
        return "已通过巴法云发给手环"

    def _prepare_agent_config(self) -> None:
        """hook 从配置文件读密钥：首次启动自动生成的密钥可能还没存过，接入前补存。"""
        saved = load_desktop_config()
        if not saved.get("hmac_secret"):
            saved["hmac_secret"] = self._current_hmac_secret
            save_desktop_config(saved)

    def _show_centered(self, dlg: QDialog) -> None:
        if not dlg.isVisible():
            dlg.adjustSize()
            # 居中于主窗口
            geo = dlg.frameGeometry()
            geo.moveCenter(self.frameGeometry().center())
            dlg.move(geo.topLeft())
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _wrap_card(self, title: str, widget: QWidget) -> QFrame:
        lay = QVBoxLayout()
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(widget)
        return self._wrap_card_layout(title, lay)

    def _wrap_card_layout(self, title: str, inner_layout) -> QFrame:
        frame = QFrame()
        frame.setObjectName("Card")
        outer = QVBoxLayout(frame)
        outer.setContentsMargins(12, 9, 12, 9)
        outer.setSpacing(7)
        lbl = QLabel(title)
        lbl.setObjectName("CardTitle")
        lbl.setWordWrap(True)
        outer.addWidget(lbl)
        outer.addLayout(inner_layout)
        return frame

    def _apply_dark_theme(self) -> None:
        self.setStyleSheet(
            """
            QWidget {
                color: #e6eaf5;
                font-family: "PingFang SC", "SF Pro Text", "Microsoft YaHei UI", "Segoe UI", sans-serif;
                font-size: 13px;
            }
            /* 只给顶层容器上底色，卡片内的文字/勾选框保持透明，避免出现一块块深色底 */
            QMainWindow, QDialog, QMessageBox, #Root, #Page, #MainScroll, #MainScroll > QWidget {
                background-color: #0b0c12;
            }
            QLabel, QCheckBox {
                background: transparent;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 8px;
                margin: 2px 0;
            }
            QScrollBar::handle:vertical {
                background: #2a2f48;
                border-radius: 4px;
                min-height: 30px;
            }
            QScrollBar::handle:vertical:hover { background: #3a4166; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                height: 0;
                background: none;
            }
            QComboBox QAbstractItemView {
                background-color: #1b1e2e;
                border: 1px solid #2f3552;
                selection-background-color: #2d5bff;
                color: #e6eaf5;
            }
            QToolTip {
                background-color: #1c2033;
                color: #e6eaf5;
                border: 1px solid #2e3452;
                padding: 4px 6px;
            }
            #WirelessBtn {
                background-color: #0f2a3d;
                border: 1px solid #1d6fa5;
                color: #7dd3fc;
                padding: 5px 12px;
            }
            #WirelessBtn:hover { background-color: #153a55; border-color: #38bdf8; }
            #TitleLabel {
                font-size: 18px;
                font-weight: 700;
                color: #ffffff;
                letter-spacing: 0.5px;
            }
            #SubLabel {
                font-size: 12px;
                color: #8892b0;
            }
            #Card {
                background-color: #131521;
                border: 1px solid #23273d;
                border-radius: 12px;
            }
            #CardTitle {
                font-size: 12px;
                font-weight: 600;
                color: #9aa5ce;
            }
            #Badge {
                background: #1c2033;
                border: 1px solid #2e3452;
                border-radius: 8px;
                padding: 5px 10px;
                font-weight: 700;
                color: #cbd5f5;
            }
            #BeatOff {
                background: #1c2033;
                border: 1px solid #2e3452;
                border-radius: 8px;
                padding: 5px 10px;
                font-weight: 700;
                color: #565f82;
            }
            #BeatOn {
                background: #ff1e42;
                border: 1px solid #ff6b81;
                border-radius: 8px;
                padding: 5px 10px;
                font-weight: 700;
                color: #ffffff;
            }
            QComboBox, QLineEdit, QAbstractSpinBox {
                background-color: #1b1e2e;
                border: 1px solid #2f3552;
                border-radius: 7px;
                padding: 5px 8px;
                color: #e6eaf5;
            }
            QLineEdit:focus {
                border-color: #4d74ff;
            }
            QPushButton {
                background-color: #21253a;
                border: 1px solid #323856;
                border-radius: 8px;
                padding: 6px 12px;
                color: #e6eaf5;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: #2c314d;
                border-color: #4f5885;
            }
            QPushButton:disabled {
                background-color: #181a28;
                color: #575f7d;
                border-color: #23273d;
            }
            #PrimaryBtn {
                background-color: #2d5bff;
                border-color: #4d74ff;
                color: #ffffff;
            }
            #PrimaryBtn:hover { background-color: #3f6aff; }
            #TealBtn {
                background-color: #0f766e;
                border-color: #14b8a6;
                color: #ffffff;
            }
            #TealBtn:hover { background-color: #0d9488; }
            #StartBtn {
                background-color: #e5193d;
                border-color: #ff4769;
                color: #ffffff;
                font-size: 14px;
            }
            #StartBtn:hover { background-color: #ff274d; }
            #StopBtn {
                background-color: #15803d;
                border-color: #22c55e;
                color: #ffffff;
                font-size: 14px;
            }
            #WarnBtn {
                background-color: #b45309;
                border-color: #f59e0b;
                color: #ffffff;
            }
            #WarnBtn:hover { background-color: #d97706; }
            #DangerBtn {
                background-color: #3b1c26;
                border-color: #7f1d3a;
                color: #fda4af;
            }
            #DangerBtn:hover { background-color: #5c2234; }
            QPlainTextEdit {
                background-color: #0e1018;
                border: 1px solid #23273d;
                border-radius: 8px;
                color: #9aa5ce;
                font-family: "Menlo", "SF Mono", "Consolas", "Cascadia Mono", monospace;
                font-size: 11px;
            }
            QProgressBar {
                background-color: #1b1e2e;
                border: 1px solid #2f3552;
                border-radius: 6px;
                text-align: center;
                color: #ffffff;
            }
            QProgressBar::chunk {
                background-color: #f59e0b;
                border-radius: 5px;
            }
            """
        )

    def _connect_signals(self) -> None:
        self.btn_refresh_port.clicked.connect(self._refresh_ports)
        self.btn_connect.clicked.connect(self._toggle_connect)
        self.btn_refresh_audio.clicked.connect(self._refresh_audio_devices)
        self.btn_wake.clicked.connect(self._start_wake)
        self.btn_wake_done.clicked.connect(self._finish_wake_and_listen)
        self.btn_listen.clicked.connect(self._toggle_listening)
        self.btn_demo.clicked.connect(self._toggle_board_demo)
        self.btn_off.clicked.connect(self._send_off)
        self.btn_sleep.clicked.connect(self._on_sleep_clicked)

        self.slider_sens.valueChanged.connect(self._on_params_changed)
        self.slider_floor.valueChanged.connect(self._on_params_changed)
        self.slider_fps.valueChanged.connect(self._on_params_changed)
        self.combo_smooth.currentIndexChanged.connect(self._on_params_changed)
        self.chk_keep_awake.toggled.connect(self._on_params_changed)

        # 无线配网与云端测试信号
        self.btn_wireless.clicked.connect(self._open_wireless_dialog)
        self.btn_agents.clicked.connect(self._open_agent_dialog)
        self.btn_gen_secret.clicked.connect(self._on_generate_secret)
        self.btn_save_wireless.clicked.connect(self._on_save_and_flash_wireless)
        self.btn_cloud_test.clicked.connect(self._on_cloud_loop_test)
        self.chk_publock.toggled.connect(self._on_publock_toggled)
        self.edit_hmac_secret.textChanged.connect(self._on_secret_edited)

        self.bridge.frame_ready.connect(self._on_analysis_frame)
        self.bridge.log_received.connect(self._append_log)
        self.bridge.serial_lost.connect(self._on_serial_lost)
        self.bridge.netstatus_received.connect(self._on_esp_netstatus)
        self.bridge.audio_started.connect(self._on_audio_started)
        self.bridge.audio_error.connect(self._on_audio_error)
        self.bridge.cloud_test_finished.connect(self._on_cloud_test_done)
        self.bridge.cloud_wake_failed.connect(self._on_cloud_wake_failed)
        self.bridge.sleep_finished.connect(self._on_sleep_finished)
        self.bridge.local_cmd_received.connect(self._on_local_api_command)

    def _load_config_into_inputs(self) -> None:
        self.edit_wifi_ssid.setText(str(self._config.get("wifi_ssid", "")))
        self.edit_wifi_pass.setText(str(self._config.get("wifi_password", "")))
        self.edit_bemfa_uid.setText(str(self._config.get("bemfa_uid", "")))
        self.edit_bemfa_topic.setText(str(self._config.get("bemfa_topic", "pixmob002")))
        self.edit_hmac_secret.setText(str(self._config.get("hmac_secret", "")))

    # ======================== 无线配网、安全锁与云端闭环实测 ========================
    def _on_secret_edited(self, text: str) -> None:
        self._current_hmac_secret = text.strip()

    def _on_generate_secret(self) -> None:
        new_sec = generate_hmac_secret()
        self.edit_hmac_secret.setText(new_sec)
        self._append_log("[安全密钥] 已生成新的 32 位随机 HMAC-SHA256 密钥，请点击“保存并写入 ESP32”同步生效。")

    def _collect_wireless_config(self) -> dict[str, object]:
        return {
            "wifi_ssid": self.edit_wifi_ssid.text().strip(),
            "wifi_password": self.edit_wifi_pass.text(),
            "bemfa_uid": self.edit_bemfa_uid.text().strip(),
            "bemfa_topic": self.edit_bemfa_topic.text().strip() or "pixmob002",
            "hmac_secret": self.edit_hmac_secret.text().strip(),
            "local_api_port": int(self._config.get("local_api_port", 8765)),
        }

    def _on_save_and_flash_wireless(self) -> None:
        cfg = self._collect_wireless_config()
        topic = str(cfg["bemfa_topic"])
        if topic and not topic.replace("_", "").isalnum():
            QMessageBox.warning(
                self,
                "Topic 格式提示",
                "巴法云主题名 (Topic) 仅支持英文字母与数字（例如 pixmob002）。",
            )
            return

        self._config = cfg
        self._current_hmac_secret = str(cfg["hmac_secret"])
        saved_path = save_desktop_config(cfg)
        self._append_log(f"[本地配置] 已保存无线与密钥配置至 ~/{saved_path.name}")

        if not self.serial.is_connected:
            QMessageBox.information(
                self,
                "已保存本地配置",
                "配置已保存到本机 ~/.pixmob_config.json（MCP Server 与云端测试可直接使用）。\n\n"
                "如需把 Wi-Fi 和巴法云配置刷入 ESP32 闪存，请先插上 USB 点击“连接 ESP32”后再点一次本按钮。",
            )
            return

        ssid = str(cfg["wifi_ssid"])
        pwd = str(cfg["wifi_password"])
        uid = str(cfg["bemfa_uid"])
        sec = str(cfg["hmac_secret"])

        if ssid:
            self.serial.send_wifi_config(ssid, pwd)
        if uid and topic:
            self.serial.send_bemfa_config(uid, topic, sec)
        self._append_log("[ESP32配网] 已将 Wi-Fi、巴法云与 HMAC 密钥写入 ESP32 闪存，正在自动联网订阅...")

    def _on_publock_toggled(self, checked: bool) -> None:
        if self.serial.is_connected:
            self.serial.send_publock(checked)
        else:
            self._append_log(
                f"[安全开关] 本地预设{'屏蔽' if checked else '允许'}公网无线指令 (连接 ESP32 后可同步硬件开关)"
            )

    def _on_unlock_clicked(self) -> None:
        """解除后由 ESP32 回报的 LOCK=0 收起按钮，不提前显示成功。"""
        if not self.serial.is_connected:
            QMessageBox.information(
                self, "需要连接 ESP32",
                "屏蔽期间 ESP32 不接受云端指令，只能在它旁边解除：\n\n"
                "• 插上 USB，点「连接 ESP32」，再点一次这个按钮；\n"
                "• 或者长按板子上的 BOOT 键 3 秒。",
            )
            return
        self._unlock_requested = True
        self.serial.send_publock(False)
        self.serial.request_netstatus()
        self._append_log("[安全开关] 正在解除公网屏蔽...")

    def _poll_esp_netstatus(self) -> None:
        if self.serial.is_connected and not self._waking:
            self.serial.request_netstatus()
        elif not self.serial.is_connected:
            # 没插 USB：显示 agent 最近一次发灯时 ESP32 报告的故障
            problem = esp_problem()
            self.btn_unlock.setVisible("锁住" in problem)
            if problem != self._shown_problem:
                self._shown_problem = problem
                self.cloud_badge.setText("⚠ ESP32 有故障" if problem else "巴法云: 未连接")
                self.cloud_badge.setToolTip(problem)
                self.cloud_badge.setStyleSheet("color: #ef4444; border-color: #ef4444;" if problem else "")
                if problem:
                    self._append_log(f"[故障] {problem}")

    def _on_esp_netstatus(self, ns: dict[str, str]) -> None:
        wifi_ok = ns.get("WIFI") == "1"
        bemfa_ok = ns.get("BEMFA") == "1"
        lock_on = ns.get("LOCK") == "1"
        sec_on = ns.get("SEC") == "1"
        ntp_ok = ns.get("NTP") == "1"
        ip_str = ns.get("IP", "0.0.0.0")
        topic = ns.get("TOPIC", "-")
        self._esp_bemfa_online = bemfa_ok
        self._shown_problem = ""
        # 旧固件没有这几个字段，按正常处理
        fault = ""
        if ns.get("RADIO") == "0":
            fault = "找不到射频模块 CC1101：检查杜邦线和 3.3V 供电"
        elif ns.get("GDO") == "0":
            fault = "紫色数据线断开了：重新插紧 CC1101 的 GDO0 和 ESP32 的 D4"
        elif ns.get("BROWNOUT") == "1":
            fault = "上次重启是因为供电不足：换一根短一点的 USB 线或更好的电源"
        if fault != self._usb_fault:
            self._usb_fault = fault
            if fault:
                self._append_log(f"[故障] {fault}")
        self.cloud_badge.setToolTip(fault)

        with QSignalBlocker(self.chk_publock):
            self.chk_publock.setChecked(lock_on)
        self.btn_unlock.setVisible(lock_on)
        self.lbl_net_detail.setStyleSheet(f"color: {'#fbbf24' if lock_on else '#7ee787'}; font-size: 13px;")
        if self._unlock_requested and not lock_on:
            self._unlock_requested = False
            self._append_log("[安全开关] 已解除公网屏蔽，agent 的灯可以正常亮了")

        if ns.get("RADIO") == "0" or ns.get("GDO") == "0":
            self.cloud_badge.setText("⚠ 射频接线故障")
            self.cloud_badge.setStyleSheet("color: #ef4444; border-color: #ef4444;")
        elif lock_on:
            self.cloud_badge.setText("公网已屏蔽 (LOCK)")
            self.cloud_badge.setStyleSheet("color: #fbbf24; border-color: #f59e0b;")
        elif bemfa_ok:
            self.cloud_badge.setText("Wi-Fi ✓ · 巴法云在线 ✓")
            self.cloud_badge.setStyleSheet("color: #22c55e; border-color: #22c55e;")
        elif wifi_ok:
            self.cloud_badge.setText("Wi-Fi 已连 · 巴法云待连")
            self.cloud_badge.setStyleSheet("color: #38bdf8; border-color: #38bdf8;")
        else:
            self.cloud_badge.setText("巴法云: 未连接")
            self.cloud_badge.setStyleSheet("")

        w_txt = f"Wi-Fi 已连 ({ip_str})" if wifi_ok else "Wi-Fi 未连接"
        b_txt = f"巴法云在线 ✓ ({topic})" if bemfa_ok else "巴法云离线"
        s_txt = "HMAC 鉴权 ✓" if sec_on else "明文模式"
        n_txt = "NTP ✓" if ntp_ok else "单调防重放"
        l_txt = " | 🔒 已屏蔽公网" if lock_on else ""
        self.lbl_net_detail.setText(f"{w_txt} · {b_txt} · {s_txt}/{n_txt}{l_txt}")

    def _on_cloud_loop_test(self) -> None:
        cfg = self._collect_wireless_config()
        uid = str(cfg["bemfa_uid"])
        topic = str(cfg["bemfa_topic"])
        sec = str(cfg["hmac_secret"])
        if not uid or not topic:
            QMessageBox.warning(
                self,
                "缺少巴法云配置",
                "请先填写“巴法云 UID”和“Topic（如 pixmob002）”，并确保已写入 ESP32！",
            )
            return

        # 顺手自动保存本地配置，确保命令行与 MCP Server 立即可用
        self._config = cfg
        self._current_hmac_secret = sec
        save_desktop_config(cfg)

        self.btn_cloud_test.setEnabled(False)
        self.btn_cloud_test.setText("推送中...")
        self._append_log(f"[云端实测] 正在通过 HTTPS 向巴法云主题 '{topic}' 发送带 HMAC 签名的 3 秒赛博青霓虹脉冲...")

        def worker() -> None:
            try:
                client = PixMobCloudClient(bemfa_uid=uid, bemfa_topic=topic, hmac_secret=sec)
                client.send_command(payload_pulse("#00F5D4", duration_ms=3000, period_ms=750), prefer="cloud")
                msg = (
                    f"巴法云 HTTPS 推送成功 ✓ (主题={topic})！"
                    f"请观察手环是否亮起 3 秒赛博青呼吸脉冲；没亮就先点「一键唤醒手环」再试。"
                )
                self.bridge.cloud_test_finished.emit(True, msg)
            except Exception as exc:
                self.bridge.cloud_test_finished.emit(False, f"巴法云推送失败: {exc}")

        threading.Thread(target=worker, name="PixMobCloudTest", daemon=True).start()

    def _on_cloud_test_done(self, ok: bool, message: str) -> None:
        self.btn_cloud_test.setEnabled(True)
        self.btn_cloud_test.setText("⚡ 云端链路实测")
        self._append_log(f"[{'云端成功' if ok else '云端错误'}] {message}")
        if not ok:
            QMessageBox.warning(self, "云端链路测试失败", message)

    # ======================== 本机 HTTP 受控特效 (127.0.0.1:8765) ========================
    def _on_local_api_command(self, payload: str) -> None:
        if self.chk_publock.isChecked():
            self._append_log(f"[本地API] 当前勾选了屏蔽无线/外部指令，已忽略: {payload}")
            return
        if payload.startswith("wakedark"):  # 交给固件在后台唤醒，不打断正在播的音乐
            if not self.serial.send_raw(payload):
                self._append_log("[本地API] 没有连接 ESP32，无法唤醒手环")
            return
        self._play_local_fx(payload)

    def _play_local_fx(self, payload: str) -> None:
        try:
            kind = self._local_fx.start(payload)
        except Exception as exc:
            self._append_log(f"[本地API错误] {exc}")
            return

        if kind == "off":
            self._local_fx_timer.stop()
            self._send_off()
            self._append_log("[本地API] 执行立即关灯")
        elif kind == "sleep":
            self._local_fx_timer.stop()
            self._send_sleep()
            self._append_log("[本地API] 执行休眠省电")
        else:
            self._cancel_wake()
            self._stop_pc_rainbow()
            if not self._local_fx_timer.isActive():
                self._local_fx_timer.start()
            self._append_log(f"[本地API特效] 启动 {payload} (结束后自动恢复音乐监听)")

    def _on_local_fx_tick(self) -> None:
        alive, rgb, label = self._local_fx.sample()
        if not alive:
            self._local_fx_timer.stop()
            if self._listening:
                self._append_log("[本地API特效] 播放完成，无缝恢复电脑音乐律动！")
            else:
                self.preview.set_state((0, 0, 0), False, "AI 特效结束 (待机)")
                if self.serial.is_connected:
                    self.serial.send_off()
            return

        self._last_sent_rgb = rgb
        self.preview.set_state(rgb, False, label)
        if self.serial.is_connected:
            self.serial.send_rgb(rgb[0], rgb[1], rgb[2], 0, 2, 1, fps_limit=18.0, force=True)

    # ======================== 设备管理 ========================
    def _refresh_ports(self) -> None:
        current = self.port_combo.currentData()
        self.port_combo.clear()
        ports = list_serial_ports()
        if not ports:
            self.port_combo.addItem("未检测到 ESP32 串口", None)
        else:
            for dev, label in ports:
                self.port_combo.addItem(label, dev)
            if current:
                idx = self.port_combo.findData(current)
                if idx >= 0:
                    self.port_combo.setCurrentIndex(idx)

    def _refresh_audio_devices(self) -> None:
        self.audio_combo.clear()
        self.audio_devices = list_audio_devices()
        for dev in self.audio_devices:
            self.audio_combo.addItem(dev.name, dev.device_id)

    def _toggle_connect(self) -> None:
        if self.serial.is_connected:
            self._stop_listening()
            self._cancel_wake()
            self.serial.disconnect(send_sleep=False)
            self._esp_bemfa_online = False
            self.btn_connect.setText("连接 ESP32")
            self.btn_connect.setObjectName("PrimaryBtn")
            self.btn_connect.style().polish(self.btn_connect)
            self.esp_badge.setText("ESP32 未连接")
            self.esp_badge.setStyleSheet("")
            self.cloud_badge.setText("巴法云: 未连接")
            self.cloud_badge.setStyleSheet("")
            self._append_log("[串口] 已断开连接。")
            return

        port = self.port_combo.currentData()
        if not port:
            QMessageBox.warning(self, "未找到串口", "请先插上 ESP32 并点击“刷新”。\n注意关闭 Arduino IDE 的串口监视器！")
            return
        try:
            self.serial.connect(port)
            self.btn_connect.setText("断开连接")
            self.btn_connect.setObjectName("DangerBtn")
            self.btn_connect.style().polish(self.btn_connect)
            self.esp_badge.setText(f"{port} 等待握手...")
            self.esp_badge.setStyleSheet("color: #f59e0b; border-color: #f59e0b;")
        except Exception as exc:
            QMessageBox.critical(
                self,
                "打开串口失败",
                f"无法打开 {port}：\n{exc}\n\n请确认 Arduino IDE 的串口监视器已经关闭！",
            )

    def _on_serial_lost(self, reason: str) -> None:
        self._stop_listening()
        self._cancel_wake()
        self._esp_bemfa_online = False
        self.btn_connect.setText("连接 ESP32")
        self.btn_connect.setObjectName("PrimaryBtn")
        self.btn_connect.style().polish(self.btn_connect)

    # ======================== 唤醒流程 ========================
    def _start_wake(self) -> None:
        if not self.serial.is_connected:
            if not load_desktop_config().get("bemfa_uid"):
                QMessageBox.information(
                    self, "请先连接 ESP32",
                    "请先点击左上角“连接 ESP32”。\n\n配好巴法云以后，不插 USB 也能唤醒手环。",
                )
                return
            self._cloud_wake_stop = threading.Event()
        self._local_fx.active = False
        self._local_fx_timer.stop()
        self._stop_pc_rainbow()
        if self._listening:
            self._stop_listening()

        self._waking = True
        self._wake_start = time.monotonic()
        self.wake_progress.setValue(0)
        self.wake_panel.setVisible(True)
        self.btn_wake_done.setVisible(self._cloud_wake_stop is None)
        self.btn_wake.setEnabled(False)
        self._wake_timer.start()
        if self._cloud_wake_stop is not None:
            self._append_log("[唤醒] 没有连接 USB，正在通过巴法云唤醒手环（约 40 秒），请把手环放在 ESP32 旁边。")
            threading.Thread(
                target=self._cloud_wake_worker, args=(self._cloud_wake_stop,), name="PixMobCloudWake", daemon=True
            ).start()
            return
        self._append_log("[唤醒] 正在发送 40 秒实测有效的同步彩虹唤醒流，屏幕与手环完全同色；亮起即可点“立即切入监听”！")

    def _cloud_wake_worker(self, stop: threading.Event) -> None:
        try:
            cfg = load_desktop_config()
            client = PixMobCloudClient(
                bemfa_uid=cfg["bemfa_uid"], bemfa_topic=cfg["bemfa_topic"], hmac_secret=cfg["hmac_secret"]
            )
            note_external_fx(self._wake_duration)  # 唤醒期间 agent 的灯先让一让
            # 固件单条指令最长 20 秒，而深睡手环要约 35 秒才醒，所以连发两条
            client.send_command(payload_wake(20000), prefer="cloud")
            if not stop.wait(19.5):
                client.send_command(payload_wake(20000), prefer="cloud")
        except Exception as exc:
            if not stop.is_set():
                self.bridge.cloud_wake_failed.emit(str(exc))

    def _on_cloud_wake_failed(self, message: str) -> None:
        self._cancel_wake()
        self.preview.set_state((0, 0, 0), False, "唤醒失败")
        self._append_log(f"[唤醒] 巴法云推送失败: {message}")
        QMessageBox.warning(self, "唤醒失败", f"巴法云推送失败: {message}")

    def _on_wake_tick(self) -> None:
        elapsed = time.monotonic() - self._wake_start
        pct = min(100, int(elapsed / self._wake_duration * 100))
        self.wake_progress.setValue(pct)
        rgb = tuple(int(c * 252) // 4 * 4 for c in self._demo_rgb(elapsed))
        self._last_sent_rgb = rgb
        if self.serial.is_connected:
            self.serial.send_rgb(rgb[0], rgb[1], rgb[2], 0, 3, 2, fps_limit=15.0)
        cloud = self._cloud_wake_stop is not None
        self.preview.set_state(
            rgb,
            False,
            f"正在{'通过巴法云' if cloud else '同步'}唤醒手环... {int(elapsed)}s / {int(self._wake_duration)}s"
            + ("" if cloud else " (亮起即可点右侧切入)"),
        )
        if elapsed >= self._wake_duration and cloud:
            self._cancel_wake()
            self.preview.set_state((0, 0, 0), False, "唤醒完成")
            self._append_log("[唤醒] 唤醒结束。手环没亮彩虹光的话，检查 ESP32 有没有通电联网，手环离它近不近。")
        elif elapsed >= self._wake_duration:
            self._finish_wake_and_listen()

    def _demo_rgb(self, t: float) -> tuple[float, float, float]:
        import colorsys

        return colorsys.hsv_to_rgb((t * 0.16) % 1.0, 1.0, 1.0)

    def _cancel_wake(self) -> None:
        if self._waking:
            self._waking = False
            if self._cloud_wake_stop is not None:
                self._cloud_wake_stop.set()
                self._cloud_wake_stop = None
            self._wake_timer.stop()
            self.wake_panel.setVisible(False)
            self.btn_wake.setEnabled(True)

    def _finish_wake_and_listen(self) -> None:
        self._cancel_wake()
        if self.serial.is_connected:
            self.serial.send_off()
        self._append_log("[唤醒] 唤醒完成，自动启动电脑音乐实时监听！")
        if not self._listening:
            self._start_listening()

    def _stop_pc_rainbow(self) -> None:
        if self._pc_rainbow:
            self._pc_rainbow = False
            self._rainbow_timer.stop()
            self.btn_demo.setText("彩虹演示 (demo)")

    def _on_pc_rainbow_tick(self) -> None:
        import colorsys

        self._pc_rainbow_hue = (self._pc_rainbow_hue + 0.014) % 1.0
        rf, gf, bf = colorsys.hsv_to_rgb(self._pc_rainbow_hue, 1.0, 1.0)
        rgb = ((int(rf * 252) // 4) * 4, (int(gf * 220) // 4) * 4, (int(bf * 224) // 4) * 4)
        self._last_sent_rgb = rgb
        self.preview.set_state(rgb, False, f"同步彩虹演示 · RGB{rgb}")
        if self.serial.is_connected:
            self.serial.send_rgb(rgb[0], rgb[1], rgb[2], 0, 3, 2, fps_limit=15.0)

    # ======================== 音乐监听控制 ========================
    def _toggle_listening(self) -> None:
        if self._listening:
            self._stop_listening()
        else:
            self._start_listening()

    def _start_listening(self) -> None:
        self._cancel_wake()
        self._stop_pc_rainbow()
        self.engine.reset()
        dev_id = self.audio_combo.currentData()
        self.capturer = AudioCapturer(
            on_samples=self._on_audio_samples,
            on_error=self.bridge.audio_error.emit,
            on_started=self.bridge.audio_started.emit,
            device_id=dev_id,
        )
        self.capturer.start()
        self._listening = True
        self._last_keepalive = time.monotonic()
        self.btn_listen.setText("■ 停止音乐监听")
        self.btn_listen.setObjectName("StopBtn")
        self.btn_listen.style().polish(self.btn_listen)
        if not self.serial.is_connected:
            self._append_log("[提示] 当前未连接 ESP32，仅运行桌面实时频谱与虚拟手环预览。")

    def _stop_listening(self) -> None:
        if self.capturer:
            self.capturer.stop()
            self.capturer = None
        if self._listening:
            self._listening = False
            self.btn_listen.setText("▶ 开始音乐监听")
            self.btn_listen.setObjectName("StartBtn")
            self.btn_listen.style().polish(self.btn_listen)
            self.preview.set_state((0, 0, 0), False, "监听已停止")
            self.spectrum.update_bars([0.0] * 24, (0, 0, 0), THEMES[self.engine.theme]["accent"])
            self.beat_badge.setObjectName("BeatOff")
            self.beat_badge.style().polish(self.beat_badge)
            if self.serial.is_connected:
                self.serial.send_off()
            self._append_log("[音频] 已停止音乐监听并关闭手环灯光。")

    def _on_audio_started(self, dev_name: str, sr: int, ch: int) -> None:
        source_tag = "音频源" if IS_MACOS else "系统输出"
        self._append_log(f"[音频] 已锁定{source_tag}: {dev_name} ({sr} Hz, {ch} ch) —— 直接播放音乐即可！")

    def _on_audio_error(self, err: str) -> None:
        self._append_log(f"[音频错误] {err}")
        self._stop_listening()
        QMessageBox.warning(self, "音频监听异常", f"捕获系统音频失败：\n{err}")

    def _on_audio_samples(self, mono: np.ndarray, sample_rate: int) -> None:
        if not self._listening:
            return
        frame = self.engine.process(mono, sample_rate)

        # 如果本地 AI 特效正在高优先级播放，暂时让出串口与预览，演完后自动恢复
        if self._local_fx.active:
            self.bridge.frame_ready.emit(frame)
            return

        if self._calibrating:
            self.bridge.frame_ready.emit(frame)
            return

        # 不论是否连着 ESP32 都走同一套发送逻辑：没连时 send_* 只把指令交给预览模拟器，
        # 这样预览演的就是手环真正会收到的那串帧 (含限频丢帧)
        now = time.monotonic()
        if frame.is_silent:
            if not self._last_sent_silent:
                self.serial.send_rgb(0, 0, 0, 0, 0, 0, force=True)
                self._last_sent_rgb = (0, 0, 0)
                self._last_sent_silent = True
                self._last_keepalive = now
            elif self._keep_awake_on_pause and (now - self._last_keepalive >= 2.0):
                self.serial.send_keepalive()
                self._last_keepalive = now
        else:
            r, g, b = frame.band_rgb
            sent = self.serial.send_rgb(
                r,
                g,
                b,
                attack=0,
                hold=2,
                release=frame.release_code,
                fps_limit=self._fps_limit,
                force=frame.is_beat,
            )
            if sent:
                self._last_sent_rgb = (r, g, b)
                self._last_sent_silent = False
                self._last_keepalive = now

        self.bridge.frame_ready.emit(frame)

    def _on_analysis_frame(self, frame: AnalysisFrame) -> None:
        if not self._listening:
            return
        accent = THEMES[self.engine.theme]["accent"]
        self.spectrum.update_bars(frame.bars, frame.rgb, accent)
        # 虚拟手环由 _on_preview_tick 按模拟器绘制，这里只更新底部状态文字
        if frame.is_silent:
            self._preview_status = "静音待机 (等待电脑播放音乐 / Grok 无线触发...)"
        else:
            r, g, b = self._last_sent_rgb
            conn_tag = "已同步手环" if self.serial.is_connected else "仅预览(未连ESP32)"
            cal_tag = "" if self.band_cal.is_calibrated else " · 未校准"
            self._preview_status = f"{conn_tag} · 发送 RGB({r}, {g}, {b}){cal_tag}"

        if self.engine.theme == "kaitak1030" and self.kaitak.available:
            if self.combo_kaitak.currentIndex() != self.kaitak.index:  # 自动切歌后同步下拉框
                self.combo_kaitak.blockSignals(True)
                self.combo_kaitak.setCurrentIndex(self.kaitak.index)
                self.combo_kaitak.blockSignals(False)
            self.lbl_kt_status.setText(self.kaitak.status_text())

        self.bpm_badge.setText(f"BPM {frame.bpm:.0f}" if frame.bpm >= 50 else "BPM --")
        self.beat_badge.setObjectName("BeatOn" if frame.is_beat else "BeatOff")
        self.beat_badge.style().polish(self.beat_badge)

    def _on_preview_tick(self) -> None:
        """音乐监听时，虚拟手环显示模拟器算出的手环真实观感 (含发射延迟、丢帧、保持/渐暗、亮度曲线)。"""
        if not self._listening or self._local_fx.active or self._calibrating:
            return
        now = time.monotonic()
        self.band_sim.advance(now)
        self.preview.set_state(self.band_sim.display_rgb(now), False, self._preview_status)

    # ======================== 手环校准 ========================
    def _open_band_calibration(self) -> None:
        self._local_fx.active = False
        self._local_fx_timer.stop()
        self._stop_listening()
        self._cancel_wake()
        self._stop_pc_rainbow()
        if not self.serial.is_connected:
            self._append_log("[校准] 当前没连 ESP32：可以先看看流程，真正对照需要连上并唤醒手环。")
        self._calibrating = True
        try:
            dlg = BandCalibrationDialog(
                self,
                cal=self.band_cal,
                sim=self.band_sim,
                serial=self.serial,
                preview_cls=WristbandPreviewWidget,
                wrap_card=self._wrap_card_layout,
                has_flash=lambda: self._fw_flash,
                request_ping=lambda: self.serial.send_raw("PING"),
            )
            saved = dlg.exec() == QDialog.DialogCode.Accepted
        finally:
            self._calibrating = False
        self.preview.set_state((0, 0, 0), False, "校准结束 (待机)")
        if saved:
            self._append_log(
                f"[校准] 已保存：最低可见值 {self.band_cal.dead} · 伽马 {self.band_cal.gamma:.2f} · "
                f"hold2 {self.band_cal.hold_ms[2]:.0f}ms · 渐暗 0~3 档 "
                + "/".join(f"{v:.0f}" for v in self.band_cal.release_ms[:4]) + " ms")
        else:
            self._append_log("[校准] 已取消，沿用原来的设置。")

    # ======================== 主题、手动色与参数 ========================
    def _on_kaitak_song(self, index: int) -> None:
        self.kaitak.select(index)
        self.lbl_kt_status.setText(self.kaitak.status_text())

    def _select_theme(self, key: str) -> None:
        self.engine.theme = key
        if hasattr(self, "card_kaitak"):
            self.card_kaitak.setVisible(key == "kaitak1030")
            if key == "kaitak1030":
                self.kaitak.restart_song()
                if not self.kaitak.available:
                    self._append_log("启德 10/30：没找到 kaitak_1030/kaitak_1030.json，先运行 kaitak_1030/tools/generate_show.py")
        for k, btn in self.theme_buttons.items():
            active = k == key
            btn.setChecked(active)
            accent = THEMES[k]["accent"]
            if active:
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: #24192a; border: 2px solid {accent}; "
                    f"border-radius: 8px; color: #ffffff; font-weight: 700; }}"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton { background-color: #1b1e2e; border: 1px solid #2b304a; "
                    "border-radius: 8px; color: #a7b1d4; }"
                    "QPushButton:hover { border-color: #4f5885; color: #ffffff; }"
                )

    def _on_params_changed(self) -> None:
        sens = self.slider_sens.value() / 100.0
        floor = self.slider_floor.value() / 100.0
        fps = float(self.slider_fps.value())
        self.engine.sensitivity = sens
        self.engine.min_brightness = floor
        self.engine.smooth_mode = self.combo_smooth.currentIndex()
        self._fps_limit = fps
        self._keep_awake_on_pause = self.chk_keep_awake.isChecked()
        self.lbl_sens.setText(f"{sens:.2f}x")
        self.lbl_floor.setText(f"{int(floor * 100)}%")
        self.lbl_fps.setText(f"{int(fps)} Hz")

    def _send_manual_color(self, rgb: tuple[int, int, int]) -> None:
        self._local_fx.active = False
        self._local_fx_timer.stop()
        self._stop_listening()
        self._cancel_wake()
        self._stop_pc_rainbow()
        self.engine.custom_rgb = rgb
        self.preview.set_state(rgb, False, f"手动常亮 · RGB{rgb}")
        if self.serial.is_connected:
            self.serial.send_rgb(rgb[0], rgb[1], rgb[2], 0, 7, 2, force=True)
        else:
            self._append_log(f"[预览] 手动颜色 RGB{rgb} (未连接 ESP32)")

    def _pick_custom_color(self) -> None:
        init = QColor(*self.engine.custom_rgb)
        col = QColorDialog.getColor(init, self, "选择手环颜色")
        if col.isValid():
            rgb = (col.red(), col.green(), col.blue())
            self.engine.custom_rgb = rgb
            THEMES["custom"]["accent"] = col.name()
            self._select_theme("custom")
            if not self._listening:
                self._send_manual_color(rgb)

    def _toggle_board_demo(self) -> None:
        if self._pc_rainbow:
            self._stop_pc_rainbow()
            self.preview.set_state((0, 0, 0), False, "彩虹演示已停止")
            if self.serial.is_connected:
                self.serial.send_off()
            return
        self._local_fx.active = False
        self._local_fx_timer.stop()
        self._stop_listening()
        self._cancel_wake()
        self._pc_rainbow = True
        self.btn_demo.setText("■ 停止彩虹演示")
        self._rainbow_timer.start()
        self._append_log("[演示] 已开启桌面+手环同步彩虹演示。")

    def _send_off(self) -> None:
        self._local_fx.active = False
        self._local_fx_timer.stop()
        self._stop_listening()
        self._cancel_wake()
        self._stop_pc_rainbow()
        self.preview.set_state((0, 0, 0), False, "已关灯 (保留防休眠待机)")
        if self.serial.is_connected:
            self.serial.send_off()

    def _send_sleep(self) -> None:
        self._local_fx.active = False
        self._local_fx_timer.stop()
        self._stop_listening()
        self._cancel_wake()
        self._stop_pc_rainbow()
        self.preview.set_state((0, 0, 0), False, "已停止保活，手环约 15 秒后休眠省电")
        if self.serial.is_connected:
            self.serial.send_sleep()
            band_forget()

    def _on_sleep_clicked(self) -> None:
        """「休眠省电」：插着 USB 走串口，否则走巴法云；都没有就如实说没发出去。"""
        if self.serial.is_connected:
            self._send_sleep()
            return
        cfg = load_desktop_config()
        if not cfg.get("bemfa_uid"):
            self._append_log("[休眠] 没有连接 ESP32，也没有配置巴法云，指令没有发出去")
            return
        self._send_sleep()
        self.preview.set_state((0, 0, 0), False, "正在通过巴法云让手环休眠...")

        def worker() -> None:
            try:
                PixMobCloudClient(
                    bemfa_uid=cfg["bemfa_uid"], bemfa_topic=cfg["bemfa_topic"], hmac_secret=cfg["hmac_secret"]
                ).send_command("sleep", prefer="cloud")
                band_forget()
                self.bridge.sleep_finished.emit(True, "已通过巴法云发出休眠指令，手环约 15 秒后睡着")
            except Exception as exc:
                self.bridge.sleep_finished.emit(False, f"巴法云推送失败，手环没有休眠: {exc}")

        threading.Thread(target=worker, name="PixMobCloudSleep", daemon=True).start()

    def _on_sleep_finished(self, ok: bool, message: str) -> None:
        self.preview.set_state((0, 0, 0), False, "已休眠" if ok else "休眠失败")
        self._append_log(f"[休眠] {message}")

    def _append_log(self, text: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.log_box.appendPlainText(f"[{ts}] {text}")
        if "PONG PIXMOB" in text:
            self._fw_flash = "FLASH=1" in text
            ready = "READY=1" in text
            rmt = "RMT=1" in text
            tag = "ESP32+RMT 已就绪 ✓" if (ready and rmt) else ("ESP32 已就绪 ✓" if ready else "CC1101 未就绪!")
            self.esp_badge.setText(tag)
            self.esp_badge.setStyleSheet(
                "color: #22c55e; border-color: #22c55e;" if ready else "color: #ef4444; border-color: #ef4444;"
            )

    def closeEvent(self, event) -> None:
        self._net_poll_timer.stop()
        self._local_fx_timer.stop()
        self._local_http.stop()
        self._stop_listening()
        self._cancel_wake()
        self._stop_pc_rainbow()
        # 若 ESP32 已连巴法云在线，仅关灯保留防休眠以便脱离电脑后无线随时点亮；否则发 sleep 省电
        if self._esp_bemfa_online and self.serial.is_connected:
            self.serial.send_off()
            self.serial.disconnect(send_sleep=False)
        else:
            self.serial.disconnect(send_sleep=True)
        event.accept()


def main() -> None:
    import_old_settings()
    app = QApplication(sys.argv)
    win = PixMobDesktopWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
