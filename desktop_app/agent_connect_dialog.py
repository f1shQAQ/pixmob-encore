"""「接入 Agent」弹窗：一键把手环审批灯接到 Claude Code / Codex / Antigravity。

实际读写配置文件的是 agents/integrations/install_hooks.py（自动备份、只动 PixMob 自己的条目），
这里只负责显示状态和按钮。
"""
from __future__ import annotations

import json
import locale
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QCheckBox, QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agents" / "integrations"))

import install_hooks as ih  # noqa: E402
from grok_guide_dialog import GrokGuideDialog  # noqa: E402
from local_bridge import load_desktop_config, save_lights_paused  # noqa: E402  (顺带把 agents/ 加进 sys.path)
from pixmob_cloud_client import esp_problem, light_scene, lights_paused, load_local_config, state_dir  # noqa: E402

# (标识, 显示名, 说明, 接入后还要做什么)
AGENTS = [
    ("claude", "Claude Code", "弹出权限确认时亮灯，批准或拒绝后显示结果。",
     "下一步：新开一个会话（命令行版重启 claude）。"),
    ("codex", "Codex", "请求批准时亮灯，批准或拒绝后显示结果。",
     "下一步：在 Codex 里运行 /hooks，信任 PixMob 的 hook，否则会被跳过。"),
    ("antigravity", "Antigravity",
     "注意：接入后 rm -rf、git push 等高风险命令一定会弹确认并亮灯，即使开了自动执行；其他命令照旧。",
     "下一步：重启 Antigravity。"),
]

STATES = {
    "installed": ("● 已接入", "#22c55e"),
    "stale": ("● 需要重新接入", "#fbbf24"),
    "missing": ("○ 未接入", "#8892b0"),
    "absent": ("○ 本机未检测到", "#575f7d"),
    "error": ("● 配置文件读取失败", "#ef4444"),
}


def agent_state(agent: str) -> tuple[str, str]:
    """返回 (STATES 的键, 错误说明)。"""
    try:
        state = ih.hook_state(agent)
    except (ih.InstallError, OSError, UnicodeDecodeError) as exc:
        return "error", str(exc)
    if state == "missing" and not ih.agent_detected(agent):
        return "absent", ""
    return state, ""


