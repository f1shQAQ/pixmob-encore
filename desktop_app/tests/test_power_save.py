"""手环省电与回执自检：python3 desktop_app/tests/test_power_save.py（使用临时用户目录，不联网，不碰真实配置）"""
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

home = Path(tempfile.mkdtemp())
os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
for key in ("PIXMOB_CONFIG", "PIXMOB_STATE_DIR", "PIXMOB_LOCAL_URL", "BEMFA_UID", "BEMFA_TOPIC", "PIXMOB_SECRET",
            "PIXMOB_QUIET_HOURS"):
    os.environ.pop(key, None)
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as main_app  # noqa: E402
import local_bridge as lb  # noqa: E402
import pixmob_cloud_client as pc  # noqa: E402
import pixmob_hook as hook  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

fails = 0
DONE = pc.ALERT_LEVELS["done"]["payload"]


def check(cond, msg):
    global fails
    fails += not cond
    print(("  ok   " if cond else "  FAIL ") + msg)


def ack_msg(ts, fields="playing,L0,G1,R1,A1,B0,U9999", secret="s"):
    body = f"a1|{ts}|{fields}"
    return f"{body}|{pc.compute_hmac_hex16(secret, body)}"


print("[1] 回执")
a = pc.parse_ack(ack_msg(5), "s")
check(a and a["ts_ms"] == 5 and a["result"] == "playing" and a["awake"] and not a["locked"], "能解析带签名的回执")
check(pc.parse_ack(ack_msg(5, secret="x"), "s") is None, "签名不对的回执不认")
check(pc.parse_ack("v1|5|off|0000000000000000", "") is None, "普通指令不会被当成回执")


def problem(fields):
    return pc.esp_problem({**pc.parse_ack(ack_msg(1, fields), "s"), "missed": 0})


check("锁" in problem("locked,L1,G1,R1,A0,B0,U9"), "锁定会提示")
check("紫色" in problem("fault,L0,G0,R1,A0,B0,U9"), "紫线断开会提示")
check("CC1101" in problem("fault,L0,G1,R0,A0,B0,U9"), "射频模块失联会提示")
check("供电" in problem("playing,L0,G1,R1,A1,B1,U9"), "刚掉电重启会提示")
check(problem("playing,L0,G1,R1,A1,B1,U9999") == "" and problem("waking,L0,G1,R1,A0,B0,U9") == "", "正常时不提示")
check(pc.esp_problem({"missed": 3}) == "", "旧固件从没发过回执，不误报")


class FakeCloud:
    """模拟巴法云 + ESP32：收到指令后通过 TCP 推回回执。"""

    def __init__(self):
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.conns, self.sent, self.drop, self.fields = [], [], 0, "playing,L0,G1,R1,A1,B0,U9999"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            conn, _ = self.srv.accept()
            conn.recv(500)
            conn.sendall(b"cmd=1&res=1\r\n")
            self.conns.append(conn)

    def send(self, payload):
        ts = pc.next_monotonic_ts_ms()
        self.sent.append(payload)
        if self.drop:
            self.drop -= 1
        else:
            for c in self.conns:
                c.sendall(f"cmd=2&uid=u&topic=t&msg={ack_msg(ts, self.fields)}\r\n".encode())
        return {"ok": True, "ts_ms": ts}


def fresh():
    os.environ["PIXMOB_STATE_DIR"] = tempfile.mkdtemp()


def band():
    return json.loads((pc.state_dir() / "approvals.json").read_text(encoding="utf-8")).get("band", {})


cloud = FakeCloud()
listener = pc.AckListener("u", "t", "s", addr=cloud.srv.getsockname())
logs = []


def run_controller():
    logs.clear()
    cloud.sent.clear()
    pc.run_controller(cloud.send, idle_exit_s=0.3, tick_s=0.02, log=logs.append, listener=listener)


print("[2] 干活时叫醒，做完再睡")
spawned = []
hook._ensure_controller = lambda: spawned.append(1)


def event(name, session="a"):
    return hook.handle_claude_codex("claude", name, {"session_id": session})[1] + hook._keep_band_awake(
        "claude", name, {"session_id": session})


fresh()
lb.save_light_settings({}, 1, 180)
check("唤醒手环" in event("UserPromptSubmit") and spawned, "发消息时请求唤醒")
run_controller()
check(cloud.sent == ["wakedark:900"] and band()["lease_until"] > time.time() + 800, f"只发一条不发光的唤醒：{cloud.sent}")
check("唤醒" not in event("PostToolUse"), "刚唤醒过，工具调用不重复发")
with pc._approvals_txn() as st:
    st["band"]["lease_until"] = time.time() + 300
event("PostToolUse")
run_controller()
check(cloud.sent == ["wakedark:900"], "长任务会自动续期")
event("UserPromptSubmit", "b")
event("Stop", "a")
run_controller()
check(cloud.sent == [DONE], f"还有别的 agent 在干活时不休眠：{cloud.sent}")
pc.AlertGate({}).path.unlink()
event("Stop", "b")
run_controller()
check(cloud.sent == [DONE, "wakedark:180"], f"全部做完：先亮灯，再按设置的时间休眠：{cloud.sent}")
event("PostToolUse", "b")
run_controller()
check(cloud.sent == [], "做完以后迟到的工具事件不会再叫醒手环")
event("UserPromptSubmit", "b")
run_controller()
check(cloud.sent == ["wakedark:900"], "再发消息会重新唤醒")
pc.make_sender(dry_run=True)
pc.band_forget()
event("PostToolUse", "b")
run_controller()
check(cloud.sent == ["wakedark:900"], "手动休眠后，agent 继续干活会再叫醒")

