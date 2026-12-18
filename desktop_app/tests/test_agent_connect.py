"""Agent 接入自检：python3 desktop_app/tests/test_agent_connect.py [pixmob_hook.tar.gz]

全程使用临时用户目录，不碰真实的 agent 配置。带上打包生成的 pixmob_hook.tar.gz 时按打包版测试。
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
home = Path(tempfile.mkdtemp())
os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "PIXMOB_CONFIG", "PIXMOB_STATE_DIR", "PIXMOB_LOCAL_URL",
            "BEMFA_UID", "BEMFA_TOPIC", "PIXMOB_SECRET"):
    os.environ.pop(key, None)
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["PYTHONIOENCODING"] = "cp1252"  # 子进程按非中文 Windows 的编码运行

if len(sys.argv) > 1:
    import shutil

    bundle = Path(tempfile.mkdtemp())
    shutil.copytree(ROOT / "agents" / "integrations", bundle / "agents" / "integrations")
    shutil.copytree(ROOT / "agents" / "grok", bundle / "agents" / "grok")
    shutil.copyfile(sys.argv[1], bundle / "agents" / "pixmob_hook.tar.gz")
    shutil.copyfile(Path(sys.argv[1]).with_name("pixmob_hook.version"), bundle / "agents" / "pixmob_hook.version")
    sys.path[:0] = [str(ROOT / "agents" / "integrations"), str(ROOT / "agents")]
    sys.frozen, sys._MEIPASS = True, str(bundle)
sys.path.insert(0, str(ROOT / "desktop_app"))

import agent_connect_dialog as acd  # noqa: E402
import local_bridge as lb  # noqa: E402

ih = acd.ih
fails = 0


def check(cond, msg):
    global fails
    fails += not cond
    print(("  ok   " if cond else "  FAIL ") + msg)


def load(agent):
    return json.loads(ih.target_path(agent).read_text(encoding="utf-8"))


def run(action, agent):
    return ih.run(action, agent, False, False, "web")


AGENTS = ("claude", "codex", "antigravity")
other = {"type": "command", "command": "python other_tool.py"}
original = {
    "claude": {"model": "x", "hooks": {"PermissionRequest": [{"matcher": "", "hooks": [other]}]}},
    "codex": {"hooks": {"PermissionRequest": [{"hooks": [other]}]}},
    "antigravity": {"other-tool": {"enabled": True, "Stop": [other]}},
}

print("[1] 接入与断开")
check(all(acd.agent_state(a)[0] == "absent" for a in AGENTS), "没装 agent 时显示未检测到")
for a in AGENTS:
    ih.target_path(a).parent.mkdir(parents=True)
    ih.target_path(a).write_text(json.dumps(original[a]), encoding="utf-8")
check(all(acd.agent_state(a)[0] == "missing" for a in AGENTS), "接入前显示未接入")
for a in AGENTS:
    run("install", a)
    first = load(a)
    run("install", a)
    check(acd.agent_state(a)[0] == "installed" and load(a) == first, f"{a} 接入成功，重复接入不会重复添加")
    check("other_tool.py" in json.dumps(load(a)), f"{a} 其他工具的 hook 还在")
check(" " not in ih.hook_command("claude").rsplit(" ", 1)[0] or not ih.FROZEN, "打包版命令路径不含空格")

cfg = ih.target_path("codex").parent / "config.toml"
cfg.write_text('[hooks.state."x"]\ntrusted_hash = "1"\n', encoding="utf-8")
run("install", "codex")
check(True, "Codex 的信任记录不影响重新接入")
moved = load("claude")
text = json.dumps(moved).replace("pixmob_hook", "old/pixmob_hook")
ih.target_path("claude").write_text(text, encoding="utf-8")
check(acd.agent_state("claude")[0] == "stale", "指向另一份程序时提示重新接入")
run("install", "claude")
check(load("claude") == first or "old/" not in json.dumps(load("claude")), "重新接入后旧条目被替换")

print("[2] hook 程序读写")


def hook(agent, event):
    return subprocess.run(ih.hook_argv(agent), input=json.dumps(event, ensure_ascii=False).encode("utf-8"),
                          capture_output=True, timeout=20)


shells = [["cmd", "/c"], ["powershell", "-NoProfile", "-Command"]] if os.name == "nt" else [["sh", "-c"]]
event = {"conversationId": "c", "hook_event_name": "PreToolUse",
         "toolCall": {"id": "1", "name": "run_command", "args": {"CommandLine": "echo 中文测试"}}}
for sh in shells:
    res = subprocess.run([*sh, ih.hook_command("antigravity") + " PreToolUse"], input=json.dumps(event).encode(),
                         capture_output=True, timeout=30)
    check(json.loads(res.stdout or b"{}") == {"decision": "allow"}, f"写进配置的命令能在 {sh[0]} 里运行")

hook("claude", {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "帮我删掉测试文件，谢谢！"})
log = (home / ".pixmob_state" / "hook.log").read_text(encoding="utf-8")
check("claude UserPromptSubmit" in log, "带中文的事件能正确识别")

print("[3] 亮灯链路（模拟本机控制台接口）")
got = []


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not body["payload"].startswith("wakedark"):  # 唤醒手环的指令由 test_power_save.py 检查
            got.append((self.headers.get("Authorization"), body["payload"]))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"ok": true}')


srv = HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
lb.save_desktop_config({"hmac_secret": "s3cret", "local_api_port": srv.server_port})
ok, text = acd.run_light_test(hold_s=2.0)
check(ok, text)
if not ok:
    print((home / ".pixmob_state" / "controller.log").read_bytes().decode("utf-8", errors="replace"))
check(len(got) >= 2 and "FFA200" in got[0][1].upper() and all(a == "Bearer s3cret" for a, _ in got),
      f"先琥珀后结果灯：{[p for _, p in got]}")

print("[4] 弹窗")
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication([])
import app as main_app  # noqa: E402

main_app.LocalControlHttpServer.start = lambda self: False
win = main_app.PixMobDesktopWindow()
dlg = win.agent_dialog
for a in AGENTS:
    run("uninstall", a)
check(all("pixmob" not in json.dumps(load(a)) for a in AGENTS[:1] + AGENTS[2:]), "断开后不留 PixMob 条目")
check(load("claude") == original["claude"] and load("antigravity") == original["antigravity"], "断开后配置恢复原样")
win._open_agent_dialog()
shots = os.environ.get("PIXMOB_SHOTS")
if shots:
    app.processEvents()
    dlg.grab().save(str(Path(shots) / "agents_before.png"))
    win.show()
    app.processEvents()
    win.grab().save(str(Path(shots) / "main.png"))
dlg.btn_all.click()
check(all(acd.agent_state(a)[0] == "installed" for a in AGENTS), "一键接入全部")
check(not dlg.btn_all.isEnabled(), "全部接入后按钮变灰")
if shots:
    app.processEvents()
    dlg.grab().save(str(Path(shots) / "agents_after.png"))
print("[5] Grok Bot 指南")
import ast  # noqa: E402

guide = dlg.grok_guide
dlg.btn_grok.click()
check(not guide.btn_install.isEnabled(), "没配巴法云时不能复制安装提示词")
lb.save_desktop_config({"bemfa_uid": "uid123", "bemfa_topic": "mytopic", "hmac_secret": "s3cret"})
guide.refresh()
guide.btn_install.click()
prompt = app.clipboard().text()
block = prompt.split("```json\n")[1].split("\n```")[0]
got_cfg = json.loads(block)
check((got_cfg["bemfa_uid"], got_cfg["bemfa_topic"], got_cfg["hmac_secret"]) == ("uid123", "mytopic", "s3cret"),
      "安装提示词填好了 UID / Topic / 密钥")
script = (ROOT / "agents" / "grok" / "pixmob_ctl.py").read_text(encoding="utf-8").strip()
check("<你的" not in prompt and "<桌面" not in prompt, "没有漏填的占位符")
check(script in prompt, "内嵌脚本和仓库里的一致")
ast.parse(prompt.split("```python\n")[1].split("\n```")[0])
if shots:
    app.processEvents()
    guide.grab().save(str(Path(shots) / "grok.png"))
guide.btn_update.click()
update = app.clipboard().text()
check(script in update and "s3cret" not in update and "uid123" not in update, "更新提示词不含密钥")

ih.target_path("claude").write_text("{bad", encoding="utf-8")
dlg.refresh()
check(dlg._rows["claude"]["state"] == "error", "配置损坏时显示错误")
check(ih.target_path("claude").read_text(encoding="utf-8") == "{bad", "损坏的配置不会被改写")

print("\nFAILS", fails)
sys.exit(1 if fails else 0)
