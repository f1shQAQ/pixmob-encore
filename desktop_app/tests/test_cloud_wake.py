"""云端唤醒自检：python3 desktop_app/tests/test_cloud_wake.py（使用临时用户目录，不联网）"""
import os
import sys
import tempfile
import time
from pathlib import Path

home = Path(tempfile.mkdtemp())
os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
for key in ("PIXMOB_CONFIG", "PIXMOB_STATE_DIR"):
    os.environ.pop(key, None)
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as main_app  # noqa: E402
import local_bridge as lb  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

fails = 0
sent, boxes = [], []
broken = False


def check(cond, msg):
    global fails
    fails += not cond
    print(("  ok   " if cond else "  FAIL ") + msg)


def fake_send(self, payload, prefer="auto"):
    if broken:
        raise RuntimeError("断网")
    sent.append((payload, prefer, self.bemfa_uid))
    return {"ok": True}


main_app.PixMobCloudClient.send_command = fake_send
main_app.LocalControlHttpServer.start = lambda self: False
main_app.QMessageBox.information = lambda *a: boxes.append("info")
main_app.QMessageBox.warning = lambda *a: boxes.append("warn")
app = QApplication([])
win = main_app.PixMobDesktopWindow()


def spin(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


win.btn_wake.click()
check(boxes == ["info"] and not win._waking, "没有 USB 也没有巴法云时提示先连接")
lb.save_desktop_config({"bemfa_uid": "u", "bemfa_topic": "t", "hmac_secret": "s"})

win.btn_wake.click()
spin(0.5)
check(sent == [("wake:20000", "cloud", "u")] and win._waking, "没插 USB 时走巴法云")
check(win.btn_wake_done.isHidden(), "云端唤醒时不显示「切入监听」")
win._cancel_wake()
spin(0.5)
check(len(sent) == 1 and win.btn_wake.isEnabled(), "取消后不再发第二条")

sent.clear()
win.btn_wake.click()
spin(20.5)
check(len(sent) == 2, "约 20 秒后补发第二条")
win._wake_start -= 40
spin(0.3)
check(not win._waking and not win._listening and win.btn_wake.isEnabled(), "结束后恢复按钮，不会自动开始监听音乐")

broken = True
win.btn_wake.click()
spin(0.5)
check(boxes[-1] == "warn" and not win._waking, "推送失败时停止并提示")

broken = False
win.serial.__class__.is_connected = property(lambda self: True)
win.serial.send_rgb = lambda *a, **k: True
sent.clear()
win.btn_wake.click()
spin(0.3)
check(not sent and win._cloud_wake_stop is None and not win.btn_wake_done.isHidden(), "插着 USB 时仍走有线")
win._cancel_wake()

print("\nFAILS", fails)
sys.stdout.flush()
os._exit(1 if fails else 0)
