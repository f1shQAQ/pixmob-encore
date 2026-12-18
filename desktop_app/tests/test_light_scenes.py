"""灯效设置自检：python3 desktop_app/tests/test_light_scenes.py（使用临时用户目录，不碰真实配置）"""
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

home = Path(tempfile.mkdtemp())
os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
for key in ("PIXMOB_CONFIG", "PIXMOB_STATE_DIR", "PIXMOB_LOCAL_URL", "BEMFA_UID", "BEMFA_TOPIC", "PIXMOB_SECRET",
            "PIXMOB_QUIET_HOURS"):
    os.environ.pop(key, None)
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as main_app  # noqa: E402
import agent_connect_dialog as acd  # noqa: E402
import light_scene_dialog as lsd  # noqa: E402
import local_bridge as lb  # noqa: E402
import pixmob_cloud_client as pc  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    fails += not cond
    print(("  ok   " if cond else "  FAIL ") + msg)


def payload(key, **custom):
    return pc.light_scene(key, {"light_scenes": {key: custom}} if custom else {})["payload"]


print("[1] 指令生成")
defaults = {"waiting": "pulse:FFA200,20000,950", "escalated": "pulse:FFA200,20000,450"}
defaults |= {k: pc.APPROVAL_OUTCOMES[k]["payload"] for k in ("approved", "rejected", "expired")}
defaults |= {k: v["payload"] for k, v in pc.ALERT_LEVELS.items()}
check(all(payload(k) == v for k, v in defaults.items()) and set(defaults) == set(pc.LIGHT_SCENES), "没改过的场景和原来完全一样")
check(payload("urgent", color="0066FF") == "strobe:0066FF-DCE2F0,10000,120", "只换颜色时保留原来的节奏")
check(payload("approved", effect="solid", duration_s=6) == "solid:00FF55,6000", "可以改闪法和时长")
check(payload("approved", enabled=False) == "", "关掉的场景不发灯")
check(payload("approved", effect="??", color="zz", speed=3, duration_s="x") == defaults["approved"], "配置写坏时用默认灯效")
check(payload("waiting", duration_s=3) == defaults["waiting"], "等待灯的时长不受设置影响")
off = {"light_scenes": {"escalated": {"enabled": False}}}
check(pc.payload_approval_wait(True, off) == defaults["waiting"], "关掉「等太久」后保持普通等待灯")
bad = []
for key in pc.LIGHT_SCENES:
    for effect in pc.LIGHT_EFFECTS:
        for speed in pc.LIGHT_SPEEDS:
            for dur in (1, 20):
                text = payload(key, effect=effect, speed=speed, duration_s=dur, color="200000")
                try:
                    lb.LocalFxRunner().start(text)
                except Exception as exc:
                    bad.append((text, exc))
                if len(text) > 200:
                    bad.append((text, "太长"))
check(not bad, f"所有组合都是合法指令 {bad[:2]}")

print("[2] 设置窗口")
app = QApplication([])
main_app.LocalControlHttpServer.start = lambda self: False
lb.CONFIG_PATH.write_text('{"alert_quiet_hours": "", "done_min_turn_s": 0}', encoding="utf-8")
win = main_app.PixMobDesktopWindow()
dlg = win.light_dialog
win._open_light_dialog()
check(not dlg.settings("done")["enabled"] and dlg.spin_done.value() == 60, "以前用 0 关闭完成灯的设置能识别")
dlg._reset()
check(all(dlg.settings(k)[f] == pc.LIGHT_SCENES[k][f] for k in pc.LIGHT_SCENES for f in lsd.FIELDS),
      "恢复默认")
row = dlg._rows["waiting"]
dlg._set_color("waiting", "200000")
row["effect"].setCurrentIndex(row["effect"].findData("solid"))
check(not row["speed"].isEnabled(), "常亮时不能选快慢")
row["try"].click()
check(dlg._fx.active and dlg._fx.duration_sec == 5.0 and dlg._fx.rgb1 == (32, 0, 0), "等待灯试灯只亮 5 秒")
dlg._rows["rejected"]["enabled"].setChecked(False)
dlg._set_color("approved", "0066FF")
dlg.spin_done.setValue(20)
if os.environ.get("PIXMOB_SHOTS"):
    app.processEvents()
    dlg._tick()
    dlg.grab().save(str(Path(os.environ["PIXMOB_SHOTS"]) / "lights.png"))
