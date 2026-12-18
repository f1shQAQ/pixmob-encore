"""「Grok Bot 接入指南」弹窗。

Grok Bot 在云端运行，没有 hook，也没有能自动修改的本机配置，只能把安装提示词发给它，让它自己装技能。
提示词取自 agents/grok/，复制时自动填好巴法云参数。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from local_bridge import load_desktop_config

FENCE = "````"
STEPS = [
    ("第 1 步 · 先配好巴法云",
     "Grok Bot 在云端运行，只能通过巴法云控制手环。ESP32 要通电并连上 Wi-Fi，也不能勾选「屏蔽公网无线指令」。"),
    ("第 2 步 · 把提示词发给 Grok",
     "点「复制安装提示词」，粘贴到 Grok Bot 的对话里发送。UID、Topic 和密钥会自动填好，Grok 会自己安装并依次测试。"),
    ("第 3 步 · 看手环验收",
     "手环应依次亮：青色呼吸 → 琥珀呼吸 → 绿色呼吸 → 紫色慢闪三下。如果 Grok 说「本环境不支持持续亮灯」，"
     "说明等待灯每次只能亮约 20 秒，其他灯不受影响。"),
    ("平时怎么用",
     "Grok 请你批准前、长任务做完时会自己亮灯。也可以让它盯着某件事，例如「盯着 @某账号，有新消息就用手环提醒我」。"
     "这些靠 Grok 自觉执行，偶尔会漏。"),
]
WARNING = ("安装提示词里有你的巴法云 UID 和密钥，拿到的人就能控制手环：只发给你自己的 Grok，不要公开或分享那段对话。"
           "想让 Grok 彻底失效，在巴法云设置里换一个新密钥并写入 ESP32。")


def _prompt(path: Path) -> str:
    """取出说明文件里四个反引号之间、要发给 Grok 的那一段。"""
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    start = text.index(f"{FENCE}markdown\n") + len(f"{FENCE}markdown\n")
    return text[start:text.index(f"\n{FENCE}", start)] + "\n"


def install_prompt(grok_dir: Path, cfg: dict[str, Any]) -> str:
    """填好用户参数的安装提示词。"""
    text = _prompt(grok_dir / "GROK_INSTALL_PROMPT_NOFILE.md")
    values = [
        ('"<你的巴法云私钥UID>"', cfg["bemfa_uid"]),
        ('"bemfa_topic": "pixmob002"', cfg["bemfa_topic"]),
        ('"<桌面控制台生成的32位HMAC密钥>"', cfg["hmac_secret"]),
    ]
    for old, value in values:
        if text.count(old) != 1:
            raise ValueError(f"安装提示词的格式变了，找不到 {old}")
        new = json.dumps(str(value), ensure_ascii=False)
        text = text.replace(old, f'"bemfa_topic": {new}' if "topic" in old else new)
    return text


def update_prompt(grok_dir: Path) -> str:
    """只更新脚本和技能说明，不含密钥。"""
    return _prompt(grok_dir / "GROK_UPDATE_PROMPT.md")


class GrokGuideDialog(QDialog):
    def __init__(self, parent: QWidget, wrap_card: Callable, grok_dir: Path, open_wireless: Callable[[], None]) -> None:
        super().__init__(parent)
        self.setWindowTitle("Grok Bot 接入指南")
        self.setMinimumWidth(600)
        self._grok_dir = grok_dir

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(10)
        title = QLabel("Grok Bot 接入指南")
        title.setObjectName("TitleLabel")
        outer.addWidget(title)
        for i, (head, body) in enumerate(STEPS):
            lay = QVBoxLayout()
            lbl = QLabel(body)
            lbl.setWordWrap(True)
            lay.addWidget(lbl)
            if i == 0:
                row = QHBoxLayout()
                self.lbl_cloud = QLabel()
                self.btn_wireless = QPushButton("打开巴法云设置")
                self.btn_wireless.clicked.connect(open_wireless)
                row.addWidget(self.lbl_cloud, 1)
                row.addWidget(self.btn_wireless)
                lay.addLayout(row)
            outer.addWidget(wrap_card(head, lay))
        warn = QLabel(WARNING)
        warn.setWordWrap(True)
        warn.setStyleSheet("color: #fbbf24;")
        outer.addWidget(warn)
        self.lbl_result = QLabel()
        self.lbl_result.setWordWrap(True)
        outer.addWidget(self.lbl_result)

        self.btn_install = QPushButton("复制安装提示词")
        self.btn_install.setObjectName("PrimaryBtn")
        self.btn_install.clicked.connect(self._copy_install)
        self.btn_update = QPushButton("复制更新提示词")
        self.btn_update.setToolTip("以前装过时用：只更新脚本和说明，不含密钥")
        self.btn_update.clicked.connect(self._copy_update)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.close)
        row = QHBoxLayout()
        for b, stretch in ((self.btn_install, 1), (self.btn_update, 1), (btn_close, 0)):
            b.setMinimumHeight(36)
            row.addWidget(b, stretch)
        outer.addLayout(row)
        for b in (self.btn_wireless, self.btn_install, self.btn_update, btn_close):
            b.setAutoDefault(False)

    def event(self, ev) -> bool:
        # 从巴法云设置窗口切回来时，自动刷新配置状态
        if ev.type() == ev.Type.WindowActivate:
            self.refresh()
        return super().event(ev)

    def adjustSize(self) -> None:
        lay = self.layout()
        lay.activate()
        width = max(self.width(), self.minimumWidth())
        self.resize(width, lay.totalHeightForWidth(width))

    def refresh(self) -> None:
        cfg = load_desktop_config()
        ready = all(cfg.get(k) for k in ("bemfa_uid", "bemfa_topic", "hmac_secret"))
        self.lbl_cloud.setText("● 巴法云已配置" if ready else "○ 还没有配置巴法云，配好后才能复制安装提示词")
        self.lbl_cloud.setStyleSheet(f"color: {'#22c55e' if ready else '#fbbf24'}; font-weight: 600;")
        self.btn_install.setEnabled(ready)

    def _copy(self, make: Callable[[], str], done: str) -> None:
        try:
            QGuiApplication.clipboard().setText(make())
        except (OSError, ValueError) as exc:
            self.lbl_result.setText(f"复制失败：{exc}")
            self.lbl_result.setStyleSheet("color: #f87171;")
            return
        self.lbl_result.setText(done)
        self.lbl_result.setStyleSheet("color: #7ee787;")

    def _copy_install(self) -> None:
        self._copy(lambda: install_prompt(self._grok_dir, load_desktop_config()),
                   "已复制安装提示词（含密钥），去 Grok Bot 的对话里粘贴发送。")

    def _copy_update(self) -> None:
        self._copy(lambda: update_prompt(self._grok_dir),
                   "已复制更新提示词，发到当初安装技能的那个 Grok 对话里。")
