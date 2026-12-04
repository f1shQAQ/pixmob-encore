"""配置自检：python3 desktop_app/tests/test_settings.py

旧版把配置和校准值存在 desktop_app/ 里，首次启动时复制到用户目录；之后只认用户目录那一份。
"""
import json
import os
import sys
import tempfile
from pathlib import Path

# 先把用户目录指到临时文件夹再导入模块，不碰真实配置
home = Path(tempfile.mkdtemp())
os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
os.environ.pop("PIXMOB_CONFIG", None)
for key in ("BEMFA_UID", "BEMFA_TOPIC", "PIXMOB_SECRET"):
    os.environ.pop(key, None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import local_bridge as lb  # noqa: E402
from pixmob_cloud_client import load_local_config  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    fails += not cond
    print(("  ok   " if cond else "  FAIL ") + msg)


old_dir = Path(tempfile.mkdtemp())
old_text = json.dumps({"wifi_ssid": "hotspot", "hmac_secret": "old-secret", "local_api_port": 8765, "hook_grace_s": 2})
(old_dir / "local_config.json").write_text(old_text, encoding="utf-8")
(old_dir / "band_calibration.json").write_text('{"gamma": 2.4}', encoding="utf-8")

print("[1] 首次启动")
lb.CONFIG_PATH.write_text('{"hmac_secret": "stale", "alert_quiet_hours": "23:00-08:00"}', encoding="utf-8")
lb.import_old_settings(old_dir)
cfg = lb.load_desktop_config()
check(cfg["hmac_secret"] == "old-secret" and cfg["wifi_ssid"] == "hotspot", "正在用的旧配置优先")
check(cfg["alert_quiet_hours"] == "23:00-08:00" and cfg["hook_grace_s"] == 2, "两边各自独有的键都保留")
check((old_dir / "local_config.json").read_text(encoding="utf-8") == old_text, "旧文件没有改动")
check(json.loads(lb.CAL_FILE.read_text(encoding="utf-8"))["gamma"] == 2.4, "校准值已复制")

print("[2] 之后以用户目录为准")
lb.save_desktop_config({**cfg, "hmac_secret": "new-secret"})
lb.CAL_FILE.write_text('{"gamma": 2.6}', encoding="utf-8")
lb.import_old_settings(old_dir)
check(lb.load_desktop_config()["hmac_secret"] == "new-secret", "换过的新密钥不会被旧配置盖掉")
check(json.loads(lb.CAL_FILE.read_text(encoding="utf-8"))["gamma"] == 2.6, "新校准值不会被旧的盖掉")
check(load_local_config()["hmac_secret"] == "new-secret", "agents/ 里的工具读到同一份配置")
if os.name == "posix":
    check(lb.CONFIG_PATH.stat().st_mode & 0o777 == 0o600, "配置文件只有自己能读写")

print("\nFAILS", fails)
sys.exit(1 if fails else 0)