dlg.btn_save.click()
cfg = json.loads(lb.CONFIG_PATH.read_text(encoding="utf-8"))
check(set(cfg["light_scenes"]) == {"waiting", "approved", "rejected"} and cfg["done_min_turn_s"] == 20, "只保存改过的场景")
check("alert_quiet_hours" in cfg and not dlg.isVisible(), "其他配置还在，窗口已关闭")
lb.save_desktop_config(lb.load_desktop_config())
check("light_scenes" in json.loads(lb.CONFIG_PATH.read_text(encoding="utf-8")), "保存无线配置不会清掉灯效")

print("[3] 真正发出的灯")
got = []


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def do_POST(self):
        got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["payload"])
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")


srv = HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
lb.save_desktop_config({"hmac_secret": "s", "local_api_port": srv.server_port})
ok, text = acd.run_light_test(hold_s=1.5)
check(ok and got == ["solid:200000,20000", "pulse:0066FF,4000,750"], f"hook 用的是自定义灯效：{got}")

time.sleep(3)  # 等上一个绿灯播完
got.clear()
pc.approval_start("t1")
time.sleep(1.5)
pc.approval_resolve("rejected", slot_id="t1")
time.sleep(1.5)
check(got == ["solid:200000,20000", "off"], f"关掉拒绝灯后，等待灯直接熄灭：{got}")

lb.save_light_settings({"waiting": {"enabled": False}, "done": {"enabled": False}}, 1)
got.clear()
pc.approval_start("t2")
time.sleep(1.5)
pc.approval_resolve("approved", slot_id="t2")
time.sleep(1.5)
check(got == [defaults["approved"]], f"关掉等待灯后，批准灯照常：{got}")
check(not acd.run_light_test()[0], "等待灯关闭时，测试按钮会说明原因")
pc.turn_begin("claude", "s")
time.sleep(1.2)
check("关闭" in pc.notify_turn_done("claude", "s", min_turn_s=1)[1], "关掉完成灯后不再闪")
check(pc.send_alert(lambda p: {}, "done")["sent"] is False, "agent 主动发也不闪")


print("[4] 每次做完都亮")
import subprocess  # noqa: E402

lb.save_light_settings({}, 60)
state = pc.state_dir() / "approvals.json"


def event(name):
    subprocess.run(acd.ih.hook_argv("claude"), input=json.dumps({"hook_event_name": name, "session_id": "m"}).encode(),
                   timeout=20, check=True)


event("UserPromptSubmit")
st = json.loads(state.read_text(encoding="utf-8"))
st["turns"]["claude:m"] -= 100
state.write_text(json.dumps(st), encoding="utf-8")
event("UserPromptSubmit")
got.clear()
event("Stop")
time.sleep(2)
check(got == [defaults["done"]] or got[:1] == [defaults["done"]] and got[1:] == ["wakedark:120"], f"中途来消息不会清零计时：{got}")
lb.save_light_settings({}, 1)
time.sleep(5)
got.clear()
event("UserPromptSubmit")
event("Stop")
time.sleep(2)
check([g for g in got if not g.startswith("wakedark")] == [defaults["done"]], f"设成 1 秒时，很短的任务也亮，1 分钟内不受去重影响：{got}")
real_send, tries = [], []


def flaky(p):
    tries.append(p)
    if len(tries) < 3:
        raise RuntimeError("断网")
    real_send.append(p)
    return {}


os.environ["PIXMOB_STATE_DIR"] = tempfile.mkdtemp()
pc.turn_begin("claude", "r")
pc.notify_turn_done("claude", "r", min_turn_s=1)
pc.run_controller(flaky, idle_exit_s=0.5, log=lambda _m: None)
check(real_send == [defaults["done"]], "发送失败会自动重试")

print("\nFAILS", fails)
sys.exit(1 if fails else 0)