def run_light_test(hold_s: float = 4.0) -> tuple[bool, str]:
    """用和 agent 相同的 hook 程序走一遍「等待批准 → 批准」，返回 (是否成功, 说明)。"""
    if lights_paused(load_local_config()):
        return False, "提醒已暂停，先取消「暂停提醒」再测试。"
    if not light_scene("waiting")["enabled"]:
        return False, "「等你批准」的灯已在灯效设置里关闭，先打开它再测试。"
    ih.ensure_hook_runtime()
    log = state_dir() / "controller.log"
    offset = log.stat().st_size if log.is_file() else 0
    env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    base = {"agent": "desktop", "session": "test", "slot": "test"}

    def call(message: dict) -> None:
        subprocess.run(
            ih.hook_argv("generic"), input=json.dumps({**base, **message}).encode("utf-8"), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    call({"op": "start", "reason": "桌面控制台测试", "grace_s": 0, "ttl_s": 30})
    time.sleep(hold_s)
    call({"op": "resolve", "outcome": "approved"})
    time.sleep(2.0)

    raw = log.read_bytes() if log.is_file() else b""
    raw = raw[offset:] if len(raw) >= offset else raw  # 日志太大时会被截短重写
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode(locale.getpreferredencoding(False), errors="replace")
    failed = [line for line in text.splitlines() if "失败" in line]
    if failed:
        return False, failed[-1]
    if "等待灯亮起" not in text:
        return False, f"后台控制进程没有发灯，请查看 {log}"
    problem = esp_problem()
    if problem:
        return False, problem
    return True, "指令已发出：手环醒着会先亮「等你批准」、再亮「已批准」；睡着的话约 40 秒后只亮「已批准」。一直没亮就检查手环电池。"


class AgentConnectDialog(QDialog):
    _test_done = Signal(bool, str)

    def __init__(
        self,
        parent: QWidget,
        wrap_card: Callable,
        prepare_config: Callable[[], None],
        on_log: Callable[[str], None],
        open_lights: Callable[[], None],
        open_wireless: Callable[[], None],
        sleep_band: Callable[[], None],
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("接入 Agent")
        self.setMinimumWidth(600)
        self._prepare_config = prepare_config
        self._on_log = on_log
        self._sleep_band = sleep_band
        self._rows: dict[str, dict] = {}

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(10)
        title = QLabel("🤖 接入 Agent")
        title.setObjectName("TitleLabel")
        sub = QLabel("Agent 等你批准、任务做完时，手环自动亮灯。每个场景亮什么灯可以在「灯效设置」里改。"
                     "修改配置前会自动备份，你已有的其他 hook 不受影响。")
        sub.setObjectName("SubLabel")
        sub.setWordWrap(True)
        outer.addWidget(title)
        outer.addWidget(sub)

        for agent, name, desc, next_step in AGENTS:
            outer.addWidget(wrap_card(name, self._build_row(agent, desc, next_step)))

        self.grok_guide = GrokGuideDialog(self, wrap_card, ih.HERE.parent / "grok", open_wireless)
        grok_row = QHBoxLayout()
        lbl_grok = QLabel("在云端运行，不能一键接入：把一段提示词发给它，让它自己安装。必须先配好巴法云。")
        lbl_grok.setWordWrap(True)
        self.btn_grok = QPushButton("接入指南")
        self.btn_grok.setAutoDefault(False)
        self.btn_grok.clicked.connect(self._open_grok_guide)
        grok_row.addWidget(lbl_grok, 1)
        grok_row.addWidget(self.btn_grok)
        outer.addWidget(wrap_card("Grok Bot", grok_row))

        self.lbl_link = QLabel()
        self.lbl_link.setWordWrap(True)
        self.lbl_link.setStyleSheet("color: #fbbf24;")
        outer.addWidget(self.lbl_link)
        self.lbl_problem = QLabel()
        self.lbl_problem.setWordWrap(True)
        self.lbl_problem.setStyleSheet("color: #f87171; font-weight: 600;")
        outer.addWidget(self.lbl_problem)
        self.chk_pause = QCheckBox("暂停提醒（agent 的灯都不亮，手环休眠省电）")
        self.chk_pause.toggled.connect(self._on_pause)
        outer.addWidget(self.chk_pause)
        self.lbl_result = QLabel()
        self.lbl_result.setWordWrap(True)
        self.lbl_result.hide()
        outer.addWidget(self.lbl_result)

        self.btn_all = QPushButton("一键接入全部")
        self.btn_all.setObjectName("PrimaryBtn")
        self.btn_all.clicked.connect(self._connect_all)
        self.btn_test = QPushButton("测试手环灯")
        self.btn_test.setObjectName("TealBtn")
        self.btn_test.setToolTip("模拟一次审批：等待灯亮 4 秒，然后批准")
        self.btn_test.clicked.connect(self._start_test)
        btn_lights = QPushButton("🎨 灯效设置")
        btn_lights.setToolTip("修改每个场景亮什么灯")
        btn_lights.clicked.connect(open_lights)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.close)
        row = QHBoxLayout()
        for b, stretch in ((self.btn_all, 1), (self.btn_test, 1), (btn_lights, 1), (btn_close, 0)):
            b.setMinimumHeight(36)
            b.setAutoDefault(False)
            row.addWidget(b, stretch)
        outer.addLayout(row)
        self._test_done.connect(self._on_test_done)

    def _build_row(self, agent: str, desc: str, next_step: str) -> QVBoxLayout:
        lay = QVBoxLayout()
        lay.setSpacing(6)
        lbl_desc = QLabel(desc)
        lbl_desc.setWordWrap(True)
        lay.addWidget(lbl_desc)
        lbl_next = QLabel(next_step)
        lbl_next.setWordWrap(True)
        lbl_next.setStyleSheet("color: #7dd3fc;")
        lay.addWidget(lbl_next)
        bottom = QHBoxLayout()
        lbl_state = QLabel()
        lbl_state.setWordWrap(True)
        btn_on = QPushButton("一键接入")
        btn_on.clicked.connect(lambda: self._apply("install", [agent]))
        btn_off = QPushButton("断开")
        btn_off.setObjectName("DangerBtn")
        btn_off.clicked.connect(lambda: self._apply("uninstall", [agent]))
        bottom.addWidget(lbl_state, 1)
        for b in (btn_on, btn_off):
            b.setAutoDefault(False)
            bottom.addWidget(b, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(bottom)
        self._rows[agent] = {"state": "", "lbl": lbl_state, "next": lbl_next, "on": btn_on, "off": btn_off}
        return lay

    def refresh(self) -> None:
        for agent, row in self._rows.items():
            state, error = agent_state(agent)
            text, color = STATES[state]
            row["state"] = state
            row["lbl"].setText(f"{text}：{error}" if error else text)
            row["lbl"].setStyleSheet(f"color: {color}; font-weight: 600;")
            row["lbl"].setToolTip(str(ih.target_path(agent)))
            row["next"].setVisible(state == "installed")
            row["on"].setText("重新接入" if state == "stale" else "一键接入")
            row["on"].setVisible(state != "installed")
            row["on"].setEnabled(state in ("missing", "stale"))
            row["off"].setVisible(state in ("installed", "stale"))
        self.btn_all.setEnabled(bool(self._pending()))
        self.lbl_link.setText("还没有配置巴法云：需要保持本程序打开，并用 USB 连接 ESP32，手环才会亮。")
        self.lbl_link.setVisible(not load_desktop_config().get("bemfa_uid"))
        problem = esp_problem()
        self.lbl_problem.setText(f"⚠ {problem}")
        self.lbl_problem.setVisible(bool(problem))
        with QSignalBlocker(self.chk_pause):
            self.chk_pause.setChecked(lights_paused(load_desktop_config()))
        self.adjustSize()

    def adjustSize(self) -> None:
        """按当前宽度算出换行后需要的高度；Qt 自带的版本会低估自动换行的文字，导致内容被压扁。"""
        lay = self.layout()
        lay.invalidate()
        lay.activate()
        width = max(self.width(), self.minimumWidth())
        self.resize(width, max(lay.totalHeightForWidth(width), lay.totalMinimumSize().height()))

    def _open_grok_guide(self) -> None:
        self.grok_guide.refresh()
        self.grok_guide.lbl_result.clear()
        self.grok_guide.adjustSize()
        self.grok_guide.show()
        self.grok_guide.raise_()
        self.grok_guide.activateWindow()

    def _on_pause(self, paused: bool) -> None:
        try:
            save_lights_paused(paused)
        except OSError as exc:
            self._show_result(False, f"保存失败：{exc}")
            self.refresh()
            return
        if paused:
            self._sleep_band()
        self._on_log("[接入 Agent] " + ("已暂停提醒" if paused else "已恢复提醒，下次给 agent 发消息时自动唤醒手环"))

    def _pending(self) -> list[str]:
        return [a for a, row in self._rows.items() if row["state"] in ("missing", "stale")]

    def _connect_all(self) -> None:
        self._apply("install", self._pending())

    def _apply(self, action: str, agents: list[str]) -> None:
        names = {a: name for a, name, *_ in AGENTS}
        if action == "install":
            self._prepare_config()
        done, failed = [], []
        for agent in agents:
            try:
                message = ih.run(action, agent, False, False, "web")
                self._on_log(f"[接入 Agent] {message.splitlines()[0]}")
                done.append(names[agent])
            except (ih.InstallError, OSError, UnicodeDecodeError) as exc:
                self._on_log(f"[接入 Agent] {names[agent]} 未修改：{exc}")
                failed.append(f"{names[agent]} 未修改：{exc}")
        verb = "已接入" if action == "install" else "已断开"
        lines = ([f"{verb} {'、'.join(done)}。"] if done else []) + failed
        self._show_result(not failed, "\n".join(lines))
        self.refresh()

    def _show_result(self, ok: bool, text: str) -> None:
        self.lbl_result.setText(text)
        self.lbl_result.setStyleSheet(f"color: {'#7ee787' if ok else '#f87171'};")
        self.lbl_result.show()

    def _start_test(self) -> None:
        self._prepare_config()
        self.btn_test.setEnabled(False)
        self.btn_test.setText("测试中...")

        def worker() -> None:
            try:
                ok, text = run_light_test()
            except Exception as exc:
                ok, text = False, f"测试失败：{exc}"
            self._test_done.emit(ok, text)

        threading.Thread(target=worker, name="PixMobAgentTest", daemon=True).start()

    def _on_test_done(self, ok: bool, text: str) -> None:
        self.btn_test.setEnabled(True)
        self.btn_test.setText("测试手环灯")
        self._on_log(f"[接入 Agent] {text}")
        self._show_result(ok, text)
        self.refresh()
