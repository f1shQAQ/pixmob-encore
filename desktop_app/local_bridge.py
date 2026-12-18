"""
PixMob 桌面控制台 — 本地敏感配置管理 (~/.pixmob_config.json) + 线程安全本机 HTTP 受控服务 (127.0.0.1:8765)
+ 本地特效播放器 (供有线模式下 MCP / 本地 Bot 直接控制手环并自动恢复音乐流)
"""

from __future__ import annotations

import colorsys
import hmac
import json
import math
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

ROOT_DIR = Path(__file__).resolve().parent.parent
AGENTS_DIR = ROOT_DIR / "agents"
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

from pixmob_cloud_client import (  # noqa: E402
    MAX_DURATION_MS,
    MAX_SHOW_STEPS,
    PixMobCloudClient,
    _read_json,
    _write_json_atomic,
    generate_hmac_secret,
    home_config_path,
    normalize_hex_color,
    note_external_fx,
    payload_pulse,
    payload_wake,
)

from band_model import CAL_FILE  # noqa: E402

CONFIG_PATH = home_config_path()  # 和 agents/ 里的工具共用一份，放在仓库外，避免密钥跟着代码一起传出去
CONFIG_DEFAULTS: dict[str, Any] = {
    "wifi_ssid": "",
    "wifi_password": "",
    "bemfa_uid": "",
    "bemfa_topic": "pixmob002",
    "hmac_secret": "",
    "local_api_port": 8765,
}


def import_old_settings(old_dir: Path = Path(__file__).resolve().parent) -> None:
    """旧版把配置和手环校准值存在 desktop_app/ 里。首次启动时复制到用户目录，旧文件保持不动。"""
    old_cal = old_dir / "band_calibration.json"
    if old_cal.is_file() and not CAL_FILE.is_file():
        shutil.copyfile(old_cal, CAL_FILE)
    old = _read_json(old_dir / "local_config.json")
    current = _read_json(CONFIG_PATH)
    # 有 local_api_port 说明控制台已经在新位置存过配置，再导入会用旧密钥盖掉新密钥
    if old and "local_api_port" not in current:
        _write_json_atomic(CONFIG_PATH, {**CONFIG_DEFAULTS, **current, **old})


def load_desktop_config() -> dict[str, Any]:
    return {**CONFIG_DEFAULTS, **_read_json(CONFIG_PATH)}


def save_desktop_config(cfg: dict[str, Any]) -> Path:
    # 保留文件里控制台不认识的键（如提醒灯免打扰、agent hook 设置），只覆盖控制台管理的字段
    clean = {
        **_read_json(CONFIG_PATH),
        "wifi_ssid": str(cfg.get("wifi_ssid", "")).strip(),
        "wifi_password": str(cfg.get("wifi_password", "")),
        "bemfa_uid": str(cfg.get("bemfa_uid", "")).strip(),
        "bemfa_topic": str(cfg.get("bemfa_topic", "pixmob002")).strip(),
        "hmac_secret": str(cfg.get("hmac_secret", "")).strip(),
        "local_api_port": int(cfg.get("local_api_port", 8765)),
    }
    _write_json_atomic(CONFIG_PATH, clean)
    return CONFIG_PATH


def save_lights_paused(paused: bool) -> None:
    """「暂停提醒」：暂停后 agent 的灯都不亮，也不唤醒手环。"""
    cfg = _read_json(CONFIG_PATH)
    cfg["agent_lights_paused"] = paused
    _write_json_atomic(CONFIG_PATH, cfg)


def save_light_settings(scenes: dict[str, Any], done_min_turn_s: float, band_idle_sleep_s: int | None = None) -> None:
    """保存「灯效设置」：只动这几个键，hook 和 MCP 下次发灯时自动读到。"""
    cfg = _read_json(CONFIG_PATH)
    cfg["light_scenes"] = scenes
    cfg["done_min_turn_s"] = done_min_turn_s
    if band_idle_sleep_s is not None:
        cfg["band_idle_sleep_s"] = band_idle_sleep_s
    _write_json_atomic(CONFIG_PATH, cfg)


def hex6_to_rgb(hex6: str) -> tuple[int, int, int]:
    c = normalize_hex_color(hex6)
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