print("[3] 没送到时")
fresh()
pc.turn_begin("claude", "x")
pc.notify_turn_done("claude", "x", min_turn_s=1)
run_controller()
check(cloud.sent == [DONE] and not pc.esp_problem(), f"有回执时只发一次：{cloud.sent}")
pc.turn_begin("claude", "x")
pc.AlertGate({}).path.unlink()
pc.notify_turn_done("claude", "x", min_turn_s=1)
cloud.drop = 1
run_controller()
check(cloud.sent == [DONE, DONE] and not pc.esp_problem(), "没等到回执会补发一次")
pc.AlertGate({}).path.unlink()
pc.notify_turn_done("claude", "x", min_turn_s=1)
cloud.drop = 2
run_controller()
check(cloud.sent == [DONE, DONE] and "没有回应" in pc.esp_problem() and any("故障" in x for x in logs), "一直没回执会记下故障")
pc.AlertGate({}).path.unlink()
pc.notify_turn_done("claude", "x", min_turn_s=1)
cloud.fields = "locked,L1,G1,R1,A0,B0,U9"
run_controller()
check(cloud.sent == [DONE] and "锁" in pc.esp_problem(), "被锁住时不重发，直接说明原因")
fresh()
pc.notify_turn_done("claude", "x", min_turn_s=1)
cloud.drop = 1
run_controller()
check(cloud.sent == [DONE], "旧固件没有回执，不会重复闪灯")

print("[4] 暂停提醒")
fresh()
lb.save_lights_paused(True)
check("唤醒" not in event("UserPromptSubmit"), "暂停后不唤醒手环")
check("排队" not in event("Stop"), "暂停后不亮完成灯")
check(pc.send_alert(lambda p: {}, "urgent")["sent"] is False, "agent 主动发的也不亮")
lb.save_lights_paused(False)
check("唤醒手环" in event("UserPromptSubmit"), "恢复后照常")

print("[5] 客户端")
sent = []
main_app.PixMobCloudClient.send_command = lambda self, payload, prefer="auto": sent.append((payload, prefer)) or {}
main_app.LocalControlHttpServer.start = lambda self: False
app = QApplication([])
win = main_app.PixMobDesktopWindow()


def spin(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


win.btn_sleep.click()
spin(0.2)
check(not sent and "没有发出去" in win.log_box.toPlainText(), "没连接也没配云端时，如实说没发出去")
lb.save_desktop_config({"bemfa_uid": "u", "bemfa_topic": "t", "hmac_secret": "s"})
win.btn_sleep.click()
spin(0.3)
check(sent == [("sleep", "cloud")], "没插 USB 时休眠走巴法云")
sent.clear()
win._open_agent_dialog()
win.agent_dialog.chk_pause.click()
spin(0.3)
check(lb.load_desktop_config()["agent_lights_paused"] is True and sent == [("sleep", "cloud")], "暂停提醒会保存，并让手环休眠")
win.agent_dialog.chk_pause.click()
check(lb.load_desktop_config()["agent_lights_paused"] is False, "可以恢复提醒")
win._open_light_dialog()
check(win.light_dialog.spin_idle.value() == 3, "灯效设置读出休眠时间")
win.light_dialog.spin_idle.setValue(5)
win.light_dialog.btn_save.click()
check(lb.load_desktop_config()["band_idle_sleep_s"] == 300, "休眠时间能保存")
pc.record_ack(pc.parse_ack(ack_msg(1, "fault,L0,G0,R1,A0,B0,U9"), "s"))
win._poll_esp_netstatus()
win.agent_dialog.refresh()
check("故障" in win.cloud_badge.text() and "紫色" in win.agent_dialog.lbl_problem.text(), "故障显示在界面上")
raw = []
win.serial.send_raw = lambda line: raw.append(line) or True
win._on_local_api_command("wakedark:900")
check(raw == ["wakedark:900"] and not win._local_fx.active, "USB 直连时把唤醒转给固件")
raw.clear()
real_connected = main_app.PixMobSerialController.is_connected
main_app.PixMobSerialController.is_connected = property(lambda self: True)
status = {"WIFI": "1", "BEMFA": "1", "SEC": "1", "NTP": "1", "TOPIC": "t"}
win._on_esp_netstatus({**status, "LOCK": "1"})
check(not win.btn_unlock.isHidden() and win.chk_publock.isChecked(), "被屏蔽时出现解除按钮")
win.btn_unlock.click()
check(raw == ["publock 0", "netstatus"] and not win.btn_unlock.isHidden(), "点按钮会解除，ESP32 确认前不显示成功")
win._on_esp_netstatus({**status, "LOCK": "0"})
check(win.btn_unlock.isHidden() and "已解除公网屏蔽" in win.log_box.toPlainText(), "ESP32 确认后按钮消失")
main_app.PixMobSerialController.is_connected = real_connected
boxes = []
main_app.QMessageBox.information = lambda *a: boxes.append(a[2])
win.btn_unlock.click()
check(boxes and "BOOT" in boxes[0], "没插 USB 时说明怎么解除")
if os.environ.get("PIXMOB_SHOTS"):
    app.processEvents()
    win.agent_dialog.grab().save(str(Path(os.environ["PIXMOB_SHOTS"]) / "pause.png"))
    win._open_light_dialog()
    app.processEvents()
    win.light_dialog.grab().save(str(Path(os.environ["PIXMOB_SHOTS"]) / "idle.png"))

listener.stop()
print("\nFAILS", fails)
sys.stdout.flush()
os._exit(1 if fails else 0)