class LocalFxRunner:
    """解析紧凑特效负载并在桌面端按帧计算 RGB (用于 127.0.0.1:8765 本机有线受控模式)。"""

    def __init__(self) -> None:
        self.active: bool = False
        self.op: str = ""
        self.start_ts: float = 0.0
        self.duration_sec: float = 0.0
        self.rgb1: tuple[int, int, int] = (0, 0, 0)
        self.rgb2: tuple[int, int, int] = (0, 0, 0)
        self.period_sec: float = 1.0
        self.loop_show: bool = False
        self.steps: list[tuple[tuple[int, int, int], float]] = []

    def start(self, cmd_payload: str) -> str:
        """启动或执行指令，返回动作类型 ('off' / 'sleep' / 'wakedark' / 'fx')。"""
        cmd = cmd_payload.strip()
        if cmd.startswith("wakedark"):  # 不发光的唤醒，只有固件能做，不影响正在播的灯
            int(cmd.partition(":")[2] or 0)
            return "wakedark"
        if cmd == "off":
            self.active = False
            return "off"
        if cmd == "sleep":
            self.active = False
            return "sleep"

        self.steps = []
        self.loop_show = False
        self.start_ts = time.monotonic()

        if cmd == "on":
            self.op = "solid"
            self.rgb1 = (255, 30, 80)
            self.duration_sec = 5.0
            self.active = True
            return "fx"

        if cmd == "wake" or cmd.startswith("wake:"):
            dur_ms = int(cmd.split(":", 1)[1]) if ":" in cmd else 15000
            self.op = "wake"
            self.duration_sec = max(1.0, min(MAX_DURATION_MS, dur_ms) / 1000.0)
            self.active = True
            return "fx"

        if cmd.startswith("solid:"):
            parts = cmd[6:].split(",")
            self.rgb1 = hex6_to_rgb(parts[0])
            dur_ms = int(parts[1]) if len(parts) > 1 else 4000
            self.op = "solid"
            self.duration_sec = max(0.1, min(MAX_DURATION_MS, dur_ms) / 1000.0)
            self.active = True
            return "fx"

        if cmd.startswith("pulse:"):
            parts = cmd[6:].split(",")
            self.rgb1 = hex6_to_rgb(parts[0])
            dur_ms = int(parts[1]) if len(parts) > 1 else 5000
            per_ms = int(parts[2]) if len(parts) > 2 else 1000
            self.op = "pulse"
            self.duration_sec = max(0.3, min(MAX_DURATION_MS, dur_ms) / 1000.0)
            self.period_sec = max(0.3, min(5.0, per_ms / 1000.0))
            self.active = True
            return "fx"

        if cmd.startswith("strobe:"):
            parts = cmd[7:].split(",")
            colors = parts[0].split("-", 1)
            self.rgb1 = hex6_to_rgb(colors[0])
            self.rgb2 = hex6_to_rgb(colors[1]) if len(colors) > 1 else (0, 0, 0)
            dur_ms = int(parts[1]) if len(parts) > 1 else 4000
            iv_ms = int(parts[2]) if len(parts) > 2 else 150
            self.op = "strobe"
            self.duration_sec = max(0.2, min(MAX_DURATION_MS, dur_ms) / 1000.0)
            self.period_sec = max(0.1, min(2.0, iv_ms / 1000.0))
            self.active = True
            return "fx"

        if cmd.startswith("show:") or cmd.startswith("showL:"):
            is_loop = cmd.startswith("showL:")
            rest = cmd[6:] if is_loop else cmd[5:]
            req_dur_ms = 0
            if is_loop:
                dur_part, rest = rest.split(":", 1)
                req_dur_ms = int(dur_part)
            parsed: list[tuple[tuple[int, int, int], float]] = []
            for tok in rest.replace(";", ",").split(",")[:MAX_SHOW_STEPS]:
                tok = tok.strip()
                if not tok:
                    continue
                if "@" in tok:
                    c_str, d_str = tok.split("@", 1)
                    d_ms = max(100, min(MAX_DURATION_MS, int(d_str)))
                else:
                    c_str, d_ms = tok, 400
                parsed.append((hex6_to_rgb(c_str), d_ms / 1000.0))
            if not parsed:
                raise ValueError("show 缺少有效步骤")
            self.op = "show"
            self.steps = parsed
            self.loop_show = is_loop
            total_s = (req_dur_ms / 1000.0) if is_loop else sum(d for _, d in parsed)
            self.duration_sec = max(0.1, min(MAX_DURATION_MS / 1000.0, total_s))
            self.active = True
            return "fx"

        raise ValueError(f"未知特效指令: {cmd!r}")

    def sample(self) -> tuple[bool, tuple[int, int, int], str]:
        """返回 (still_active, rgb, status_label)。"""
        if not self.active:
            return False, (0, 0, 0), ""

        elapsed = time.monotonic() - self.start_ts
        if elapsed >= self.duration_sec:
            self.active = False
            return False, (0, 0, 0), ""

        remain = max(0.0, self.duration_sec - elapsed)
        if self.op == "wake":
            rf, gf, bf = colorsys.hsv_to_rgb((elapsed * 0.22) % 1.0, 1.0, 1.0)
            rgb = (int(rf * 255), int(gf * 255), int(bf * 255))
            return True, rgb, f"AI 唤醒彩虹流 ({remain:.1f}s)"

        if self.op == "solid":
            return True, self.rgb1, f"AI 常亮光效 ({remain:.1f}s)"

        if self.op == "pulse":
            phase = (elapsed % self.period_sec) / self.period_sec
            wave = 0.5 - 0.5 * math.cos(phase * 2.0 * math.pi)
            scale = 0.10 + 0.90 * wave
            r, g, b = self.rgb1
            return True, (int(r * scale), int(g * scale), int(b * scale)), f"AI 呼吸脉冲 ({remain:.1f}s)"

        if self.op == "strobe":
            first_half = (int(elapsed / self.period_sec) % 2) == 0
            rgb = self.rgb1 if first_half else self.rgb2
            return True, rgb, f"AI 高频爆闪 ({remain:.1f}s)"

        if self.op == "show" and self.steps:
            cycle_len = sum(d for _, d in self.steps)
            pos = (elapsed % cycle_len) if (self.loop_show and cycle_len > 0) else elapsed
            acc = 0.0
            for c_rgb, dur_s in self.steps:
                if pos <= acc + dur_s:
                    return True, c_rgb, f"AI 灯光秀演出中 ({remain:.1f}s)"
                acc += dur_s
            self.active = False
            return False, (0, 0, 0), ""

        self.active = False
        return False, (0, 0, 0), ""


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class LocalControlHttpServer:
    """绑定 127.0.0.1:8765 的轻量线程安全 HTTP 接口，供本地 MCP Server 或脚本安全调用。"""

    def __init__(
        self,
        get_secret: Callable[[], str],
        on_command: Callable[[str], None],
        on_log: Callable[[str], None] | None = None,
        port: int = 8765,
    ) -> None:
        self._get_secret = get_secret
        self._on_command = on_command
        self._on_log = on_log
        self.port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._rate_lock = threading.Lock()
        self._last_req_ts = 0.0
        self.running = False

    def start(self) -> bool:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return  # 不污染控制台标准错误输出

            def _send_json(self, status: int, data: dict[str, Any]) -> None:
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path.startswith("/api/health") or self.path == "/":
                    self._send_json(
                        200,
                        {"ok": True, "service": "pixmob-desktop-local-api", "port": parent.port},
                    )
                else:
                    self._send_json(404, {"ok": False, "error": "Not found"})

            def do_POST(self) -> None:
                if not self.path.startswith("/api/command"):
                    self._send_json(404, {"ok": False, "error": "Not found"})
                    return

                expected_secret = parent._get_secret().strip()
                if expected_secret:
                    auth_hdr = self.headers.get("Authorization", "").strip()
                    token = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
                    if not token or not hmac.compare_digest(token.encode("utf-8"), expected_secret.encode("utf-8")):
                        if parent._on_log:
                            parent._on_log("[本地API拦截] 拒绝未授权的 127.0.0.1 请求 (Bearer Token 不匹配)")
                        self._send_json(401, {"ok": False, "error": "Unauthorized: invalid Bearer token"})
                        return

                content_len = int(self.headers.get("Content-Length", "0") or 0)
                if content_len <= 0 or content_len > 8192:
                    self._send_json(400, {"ok": False, "error": "Invalid body length"})
                    return

                try:
                    body = json.loads(self.rfile.read(content_len).decode("utf-8"))
                    payload = str(body.get("payload", "")).strip()
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
                    return

                if not payload:
                    self._send_json(400, {"ok": False, "error": "Missing payload"})
                    return

                is_stop = payload in ("off", "sleep")
                with parent._rate_lock:
                    now = time.monotonic()
                    if not is_stop and (now - parent._last_req_ts) < 0.25:
                        self._send_json(429, {"ok": False, "error": "Rate limit exceeded"})
                        return
                    parent._last_req_ts = now

                # 预校验指令语法合法性
                probe = LocalFxRunner()
                try:
                    probe.start(payload)
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return

                parent._on_command(payload)
                self._send_json(200, {"ok": True, "accepted": payload})

        try:
            self._httpd = _ReusableThreadingHTTPServer(("127.0.0.1", self.port), Handler)
            self._thread = threading.Thread(
                target=self._httpd.serve_forever,
                name="PixMobLocalApi",
                daemon=True,
            )
            self._thread.start()
            self.running = True
            return True
        except OSError as exc:
            self.running = False
            if self._on_log:
                self._on_log(f"[本地API提示] 127.0.0.1:{self.port} 端口已被占用 ({exc})，跳过本地 HTTP 监听")
            return False

    def stop(self) -> None:
        self.running = False
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None


__all__ = [
    "LocalControlHttpServer",
    "LocalFxRunner",
    "PixMobCloudClient",
    "generate_hmac_secret",
    "import_old_settings",
    "load_desktop_config",
    "note_external_fx",
    "payload_pulse",
    "payload_wake",
    "save_desktop_config",
    "save_light_settings",
    "save_lights_paused",
]
