#!/usr/bin/env python3
"""
PixMob Wave2 Gen3 — 零第三方依赖 巴法云 HTTPS 签名推送客户端 & CLI
(同时支持回退调用本机桌面控制台 127.0.0.1:8765 有线接口)

面向 Agent 的三个功能:
  1. 审批等待灯 (approval)
     多个 agent 共用一块手环：每个 agent / 会话的每个待批请求占一个槽位，只要还有任何一个在等人批准，
     琥珀呼吸灯就一直亮着 (后台单实例控制进程每 17 秒续发一次 20 秒特效，绕开固件单条 20 秒上限)。
     任一槽位等待超过 escalate_after 秒切换为急促呼吸；单个槽位超过 ttl 自动三连闪作废。
     每个槽位结束时播放结果灯 (批准=绿 / 拒绝=红)，其余槽位仍在等待则随后恢复琥珀灯。
     各家 agent harness 的权限确认事件由 pixmob_hook.py 映射进来 (见 integrations/README.md)。
  2. 实时提醒灯 (alert)
     info / notable / urgent 三档，用颜色 + 节奏双重区分 (色弱也能分辨)；
     按 key 去重 (同一事件不重复闪)，支持免打扰时段 (urgent 无视免打扰)。
  3. 任务完成灯 (done)
     紫色慢闪三下：耗时任务做完了。模型可以主动发 (done 命令)，装了 hook 的 agent 在一轮工作
     超过 60 秒后正常结束时自动发；遵守免打扰，1 分钟内不重复。

报文协议 (与 ESP32 固件 verifyAndParseWirelessMsg 逐字节对齐):
    v1|<ts_ms>|<cmd_payload>|<hmac_hex16>
其中:
    - ts_ms       : Unix 毫秒级时间戳 (严格单调递增，防重放 + ±120s 时间窗校验)
    - cmd_payload : 不含 '&' / '|' / 换行的紧凑硬件沙箱指令 (<=20s, <=20步, 锁定 MODE 0x00)
    - hmac_hex16  : HMAC-SHA256(secret, "v1|<ts_ms>|<cmd_payload>") 前 8 字节 (16 位小写 hex)

配置读取顺序: --config / 环境变量 PIXMOB_CONFIG > ~/.pixmob_config.json (桌面控制台也写这里)，
再由环境变量 BEMFA_UID / BEMFA_TOPIC / PIXMOB_SECRET / PIXMOB_LOCAL_URL /
PIXMOB_QUIET_HOURS / PIXMOB_UTC_OFFSET 覆盖。运行状态保存在 ~/.pixmob_state (可用 PIXMOB_STATE_DIR 改)。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Callable, Iterator

BEMFA_POST_URL = "https://apis.bemfa.com/va/postJsonMsg"
BEMFA_TCP_TYPE = 3  # 巴法云 type=3 代表 TCP 创客云协议 (8344)
DEFAULT_LOCAL_API_URL = "http://127.0.0.1:8765/api/command"

_HTTPS_CTX: ssl.SSLContext | None = None
_HTTPS_CTX_LOCK = threading.Lock()


def https_context() -> ssl.SSLContext:
    """证书校验始终开启，只是多给几处根证书来源。

    打包后的 macOS .app 自带的 OpenSSL 找不到任何根证书 (不读系统钥匙串)，
    官方安装包的 Python 没跑 Install Certificates 时也一样，会报 CERTIFICATE_VERIFY_FAILED。
    这里在系统默认证书之外，再加载 certifi (若已安装/已打包) 和 macOS 系统根证书。
    """
    global _HTTPS_CTX
    with _HTTPS_CTX_LOCK:
        if _HTTPS_CTX is not None:
            return _HTTPS_CTX
        ctx = ssl.create_default_context()
        with suppress(Exception):
            import certifi  # noqa: PLC0415

            ctx.load_verify_locations(cafile=certifi.where())
        if sys.platform == "darwin":
            with suppress(Exception):
                pem = subprocess.run(
                    ["/usr/bin/security", "find-certificate", "-a", "-p",
                     "/System/Library/Keychains/SystemRootCertificates.keychain"],
                    capture_output=True, text=True, timeout=10, check=True,
                ).stdout
                if "BEGIN CERTIFICATE" in pem:
                    ctx.load_verify_locations(cadata=pem)
        _HTTPS_CTX = ctx
        return ctx

MAX_DURATION_MS = 20000
MAX_SHOW_STEPS = 20
WIRELESS_COOLDOWN_S = 0.6  # 固件 500ms 防洪泛冷却 + 100ms 余量

NAMED_COLORS: dict[str, str] = {
    "red": "FF0018",
    "crimson": "FF0028",
    "green": "00FF50",
    "emerald": "00E650",
    "blue": "0066FF",
    "iceblue": "00AFFF",
    "cyan": "00F0D8",
    "yellow": "FFD800",
    "gold": "FF9600",
    "amber": "FFA800",
    "orange": "FF5500",
    "purple": "B400FF",
    "violet": "8A2BE2",
    "magenta": "FF0090",
    "pink": "FF2E88",
    "white": "DCE2F0",
    "off": "000000",
    "black": "000000",
}

# ======================== 审批等待灯：常量 ========================

APPROVAL_COLOR = "FFA200"
HOLD_FX_MS = 20000            # 每次续发的特效时长 (固件上限)
HOLD_REFRESH_S = 17.0         # 续发间隔，比 20s 提前 3s 覆盖云端延迟
HOLD_DEFAULT_TTL_S = 600
HOLD_MIN_TTL_S = 30
HOLD_MAX_TTL_S = 1800
HOLD_DEFAULT_ESCALATE_S = 120
APPROVAL_GRACE_S = 1.0        # hook 触发的请求存在超过 1 秒才亮灯：自动放行 / 秒批的请求不打扰
TOMBSTONE_S = 20.0            # 结束事件先于开始事件到达时，记住它多久
CONTROLLER_BEAT_STALE_S = 3.0
CONTROLLER_IDLE_EXIT_S = 30.0

# ======================== 手环省电：干活时叫醒，闲下来就睡 ========================
# 深睡的手环要连续收约 35 秒信号才会醒，所以 agent 一开始干活就发 wakedark (不发光的唤醒)。
# 唤醒、排队和到时自动休眠都由固件完成，电脑死机或断网时手环也会自己睡着。
BAND_WORK_LEASE_S = 900       # 干活期间每次让手环保持清醒这么久
BAND_RENEW_BELOW_S = 600      # 剩余时间少于这么多、agent 又有动作时续期
BAND_IDLE_DEFAULT_S = 120     # 全部做完后再保持清醒多久 (配置 band_idle_sleep_s)
BAND_IDLE_MIN_S, BAND_IDLE_MAX_S = 10, 3600
BEMFA_TCP_ADDR = ("bemfa.com", 8344)
ACK_WAIT_S = 2.5
BROWNOUT_RECENT_S = 600

APPROVAL_OUTCOMES: dict[str, dict[str, Any]] = {
    "approved": {
        "payload": "pulse:00FF55,4000,750",
        "duration_s": 4.0,
        "description": "翠绿呼吸 4 秒：已批准",
    },
    "rejected": {
        "payload": "strobe:FF0018,3500,160",
        "duration_s": 3.5,
        "description": "猩红急闪 3.5 秒：已拒绝",
    },
    "expired": {
        "payload": "show:FFA200@400,000000@400,FFA200@400,000000@400,FFA200@400",
        "duration_s": 2.0,
        "description": "琥珀三连闪后熄灭：等待超时，没有人回复",
    },
    "cancelled": {
        "payload": "",
        "duration_s": 0.0,
        "description": "熄灭：请求已撤回（其他 agent 仍在等待时保持琥珀灯）",
    },
}

OUTCOME_ALIASES: dict[str, str] = {
    "allow": "approved",
    "allowed": "approved",
    "allowed-once": "approved",
    "approve": "approved",
    "yes": "approved",
    "deny": "rejected",
    "denied": "rejected",
    "reject": "rejected",
    "no": "rejected",
    "cancel": "cancelled",
    "canceled": "cancelled",
    "aborted": "cancelled",
    "unavailable": "cancelled",
}


def normalize_outcome(outcome: str) -> str:
    key = str(outcome).strip().lower()
    key = OUTCOME_ALIASES.get(key, key)
    if key not in APPROVAL_OUTCOMES:
        raise ValueError(f"未知审批结果 {outcome!r}，可选: {sorted(APPROVAL_OUTCOMES)}")
    return key


def payload_approval_wait(escalated: bool = False, cfg: dict[str, Any] | None = None) -> str:
    """等待灯：默认琥珀呼吸，无人理会升级后变急促。两种都被用户关掉时返回空串；只关了急促的则保持普通等待灯。"""
    cfg = load_local_config() if cfg is None else cfg
    if escalated:
        scene = light_scene("escalated", cfg)
        if scene["enabled"]:
            return scene["payload"]
    return light_scene("waiting", cfg)["payload"]


# ======================== 实时提醒灯：常量 ========================

ALERT_LEVELS: dict[str, dict[str, Any]] = {
    "info": {
        "payload": "show:00C8FF@250,000000@250,00C8FF@250,000000@1250,00C8FF@250,000000@250,00C8FF@250",
        "duration_ms": 2750,
        "description": "冰蓝双闪两组（约 3 秒）：一般动态，有空再看",
    },
    "notable": {
        "payload": "showL:6000:FFB800@200,000000@200,FFB800@200,000000@200,FFB800@200,000000@1000",
        "duration_ms": 6000,
        "description": "金色三连闪循环（6 秒）：值得尽快看一眼",
    },
    "urgent": {
        "payload": "strobe:FF0018-DCE2F0,10000,120",
        "duration_ms": 10000,
        "description": "红白爆闪（10 秒）：需要立刻处理，无视免打扰",
    },
    "done": {
        "payload": "show:B400FF@500,000000@250,B400FF@500,000000@250,B400FF@1000",
        "duration_ms": 2500,
        "description": "紫色慢闪三下（最后一下长，约 2.5 秒）：你交代的耗时任务做完了",
    },
}

# ======================== 场景灯效：默认值与用户自定义 ========================
# 用户在桌面控制台「灯效设置」里改过的项存在配置文件的 light_scenes 里：
#   {"approved": {"enabled": true, "effect": "pulse", "color": "00FF55", "speed": "normal", "duration_s": 4}, ...}
# 没改过的场景沿用上面手工调好的灯语。

LIGHT_EFFECTS = {"pulse": "呼吸", "solid": "常亮", "flash1": "单闪", "flash2": "双闪", "flash3": "三连闪", "strobe": "爆闪"}
LIGHT_SPEEDS = {"slow": "慢", "normal": "中", "fast": "快"}
LIGHT_MIN_S, LIGHT_MAX_S = 1.0, MAX_DURATION_MS / 1000
HOLD_SCENES = ("waiting", "escalated")  # 一直亮到有结果，时长不由用户设置
_PULSE_MS = {"slow": 1600, "normal": 950, "fast": 450}
_STROBE_MS = {"slow": 300, "normal": 160, "fast": 100}
_FLASH_MS = {"slow": 500, "normal": 250, "fast": 120}


def _scene(label: str, effect: str, color: str, speed: str, duration_s: float) -> dict[str, Any]:
    return {"label": label, "enabled": True, "effect": effect, "color": color, "speed": speed, "duration_s": duration_s}


LIGHT_SCENES: dict[str, dict[str, Any]] = {
    "waiting": _scene("等你批准", "pulse", APPROVAL_COLOR, "normal", 20.0),
    "escalated": _scene("等了超过 2 分钟", "pulse", APPROVAL_COLOR, "fast", 20.0),
    "approved": _scene("已批准", "pulse", "00FF55", "normal", 4.0),
    "rejected": _scene("已拒绝", "strobe", "FF0018", "normal", 3.5),
    "expired": _scene("等待超时，没人答复", "flash3", APPROVAL_COLOR, "slow", 2.0),
    "done": _scene("任务做完了", "flash3", "B400FF", "slow", 2.5),
    "info": _scene("一般提醒", "flash2", "00C8FF", "normal", 3.0),
    "notable": _scene("重要提醒", "flash3", "FFB800", "normal", 6.0),
    "urgent": _scene("紧急提醒", "strobe", "FF0018", "fast", 10.0),
}


def _default_light(key: str) -> tuple[str, float, str]:
    """返回 (负载, 秒数, 说明)。"""
    if key in HOLD_SCENES:
        period = 450 if key == "escalated" else 950
        return f"pulse:{APPROVAL_COLOR},{HOLD_FX_MS},{period}", HOLD_FX_MS / 1000, "琥珀呼吸：等待批准"
    if key in APPROVAL_OUTCOMES:
        o = APPROVAL_OUTCOMES[key]
        return o["payload"], o["duration_s"], o["description"]
    a = ALERT_LEVELS[key]
    return a["payload"], a["duration_ms"] / 1000, a["description"]


def light_scene_settings(key: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """合并默认值和用户自定义；配置里写坏的字段忽略，用默认值。"""
    out = dict(LIGHT_SCENES[key])
    scenes = cfg.get("light_scenes")
    custom = scenes.get(key) if isinstance(scenes, dict) else None
    if not isinstance(custom, dict):
        return out
    if isinstance(custom.get("enabled"), bool):
        out["enabled"] = custom["enabled"]
    if custom.get("effect") in LIGHT_EFFECTS:
        out["effect"] = custom["effect"]
    if custom.get("speed") in LIGHT_SPEEDS:
        out["speed"] = custom["speed"]
    with suppress(KeyError, TypeError, ValueError):
        out["color"] = normalize_hex_color(custom["color"])
    if key not in HOLD_SCENES:
        with suppress(KeyError, TypeError, ValueError):
            out["duration_s"] = max(LIGHT_MIN_S, min(LIGHT_MAX_S, float(custom["duration_s"])))
    return out


def light_payload(key: str, settings: dict[str, Any]) -> tuple[str, float]:
    """把一个场景的设置变成固件指令，返回 (负载, 秒数)。"""
    base = LIGHT_SCENES[key]
    color, speed, effect = settings["color"], settings["speed"], settings["effect"]
    if all(settings[k] == base[k] for k in ("effect", "speed", "duration_s")):
        payload, duration_s, _ = _default_light(key)  # 节奏没改：沿用默认灯语，只换颜色
        return payload.replace(base["color"], color), duration_s
    ms = clamp_duration_ms(settings["duration_s"] * 1000)
    if effect == "solid":
        payload = f"solid:{color},{ms}"
    elif effect == "pulse":
        payload = f"pulse:{color},{ms},{_PULSE_MS[speed]}"
    elif effect == "strobe":
        payload = f"strobe:{color},{ms},{_STROBE_MS[speed]}"
    else:
        step = _FLASH_MS[speed]
        on = f"{color}@{step}"
        steps = f",000000@{step},".join([on] * int(effect[-1]))
        payload = f"showL:{ms}:{steps},000000@1000"
    return payload, ms / 1000


def lights_paused(cfg: dict[str, Any]) -> bool:
    """用户在桌面控制台点了「暂停提醒」：所有 agent 灯都不亮，也不唤醒手环。"""
    return cfg.get("agent_lights_paused") is True


def band_idle_s(cfg: dict[str, Any]) -> int:
    try:
        val = int(float(cfg.get("band_idle_sleep_s", BAND_IDLE_DEFAULT_S)))
    except (TypeError, ValueError, OverflowError):
        val = BAND_IDLE_DEFAULT_S
    return max(BAND_IDLE_MIN_S, min(BAND_IDLE_MAX_S, val))


def light_scene(key: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """某个场景现在该发什么灯：{enabled, payload, duration_s, description}；被关掉时 payload 为空串。"""
    cfg = load_local_config() if cfg is None else cfg
    if lights_paused(cfg):
        return {"enabled": False, "payload": "", "duration_s": 0.0, "description": "用户已暂停提醒，手环不亮"}
    s = light_scene_settings(key, cfg)
    if not s["enabled"]:
        return {"enabled": False, "payload": "", "duration_s": 0.0, "description": f"{s['label']}：用户已关闭这个灯"}
    payload, duration_s = light_payload(key, s)
    description = _default_light(key)[2]
    if s != LIGHT_SCENES[key]:
        description = f"{s['label']}（用户自定义：#{s['color']} {LIGHT_EFFECTS[s['effect']]}，约 {duration_s:g} 秒）"
    return {"enabled": True, "payload": payload, "duration_s": duration_s, "description": description}


ALERT_DEFAULT_DEDUPE_S = 6 * 3600
ALERT_KEY_RETENTION_S = 7 * 24 * 3600
DONE_RECENT_S = 60.0          # 1 分钟内已闪过完成灯就不再重复 (模型自己发过 / 多个 hook 同时触发)
DONE_EVERY_TURN_S = 1         # done_min_turn_s 设成 1 表示每次做完都亮
DONE_DEFAULT_MIN_TURN_S = 60  # hook 自动判断：一轮工作超过这么久才算「耗时任务」
TURN_RETENTION_S = 24 * 3600

_ts_lock = threading.Lock()
_last_ts_ms = 0


def next_monotonic_ts_ms() -> int:
    """生成严格单调递增的毫秒级 Unix 时间戳，确保同一毫秒连发也不会触发重放拦截。"""
    global _last_ts_ms
    now_ms = int(time.time() * 1000)
    with _ts_lock:
        if now_ms <= _last_ts_ms:
            now_ms = _last_ts_ms + 1
        _last_ts_ms = now_ms
        return now_ms


def generate_hmac_secret(num_bytes: int = 16) -> str:
    """生成 32 位高熵随机十六进制 HMAC 密钥。"""
    return secrets.token_hex(num_bytes)


def normalize_hex_color(color: str | tuple[int, int, int] | list[int]) -> str:
    """将 '#FF0040' / 'red' / (255,0,64) 统一规范化为 6 位大写十六进制 'FF0040'。"""
    if isinstance(color, (tuple, list)) and len(color) == 3:
        r, g, b = (max(0, min(255, int(v))) for v in color)
        return f"{r:02X}{g:02X}{b:02X}"

    raw = str(color).strip()
    low = raw.lower()
    if low in NAMED_COLORS:
        return NAMED_COLORS[low]
    if raw.startswith("#"):
        raw = raw[1:]
    if len(raw) == 3 and all(c in "0123456789abcdefABCDEF" for c in raw):
        raw = "".join(ch * 2 for ch in raw)
    if len(raw) != 6 or not all(c in "0123456789abcdefABCDEF" for c in raw):
        raise ValueError(f"非法颜色值: {color!r} (支持 #RRGGBB 或预设名 {sorted(NAMED_COLORS)})")
    return raw.upper()


def clamp_duration_ms(duration_ms: int | float) -> int:
    return max(100, min(MAX_DURATION_MS, int(duration_ms)))


def compute_hmac_hex16(secret: str, signing_body: str) -> str:
    """计算 HMAC-SHA256 前 8 字节 (16 个小写 hex 字符，与 ESP32 mbedtls 输出完全一致)。"""
    digest = hmac.new(
        secret.encode("utf-8"),
        signing_body.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest[:16].lower()


def build_signed_packet(
    cmd_payload: str,
    secret: str = "",
    ts_ms: int | None = None,
) -> str:
    """构造 v1|<ts_ms>|<cmd_payload>|<hmac_hex16> 紧凑安全报文。"""
    clean_cmd = cmd_payload.strip()
    if not clean_cmd:
        raise ValueError("cmd_payload 不能为空")
    if any(bad in clean_cmd for bad in ("|", "&", "\r", "\n")):
        raise ValueError(f"cmd_payload 包含巴法云/管道保留字符: {clean_cmd!r}")

    stamp = int(ts_ms) if ts_ms is not None else next_monotonic_ts_ms()
    if stamp <= 0:
        raise ValueError("ts_ms 必须为正整数")

    signing_body = f"v1|{stamp}|{clean_cmd}"
    sig16 = compute_hmac_hex16(secret, signing_body) if secret else "0000000000000000"
    return f"{signing_body}|{sig16}"


# ======================== 底层指令负载构造器 ========================

def payload_solid(color: str | tuple[int, int, int], duration_ms: int = 4000) -> str:
    return f"solid:{normalize_hex_color(color)},{clamp_duration_ms(duration_ms)}"


def payload_pulse(
    color: str | tuple[int, int, int],
    duration_ms: int = 5000,
    period_ms: int = 1000,
) -> str:
    hex_c = normalize_hex_color(color)
    dur = clamp_duration_ms(duration_ms)
    period = max(300, min(5000, int(period_ms)))
    return f"pulse:{hex_c},{dur},{period}"


def payload_wake(duration_ms: int = 18000) -> str:
    return f"wake:{clamp_duration_ms(duration_ms)}"


# ======================== 配置、状态文件与跨进程锁 ========================

def home_config_path() -> Path:
    return Path.home() / ".pixmob_config.json"


def load_local_config(config_path: Path | str | None = None) -> dict[str, Any]:
    explicit = config_path or os.environ.get("PIXMOB_CONFIG", "").strip()
    data = _read_json(Path(explicit) if explicit else home_config_path())

    # 环境变量可覆盖本地文件 (方便云端 Grok Bot / Docker / MCP 配置注入)
    env_map = {
        "BEMFA_UID": "bemfa_uid",
        "BEMFA_TOPIC": "bemfa_topic",
        "PIXMOB_SECRET": "hmac_secret",
        "PIXMOB_LOCAL_URL": "local_api_url",
        "PIXMOB_QUIET_HOURS": "alert_quiet_hours",
        "PIXMOB_UTC_OFFSET": "alert_utc_offset",
    }
    for env_key, cfg_key in env_map.items():
        val = os.environ.get(env_key, "").strip()
        if val:
            data[cfg_key] = val
    return data


def state_dir() -> Path:
    d = Path(os.environ.get("PIXMOB_STATE_DIR", "").strip() or (Path.home() / ".pixmob_state"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    with suppress(OSError):
        os.chmod(tmp, 0o600)  # 配置里有密钥，状态里有命令内容，只让自己读写
    # Windows 上目标文件正被别的进程读取时 os.replace 会短暂报 PermissionError，重试即可
    for _ in range(50):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.02)
    os.replace(tmp, path)


def _trim_log(path: Path, max_bytes: int = 512 * 1024) -> None:
    try:
        if path.is_file() and path.stat().st_size > max_bytes:
            data = path.read_bytes()[-max_bytes // 2:]
            path.write_bytes(data)
    except OSError:
        pass


class _FileLock:
    """跨进程文件锁 (Windows: msvcrt，POSIX: fcntl)。"""

    def __init__(self, path: Path, blocking: bool = True, timeout_s: float = 10.0) -> None:
        self.path = path
        self.blocking = blocking
        self.timeout_s = timeout_s
        self._fp: Any = None

    def acquire(self) -> bool:
        fp = open(self.path, "a+b")
        deadline = time.time() + self.timeout_s
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    fp.seek(0)
                    msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fp = fp
                return True
            except OSError:
                if not self.blocking:
                    fp.close()
                    return False
                if time.time() >= deadline:
                    fp.close()
                    raise TimeoutError(f"等待状态锁超时: {self.path}")
                time.sleep(0.01)

    def release(self) -> None:
        fp, self._fp = self._fp, None
        if fp is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            fp.close()

    def __enter__(self) -> "_FileLock":
        self.acquire()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()


# ======================== 双通道推送客户端 ========================

class PixMobCloudClient:
    """支持巴法云 HTTPS 远程签名推送 + 本机 127.0.0.1:8765 有线回退的零依赖客户端。"""

    def __init__(
        self,
        bemfa_uid: str = "",
        bemfa_topic: str = "",
        hmac_secret: str = "",
        local_api_url: str = DEFAULT_LOCAL_API_URL,
        timeout_sec: float = 6.0,
    ) -> None:
        self.bemfa_uid = bemfa_uid.strip()
        self.bemfa_topic = bemfa_topic.strip()
        self.hmac_secret = hmac_secret.strip()
        self.local_api_url = (local_api_url or DEFAULT_LOCAL_API_URL).strip()
        self.timeout_sec = timeout_sec

    @classmethod
    def from_config(cls, config_path: Path | str | None = None) -> "PixMobCloudClient":
        cfg = load_local_config(config_path)
        port = int(cfg.get("local_api_port", 8765))
        local_url = cfg.get("local_api_url") or f"http://127.0.0.1:{port}/api/command"
        return cls(
            bemfa_uid=str(cfg.get("bemfa_uid", "")),
            bemfa_topic=str(cfg.get("bemfa_topic", "")),
            hmac_secret=str(cfg.get("hmac_secret", "")),
            local_api_url=local_url,
        )

    @property
    def has_cloud_credentials(self) -> bool:
        return bool(self.bemfa_uid and self.bemfa_topic)

    def push_bemfa(self, cmd_payload: str) -> dict[str, Any]:
        """直接调用 https://apis.bemfa.com/va/postJsonMsg 发送带 HMAC-SHA256 签名的指令。"""
        if not self.has_cloud_credentials:
            raise ValueError("未配置巴法云 UID 或 Topic (请在桌面控制台保存或设置环境变量 BEMFA_UID / BEMFA_TOPIC)")

        ts_ms = next_monotonic_ts_ms()
        packet = build_signed_packet(cmd_payload, self.hmac_secret, ts_ms)
        body_dict = {
            "uid": self.bemfa_uid,
            "topic": self.bemfa_topic,
            "type": BEMFA_TCP_TYPE,
            "msg": packet,
        }
        body_bytes = json.dumps(body_dict, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            BEMFA_POST_URL,
            data=body_bytes,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "PixMob-Wave2-GrokBot/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec, context=https_context()) as resp:
            raw_text = resp.read().decode("utf-8", errors="replace")
            resp_json = json.loads(raw_text)

        code = resp_json.get("code", -1)
        if code != 0:
            raise RuntimeError(f"巴法云返回错误 code={code}: {resp_json.get('message', raw_text)}")

        return {
            "ok": True,
            "channel": "bemfa_cloud",
            "topic": self.bemfa_topic,
            "payload": cmd_payload,
            "online_subscribers": resp_json.get("data", 0),
            "ts_ms": ts_ms,
        }

    def push_local(self, cmd_payload: str) -> dict[str, Any]:
        """调用本机桌面控制台 HTTP 接口 (127.0.0.1:8765)，用于纯有线连接场景。"""
        packet = build_signed_packet(cmd_payload, self.hmac_secret)
        body_bytes = json.dumps({"payload": cmd_payload, "packet": packet}).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if self.hmac_secret:
            headers["Authorization"] = f"Bearer {self.hmac_secret}"

        req = urllib.request.Request(
            self.local_api_url,
            data=body_bytes,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            resp_json = json.loads(resp.read().decode("utf-8", errors="replace"))
        return {
            "ok": bool(resp_json.get("ok", True)),
            "channel": "local_usb_http",
            "payload": cmd_payload,
            "local_response": resp_json,
        }

    def send_command(self, cmd_payload: str, prefer: str = "auto") -> dict[str, Any]:
        """
        发送指令:
          - prefer='cloud' : 强制只走巴法云
          - prefer='local' : 强制只走本机 127.0.0.1:8765
          - prefer='auto'  : 优先走巴法云 (脱离电脑插充电宝也能亮!)；若未配云或网络失败则自动回退本机接口
        """
        if prefer == "cloud":
            return self.push_bemfa(cmd_payload)
        if prefer == "local":
            return self.push_local(cmd_payload)

        cloud_err: Exception | None = None
        if self.has_cloud_credentials:
            try:
                return self.push_bemfa(cmd_payload)
            except Exception as exc:
                cloud_err = exc

        try:
            res = self.push_local(cmd_payload)
            if cloud_err is not None:
                res["cloud_fallback_reason"] = str(cloud_err)
            return res
        except Exception as local_err:
            if cloud_err is not None:
                raise RuntimeError(
                    f"巴法云推送失败 ({cloud_err})，且回退本机桌面控制台接口也未响应 ({local_err})"
                ) from local_err
            raise RuntimeError(
                f"未配置巴法云凭证，且本机桌面控制台 ({self.local_api_url}) 未启动或拒绝访问: {local_err}"
            ) from local_err


SendFn = Callable[[str], dict[str, Any]]


# ======================== ESP32 回执：确认指令真的被执行 ========================

def parse_ack(msg: str, secret: str = "") -> dict[str, Any] | None:
    """解析固件回执 a1|<指令时间戳>|<结果>,L0,G1,R1,A1,B0,U123|<签名>；不是回执或签名不对返回 None。"""
    body, _, sig = msg.strip().rpartition("|")
    parts = body.split("|")
    if len(parts) != 3 or parts[0] != "a1":
        return None
    if secret and not hmac.compare_digest(sig.lower().encode(), compute_hmac_hex16(secret, body).encode()):
        return None
    try:
        fields = parts[2].split(",")
        flags = {f[0]: int(f[1:]) for f in fields[1:]}
        return {
            "ts_ms": int(parts[1]), "result": fields[0], "locked": bool(flags.get("L")),
            "wire_ok": flags.get("G", 1) == 1, "radio_ok": flags.get("R", 1) == 1, "awake": bool(flags.get("A")),
            "brownout": bool(flags.get("B")), "uptime_s": flags.get("U", 0),
        }
    except (ValueError, IndexError):
        return None


class AckListener:
    """在后台订阅同一个巴法云主题，接收 ESP32 的回执。连不上时只是没有回执，不影响发灯。"""

    def __init__(self, uid: str, topic: str, secret: str, addr: tuple[str, int] = BEMFA_TCP_ADDR) -> None:
        self._uid, self._topic, self._secret, self._addr = uid, topic, secret, addr
        self._cond = threading.Condition()
        self._acks: dict[int, dict[str, Any]] = {}
        self._ready = False
        self._stop = threading.Event()
        threading.Thread(target=self._run, name="PixMobAck", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def wait_ready(self, timeout_s: float) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: self._ready, timeout_s)

    def wait(self, ts_ms: int, timeout_s: float = ACK_WAIT_S) -> dict[str, Any] | None:
        with self._cond:
            self._cond.wait_for(lambda: ts_ms in self._acks, timeout_s)
            return self._acks.pop(ts_ms, None)

    def _handle(self, line: str) -> None:
        if line.startswith("cmd=1&res=1"):
            with self._cond:
                self._ready = True
                self._cond.notify_all()
            return
        ack = parse_ack(line.split("&msg=", 1)[1], self._secret) if "&msg=" in line else None
        if ack:
            with self._cond:
                self._acks[ack["ts_ms"]] = ack
                while len(self._acks) > 50:
                    self._acks.pop(next(iter(self._acks)))
                self._cond.notify_all()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                with socket.create_connection(self._addr, timeout=5) as sock:
                    sock.sendall(f"cmd=1&uid={self._uid}&topic={self._topic}\r\n".encode())
                    sock.settimeout(1.0)
                    buf, last_ping = b"", time.time()
                    while not self._stop.is_set():
                        if time.time() - last_ping > 25:
                            sock.sendall(b"ping\r\n")
                            last_ping = time.time()
                        try:
                            data = sock.recv(2048)
                        except TimeoutError:
                            continue
                        if not data:
                            break
                        buf = (buf + data)[-8192:]
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            self._handle(line.decode("utf-8", "replace").strip())
            except OSError:
                pass
            with self._cond:
                self._ready = False
            self._stop.wait(3.0)


def esp_state_path() -> Path:
    return state_dir() / "esp.json"


def record_ack(ack: dict[str, Any] | None) -> dict[str, Any]:
    """记下 ESP32 最近一次的状态，供桌面控制台显示；ack=None 表示没等到回执。"""
    st = _read_json(esp_state_path())
    st = {**ack, "missed": 0} if ack else {**st, "missed": int(st.get("missed") or 0) + 1}
    st["t"] = time.time()
    with suppress(OSError):
        _write_json_atomic(esp_state_path(), st)
    return st


def esp_problem(st: dict[str, Any] | None = None) -> str:
    """把 ESP32 状态翻译成一句人话；没有已知问题返回空串。从没收到过回执 (旧固件) 时不下结论。"""
    st = _read_json(esp_state_path()) if st is None else st
    if "result" not in st:
        return ""
    if st.get("missed"):
        return "ESP32 没有回应：检查它有没有通电、连上 Wi-Fi"
    if st.get("locked") or st["result"] == "locked":
        return "ESP32 的无线指令被锁住了：长按板子上的 BOOT 键 3 秒解锁，或插 USB 后在客户端点「解除公网屏蔽」"
    if not st.get("radio_ok", True):
        return "ESP32 找不到射频模块 CC1101：检查杜邦线和 3.3V 供电"
    if not st.get("wire_ok", True):
        return "紫色数据线断开了：重新插紧 CC1101 的 GDO0 和 ESP32 的 D4"
    if st.get("brownout") and int(st.get("uptime_s") or 0) < BROWNOUT_RECENT_S:
        return "ESP32 刚因为供电不足重启过：换一根短一点的 USB 线或更好的电源"
    return ""


class SpacedSender:
    """
    串行化发送，并保证相邻两条指令间隔 >= 0.6s，避免撞上固件 500ms 冷却被静默丢弃。
    跨进程 (控制进程 / CLI / MCP Server / hook) 通过状态目录里的时间戳文件协调。
    """

    _lock = threading.Lock()

    def __init__(self, send_fn: SendFn, gap_s: float = WIRELESS_COOLDOWN_S) -> None:
        self._send_fn = send_fn
        self._gap_s = gap_s

    def __call__(self, payload: str) -> dict[str, Any]:
        with SpacedSender._lock:
            stamp_path = state_dir() / "last_send.json"
            last = float(_read_json(stamp_path).get("ts") or 0.0)
            wait = last + self._gap_s - time.time()
            if wait > 0:
                time.sleep(min(wait, self._gap_s))
            _write_json_atomic(stamp_path, {"ts": time.time()})
            return self._send_fn(payload)


def make_sender(
    config_path: Path | str | None = None,
    prefer: str = "auto",
    dry_run: bool = False,
    client_overrides: dict[str, str] | None = None,
) -> SendFn:
    """构造发送函数：每次调用都重新加载配置 (桌面控制台刚保存即生效)。"""

    def _client() -> PixMobCloudClient:
        client = PixMobCloudClient.from_config(config_path)
        for attr, val in (client_overrides or {}).items():
            if val:
                setattr(client, attr, val.strip())
        return client

    if dry_run:
        def _dry(payload: str) -> dict[str, Any]:
            return {
                "ok": True,
                "channel": "dry_run",
                "payload": payload,
                "packet": build_signed_packet(payload, _client().hmac_secret),
            }
        return _dry

    def _send(payload: str) -> dict[str, Any]:
        res = _client().send_command(payload, prefer=prefer)
        if payload == "sleep":
            band_forget()
        return res

    return SpacedSender(_send)


def wake_full(send: SendFn, quick: bool = False, sleep_fn: Callable[[float], None] = time.sleep) -> list[dict[str, Any]]:
    """
    唤醒休眠手环需约 35 秒连续唤醒帧，而单条无线指令最长 20 秒，
    因此连发两条 18 秒唤醒流 (共约 36 秒)。quick=True 只发一条，适合手环只是浅睡。
    """
    results = [send(payload_wake(18000))]
    if not quick:
        sleep_fn(18.2)
        results.append(send(payload_wake(18000)))
    return results


# ======================== 审批等待灯：多槽位状态 ========================

def _clamp_ttl(ttl_s: float | int | None) -> int:
    val = HOLD_DEFAULT_TTL_S if ttl_s is None else int(ttl_s)
    return max(HOLD_MIN_TTL_S, min(HOLD_MAX_TTL_S, val))


def _clamp_escalate(escalate_after_s: float | int | None, ttl_s: int) -> int:
    # 默认 120 秒；升级时间不早于超时时间时改为过半升级，保证升级一定会发生
    val = HOLD_DEFAULT_ESCALATE_S if escalate_after_s is None else max(0, int(escalate_after_s))
    return val if val < ttl_s else ttl_s // 2


def _approvals_path() -> Path:
    return state_dir() / "approvals.json"


@contextmanager
def _approvals_txn(write: bool = True) -> Iterator[dict[str, Any]]:
    """在跨进程锁内读-改-写审批状态；内容没变就不写盘。"""
    with _FileLock(state_dir() / "approvals.lock"):
        st = _read_json(_approvals_path())
        if not isinstance(st.get("slots"), dict):
            st["slots"] = {}
        if not isinstance(st.get("queue"), list):
            st["queue"] = []
        if not isinstance(st.get("tombstones"), dict):
            st["tombstones"] = {}
        if not isinstance(st.get("log"), list):
            st["log"] = []
        if not isinstance(st.get("pause_until"), (int, float)):
            st["pause_until"] = 0.0
        before = json.dumps(st, sort_keys=True, ensure_ascii=False)
        yield st
        if write and json.dumps(st, sort_keys=True, ensure_ascii=False) != before:
            _write_json_atomic(_approvals_path(), st)


def _log_event(st: dict[str, Any], event: str, **fields: Any) -> None:
    entry = {"t": round(time.time(), 3), "event": event}
    entry.update({k: v for k, v in fields.items() if v not in (None, "")})
    st["log"] = (st["log"] + [entry])[-40:]


def _prune_tombstones(st: dict[str, Any], now: float) -> None:
    st["tombstones"] = {k: v for k, v in st["tombstones"].items() if now - float(v) < TOMBSTONE_S}


def _slot_visible(slot: dict[str, Any], now: float) -> bool:
    return now - float(slot["started_at"]) >= float(slot.get("grace_s", 0.0))


MAX_QUEUED_FLASHES = 3


def _enqueue_flash(
    st: dict[str, Any],
    label: str,
    payload: str | None = None,
    duration_s: float | None = None,
) -> None:
    """排队一次性灯效 (审批结果 / 完成灯)：与队尾相同的合并，积压最多保留 3 条 (丢最旧的)，避免一连串过时的灯。"""
    queue = st["queue"]
    if queue and queue[-1].get("label") == label:
        return
    if payload is None:
        scene = light_scene(label)
        payload, duration_s = scene["payload"], scene["duration_s"]
    if not payload:
        return  # 用户关掉了这个场景
    queue.append({"payload": payload, "duration_s": float(duration_s or 1.0), "label": label})
    del queue[:-MAX_QUEUED_FLASHES]


def approval_start(
    slot_id: str,
    *,
    agent: str = "cli",
    session: str = "",
    tool: str = "",
    fp: str = "",
    reason: str = "",
    ttl_s: float | int | None = None,
    escalate_after_s: float | int | None = None,
    grace_s: float = 0.0,
) -> dict[str, Any]:
    """登记一个等待审批的槽位 (同 slot_id 重复登记会刷新开始时间)。调用方随后应 ensure_controller()。"""
    ttl = _clamp_ttl(ttl_s)
    esc = _clamp_escalate(escalate_after_s, ttl)
    now = time.time()
    with _approvals_txn() as st:
        _prune_tombstones(st, now)
        if st["tombstones"].pop(slot_id, None) is not None:
            _log_event(st, "start_skipped", slot=slot_id, agent=agent, detail="结束事件先于开始事件到达")
            return {"ok": True, "started": False, "slot": slot_id, "skipped": "该请求已先收到结束事件"}
        st["slots"][slot_id] = {
            "agent": agent,
            "session": session,
            "tool": tool,
            "fp": fp,
            "reason": str(reason)[:160],
            "started_at": now,
            "ttl_s": ttl,
            "escalate_after_s": esc,
            "grace_s": max(0.0, float(grace_s)),
        }
        _log_event(st, "start", slot=slot_id, agent=agent, detail=str(reason)[:80])
        waiting = len(st["slots"])
    return {"ok": True, "started": True, "slot": slot_id, "ttl_s": ttl, "escalate_after_s": esc, "waiting_slots": waiting}


def approval_resolve(
    outcome: str,
    *,
    slot_id: str | None = None,
    agent: str | None = None,
    session: str | None = None,
    tool: str | None = None,
    fp: str | None = None,
    pick: str = "one",
    strict_fp: bool = False,
    flash_if_none: bool = False,
    tombstone: bool = False,
) -> dict[str, Any]:
    """
    结束等待中的槽位并排队播放结果灯。
      - slot_id 指定时只结束该槽位；找不到且 tombstone=True 时记下它，防止稍后到达的开始事件误亮灯。
      - 否则按 agent / session 过滤：pick='all' 全部结束；pick='one' 优先结束 fp 完全一致的，
        其次 (strict_fp=False 时) 结束同名工具或工具未知的最早一个。
      - 只有已经亮过灯的槽位才播放结果灯；flash_if_none=True 时即使没有匹配也播放 (显式调用的反馈)。
      - cancelled 不播放结果灯，琥珀灯由控制进程在没有可见槽位时自动熄灭。
    """
    key = normalize_outcome(outcome)
    now = time.time()
    with _approvals_txn() as st:
        _prune_tombstones(st, now)
        slots = st["slots"]
        if slot_id is not None:
            chosen = [slot_id] if slot_id in slots else []
            if not chosen and tombstone:
                st["tombstones"][slot_id] = now
        else:
            cands = sorted(
                (
                    k
                    for k, s in slots.items()
                    if (agent is None or s.get("agent") == agent) and (session is None or s.get("session") == session)
                ),
                key=lambda k: float(slots[k]["started_at"]),
            )
            if pick == "all":
                chosen = cands
            else:
                exact = [k for k in cands if fp and slots[k].get("fp") == fp]
                if exact:
                    chosen = exact[:1]
                elif strict_fp:
                    chosen = []
                else:
                    same = [k for k in cands if not tool or not slots[k].get("tool") or slots[k].get("tool") == tool]
                    chosen = same[:1]

        removed = [(k, slots.pop(k)) for k in chosen]
        any_visible = any(_slot_visible(s, now) for _, s in removed)
        scene = light_scene(key) if key in LIGHT_SCENES else None  # cancelled 没有灯
        flash = bool(scene and scene["payload"]) and (any_visible or (flash_if_none and not removed))
        if flash:
            _enqueue_flash(st, key)
        for k, s in removed:
            _log_event(
                st,
                key if _slot_visible(s, now) else f"{key}_silent",
                slot=k,
                agent=s.get("agent"),
                detail=f"{int(now - float(s['started_at']))}s",
            )
        remaining = len(slots)

    return {
        "ok": True,
        "outcome": key,
        "meaning": scene["description"] if scene else APPROVAL_OUTCOMES[key]["description"],
        "resolved": [k for k, _ in removed],
        "had_pending_request": bool(removed),
        "reason": removed[0][1].get("reason", "") if removed else "",
        "flash": flash,
        "remaining_slots": remaining,
    }


def approval_cancel_all(note: str = "off") -> int:
    """撤销所有槽位并清空待播结果灯 (用户要求关灯时调用)。"""
    with _approvals_txn() as st:
        n = len(st["slots"])
        for k, s in st["slots"].items():
            _log_event(st, "cancelled", slot=k, agent=s.get("agent"), detail=note)
        st["slots"].clear()
        st["queue"].clear()
    return n


def note_external_fx(duration_s: float) -> None:
    """其他灯效 (提醒灯 / 唤醒流) 即将覆盖琥珀灯：让控制进程在这段时间内不发任何指令，结束后立即补回。"""
    until = time.time() + max(0.0, float(duration_s))
    with _approvals_txn() as st:
        st["pause_until"] = max(float(st.get("pause_until") or 0.0), until)


# ======================== 手环省电：跨进程状态 ========================
# approvals.json 的 band 字段: lease_until=手环预计清醒到什么时候, want=需要唤醒或续期, release=都做完了，可以准备睡

def _band(st: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(st.get("band"), dict):
        st["band"] = {}
    return st["band"]


def band_touch(agent: str, session: str, cfg: dict[str, Any] | None = None) -> bool:
    """agent 正在干活时调用 (收到消息、每次工具调用)。返回 True 表示要唤醒或续期，调用方随后 ensure_controller()。"""
    cfg = load_local_config() if cfg is None else cfg
    if not any(light_scene(k, cfg)["enabled"] for k in ("waiting", "done")):
        return False
    with _approvals_txn() as st:
        if f"{agent}:{session}" not in (st.get("turns") or {}):
            return False  # 这一轮已经结束，迟到的工具事件不该再叫醒手环
        band = _band(st)
        band["release"] = False
        if float(band.get("lease_until") or 0.0) - time.time() < BAND_RENEW_BELOW_S:
            band["want"] = True
        return bool(band.get("want"))


def band_forget() -> None:
    """手环已被要求休眠：下次干活时重新唤醒。"""
    with _approvals_txn() as st:
        st["band"] = {}


def approval_status() -> dict[str, Any]:
    now = time.time()
    with _approvals_txn(write=False) as st:
        snap = json.loads(json.dumps(st, ensure_ascii=False))
    slots = []
    for k, s in sorted(snap["slots"].items(), key=lambda kv: float(kv[1]["started_at"])):
        waited = now - float(s["started_at"])
        slots.append(
            {
                "slot": k,
                "agent": s.get("agent", ""),
                "reason": s.get("reason", ""),
                "waiting_seconds": int(waited),
                "lit": _slot_visible(s, now),
                "escalated": waited >= float(s.get("escalate_after_s", HOLD_DEFAULT_ESCALATE_S)),
                "expires_in_seconds": max(0, int(float(s["ttl_s"]) - waited)),
            }
        )
    beat = float(_read_json(state_dir() / "controller.json").get("beat") or 0.0)
    return {
        "status": "waiting" if slots else "idle",
        "slots": slots,
        "queued_flashes": len(snap["queue"]),
        "controller_running": now - beat < CONTROLLER_BEAT_STALE_S,
        "recent_events": snap["log"][-10:],
        "esp_problem": esp_problem(),
    }


# ======================== 任务完成灯：按轮次计时 (供 hook 使用) ========================

def turn_begin(agent: str, session: str, *, only_if_absent: bool = False) -> None:
    """记下某个 agent 会话这一轮工作的开始时间 (用户发消息时调用)。"""
    key = f"{agent}:{session}"
    now = time.time()
    with _approvals_txn() as st:
        turns = st.get("turns") if isinstance(st.get("turns"), dict) else {}
        turns = {k: v for k, v in turns.items() if now - float(v) < TURN_RETENTION_S}
        if not (only_if_absent and key in turns):
            turns[key] = now
        st["turns"] = turns


def turn_end(agent: str, session: str) -> float | None:
    """清掉这一轮的计时，返回持续秒数；没有记录到开始时间返回 None。"""
    key = f"{agent}:{session}"
    with _approvals_txn() as st:
        turns = st.get("turns") if isinstance(st.get("turns"), dict) else {}
        started = turns.pop(key, None)
        st["turns"] = turns
        if started is not None and not turns:
            _band(st)["release"] = True  # 所有 agent 都做完了
    return None if started is None else max(0.0, time.time() - float(started))


def notify_turn_done(
    agent: str,
    session: str,
    *,
    min_turn_s: float = DONE_DEFAULT_MIN_TURN_S,
    cfg: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """
    一轮工作正常结束时调用：持续时间 >= min_turn_s 才排队播放完成灯 (由控制进程播放，调用方随后 ensure_controller)。
    免打扰时段、或 1 分钟内已经闪过完成灯 (例如模型自己发过) 时跳过。返回 (是否排队, 说明)。
    """
    duration = turn_end(agent, session)
    if min_turn_s <= 0:
        return False, "完成灯已关闭 (done_min_turn_s <= 0)"
    every_time = min_turn_s <= DONE_EVERY_TURN_S
    if duration is None and not every_time:
        return False, "没有记录到本轮开始时间，不闪完成灯"
    duration = duration or 0.0
    if duration < min_turn_s and not every_time:
        return False, f"本轮只用了 {int(duration)} 秒（不到 {int(min_turn_s)} 秒），不闪完成灯"
    cfg = load_local_config() if cfg is None else cfg
    scene = light_scene("done", cfg)
    if not scene["enabled"]:
        return False, "完成灯已在灯效设置里关闭"
    gate = AlertGate(cfg)
    # 去重只为避免和模型自己发的重复；门槛调低时跟着缩短，否则接连做完的短任务会漏闪
    reason = gate.skip_reason("done", "__done__", False, min(DONE_RECENT_S, max(5.0, min_turn_s)))
    if reason:
        return False, f"跳过完成灯：{reason}"
    with _approvals_txn() as st:
        _enqueue_flash(st, "done", scene["payload"], scene["duration_s"])
        _log_event(st, "done", agent=agent, detail=f"{int(duration)}s")
    gate.record("__done__")
    return True, f"本轮用时 {int(duration)} 秒，排队播放完成灯"


# ======================== 审批等待灯：单实例后台控制进程 ========================

def _spawn_detached(argv: list[str], env: dict[str, str], log_path: Path) -> int:
    """启动脱离父进程的后台进程 (父进程或 harness 结束后继续运行，输出写日志文件而不是继承管道)。"""
    if os.name == "nt":
        base = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        flag_sets = [base | breakaway, base]  # 优先脱离 harness 的作业对象，不允许时退回普通分离
    else:
        flag_sets = [0]
    last_exc: Exception | None = None
    with open(log_path, "a", encoding="utf-8") as log_fp:
        for flags in flag_sets:
            try:
                kwargs: dict[str, Any] = {"creationflags": flags} if os.name == "nt" else {"start_new_session": True}
                proc = subprocess.Popen(
                    argv,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fp,
                    stderr=log_fp,
                    close_fds=True,
                    **kwargs,
                )
                return proc.pid
            except OSError as exc:
                last_exc = exc
    assert last_exc is not None
    raise last_exc


def ensure_controller(channel: str = "auto", dry_run: bool = False, config_path: Path | str | None = None) -> bool:
    """控制进程心跳过期时拉起一个新的；已在运行则什么都不做。返回是否新启动了进程。"""
    beat = float(_read_json(state_dir() / "controller.json").get("beat") or 0.0)
    if time.time() - beat < CONTROLLER_BEAT_STALE_S:
        return False
    env = os.environ.copy()
    argv = [sys.executable]
    if getattr(sys, "frozen", False):
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # 独立的新实例，不沿用当前进程的 PyInstaller 环境
    else:
        argv.append(str(Path(__file__).resolve()))
    argv += ["--channel", channel]
    if dry_run:
        argv.append("--dry-run")
    if config_path:
        argv += ["--config", str(config_path)]
    argv.append("_controller")
    log_path = state_dir() / "controller.log"
    _trim_log(log_path)
    _spawn_detached(argv, env, log_path)
    return True


def run_controller(
    send: SendFn,
    *,
    idle_exit_s: float = CONTROLLER_IDLE_EXIT_S,
    tick_s: float = 0.25,
    log: Callable[[str], None] | None = None,
    listener: AckListener | None = None,
) -> str:
    """
    单实例控制进程：唯一负责审批相关的发灯。
      - 有可见 (过了 grace) 的等待槽位：保持琥珀灯，每 17 秒续发；任一槽位超时未答复则急促呼吸。
      - 结果灯队列：按顺序播放，播完若仍有槽位在等则立即补回琥珀灯。
      - 提醒灯 / 唤醒流期间 (pause_until) 不发任何指令。
      - 琥珀灯还亮着但已没有可见槽位：发 off 熄灭。
      - agent 开始干活时不发光地唤醒手环，全部做完后让它过一会儿自己休眠 (band_touch / turn_end)。
      - 有 listener 时等 ESP32 回执；结果灯没送到会补发一次，并记下故障原因。
      - 空闲 idle_exit_s 秒后退出。返回 'idle' 或 'already_running'。
    """
    def _default_log(msg: str) -> None:
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)

    log = log or _default_log
    lock = _FileLock(state_dir() / "controller.lock", blocking=False)
    if not lock.acquire():
        return "already_running"

    last_problem = ""

    def deliver(payload: str) -> bool:
        """发送并核对回执。返回 False 表示确定没送到 (以前收到过回执，这次没有)；发送失败抛异常。"""
        nonlocal last_problem
        if listener is not None:
            listener.wait_ready(ACK_WAIT_S)
        ts_ms = send(payload).get("ts_ms")
        if listener is None or not ts_ms:
            return True
        ack = listener.wait(ts_ms)
        if ack is None and not listener.wait_ready(0):
            return True  # 电脑自己没连上回执通道，不能怪 ESP32
        st = record_ack(ack)
        problem = esp_problem(st)
        if problem and problem != last_problem:
            log(f"故障: {problem}")
        last_problem = problem
        return ack is not None or "result" not in st

    beat_path = state_dir() / "controller.json"
    fx_s = HOLD_FX_MS / 1000.0
    refresh_margin = fx_s - HOLD_REFRESH_S
    try:
        started = time.time()
        amber_until = 0.0      # 当前琥珀特效能持续到的时间；0 表示没在亮或已被覆盖
        amber_escalated = False
        busy_until = 0.0       # 结果灯播放结束时间
        retry_at = 0.0
        band_retry_at = 0.0
        band_fails = 0
        seen_pause = 0.0
        idle_since: float | None = None
        last_beat = 0.0
        log(f"控制进程启动 pid={os.getpid()}")
        while True:
            now = time.time()
            if now - last_beat >= 1.0:
                _write_json_atomic(beat_path, {"pid": os.getpid(), "beat": now, "started": started})
                last_beat = now

            flash: dict[str, Any] | None = None
            with _approvals_txn() as st:
                for k, s in list(st["slots"].items()):
                    if now - float(s["started_at"]) >= float(s["ttl_s"]):
                        st["slots"].pop(k)
                        _log_event(st, "expired", slot=k, agent=s.get("agent"))
                        log(f"请求超时无人答复: {k}")
                        _enqueue_flash(st, "expired")
                pause_until = float(st.get("pause_until") or 0.0)
                blocked_until = max(busy_until, pause_until)
                if now >= blocked_until and st["queue"]:
                    flash = st["queue"].pop(0)
                slots = [dict(s) for s in st["slots"].values()]
                queued = len(st["queue"])
                band = dict(_band(st)) if st.get("band") else {}
                if band.get("release") and not band.get("want") and float(band.get("lease_until") or 0.0) <= now:
                    st["band"]["release"] = band["release"] = False  # 手环本来就没醒，不用管

            if pause_until != seen_pause:
                seen_pause = pause_until
                if pause_until > now:
                    amber_until = 0.0  # 提醒灯 / 唤醒流会覆盖琥珀灯，结束后需要补发

            if flash is not None:
                for attempt in range(3):  # 网络偶尔抖动，失败就再试两次
                    try:
                        if not deliver(flash["payload"]):
                            log(f"结果灯没有送到，补发一次: {flash.get('label')}")
                            if not deliver(flash["payload"]):
                                log(f"结果灯仍然没有送到: {flash.get('label')}")
                                break
                        log(f"结果灯: {flash.get('label')}")
                        break
                    except Exception as exc:
                        log(f"结果灯发送失败（第 {attempt + 1} 次）: {exc}")
                        time.sleep(1.0)
                busy_until = time.time() + float(flash.get("duration_s") or 1.0)
                amber_until = 0.0
            elif now >= blocked_until and now >= band_retry_at and (
                band.get("want") or (band.get("release") and not slots)
            ):
                want = bool(band.get("want"))
                lease = BAND_WORK_LEASE_S if want else band_idle_s(load_local_config())
                try:
                    deliver(f"wakedark:{lease}")
                    log("agent 开始干活，唤醒手环 / 续期" if want else f"都做完了，手环 {lease} 秒后休眠")
                    band_fails = 0
                    with _approvals_txn() as st:
                        _band(st).update({"lease_until": now + lease, "want" if want else "release": False})
                except Exception as exc:
                    band_fails += 1
                    band_retry_at = time.time() + 3.0
                    log(f"手环唤醒 / 休眠指令发送失败（第 {band_fails} 次）: {exc}")
                    if band_fails >= 3:  # 放弃；下次 agent 有动作时会再试
                        band_fails = 0
                        with _approvals_txn() as st:
                            _band(st).update({"want": False, "release": False})
            elif now >= blocked_until and now >= retry_at:
                visible = [s for s in slots if _slot_visible(s, now)]
                if visible:
                    escalated = any(now - float(s["started_at"]) >= float(s["escalate_after_s"]) for s in visible)
                    if amber_until - now < refresh_margin or escalated != amber_escalated:
                        payload = payload_approval_wait(escalated)
                        if not payload:
                            retry_at = now + 1.0  # 用户关掉了等待灯；结果灯照常播放
                            time.sleep(tick_s)
                            continue
                        try:
                            deliver(payload)
                            if amber_until <= 0.0:
                                agents = ", ".join(sorted({str(s.get("agent", "?")) for s in visible}))
                                log(f"等待灯亮起：{len(visible)} 个请求等待批准 ({agents})")
                            if escalated and not amber_escalated:
                                log("有请求长时间无人答复，切换为急促呼吸")
                            amber_until = time.time() + fx_s
                            amber_escalated = escalated
                        except Exception as exc:
                            log(f"琥珀灯发送失败: {exc}，3 秒后重试")
                            retry_at = now + 3.0
                elif amber_until > now:
                    try:
                        send("off")
                        amber_until = 0.0
                        amber_escalated = False
                        log("已没有等待中的审批，熄灭琥珀灯")
                    except Exception as exc:
                        log(f"熄灯失败: {exc}，3 秒后重试")
                        retry_at = now + 3.0

            if slots or queued or flash is not None or now < busy_until or band.get("want") or band.get("release"):
                idle_since = None
            elif idle_since is None:
                idle_since = now
            elif now - idle_since >= idle_exit_s:
                log("空闲退出")
                return "idle"
            time.sleep(tick_s)
    finally:
        try:
            _write_json_atomic(beat_path, {"pid": os.getpid(), "beat": 0.0})
        except Exception:
            pass
        lock.release()


# ======================== 实时提醒灯：去重与免打扰 ========================

def _parse_quiet_hours(spec: str) -> tuple[int, int] | None:
    """'23:00-08:00' -> (1380, 480)；格式不对返回 None。"""
    try:
        start_s, end_s = spec.replace(" ", "").split("-", 1)
        sh, sm = (int(x) for x in start_s.split(":", 1))
        eh, em = (int(x) for x in end_s.split(":", 1))
        return sh * 60 + sm, eh * 60 + em
    except Exception:
        return None


def _local_minutes(utc_offset_hours: Any) -> int:
    """云电脑通常是 UTC，配置 alert_utc_offset (如 8) 才能按用户本地时间判断免打扰。"""
    if utc_offset_hours in (None, ""):
        t = time.localtime()
    else:
        t = time.gmtime(time.time() + float(utc_offset_hours) * 3600)
    return t.tm_hour * 60 + t.tm_min


def in_quiet_hours(spec: str, utc_offset_hours: Any = None, now_minutes: int | None = None) -> bool:
    window = _parse_quiet_hours(spec) if spec else None
    if not window:
        return False
    start, end = window
    if start == end:
        return False
    m = _local_minutes(utc_offset_hours) if now_minutes is None else now_minutes
    return start <= m < end if start < end else (m >= start or m < end)


class AlertGate:
    """按 key 去重 + 免打扰时段判断，状态存于 ~/.pixmob_state/alerts.json。"""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.quiet_hours = str(cfg.get("alert_quiet_hours", "") or "")
        self.utc_offset = cfg.get("alert_utc_offset")
        self.path = state_dir() / "alerts.json"

    def skip_reason(self, level: str, key: str, force: bool, dedupe_window_s: float) -> str | None:
        if force:
            return None
        if level != "urgent" and in_quiet_hours(self.quiet_hours, self.utc_offset):
            return f"处于免打扰时段 {self.quiet_hours} (urgent 级别不受限)"
        if key:
            last = _read_json(self.path).get("keys", {}).get(key)
            if last is not None and time.time() - float(last) < dedupe_window_s:
                ago = int(time.time() - float(last))
                return f"同一事件 key={key!r} 在 {ago} 秒前已提醒过 (去重窗口 {int(dedupe_window_s)} 秒)"
        return None

    def record(self, key: str) -> None:
        if not key:
            return
        data = _read_json(self.path)
        keys = data.get("keys", {}) if isinstance(data.get("keys"), dict) else {}
        now = time.time()
        keys = {k: v for k, v in keys.items() if now - float(v) < ALERT_KEY_RETENTION_S}
        keys[key] = now
        _write_json_atomic(self.path, {"keys": keys})


def send_alert(
    send: SendFn,
    level: str,
    key: str = "",
    summary: str = "",
    force: bool = False,
    dedupe_window_s: float | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    lvl = level.strip().lower()
    if lvl not in ALERT_LEVELS:
        raise ValueError(f"未知提醒级别 {level!r}，可选: {list(ALERT_LEVELS)}")
    key = key.strip()
    cfg = load_local_config() if cfg is None else cfg
    scene = light_scene(lvl, cfg)
    if not scene["enabled"]:
        return {"ok": True, "sent": False, "skipped": "用户在灯效设置里关闭了这个灯", "level": lvl, "key": key}
    gate = AlertGate(cfg)
    window = ALERT_DEFAULT_DEDUPE_S if dedupe_window_s is None else float(dedupe_window_s)
    reason = gate.skip_reason(lvl, key, force, window)
    if reason:
        return {"ok": True, "sent": False, "skipped": reason, "level": lvl, "key": key}

    duration_s = scene["duration_s"]
    # 先让审批控制进程让出这段时间 (含 1 秒网络余量)，提醒播完它会立即补回琥珀灯
    note_external_fx(duration_s + 1.0)
    res = send(scene["payload"])
    gate.record(key)
    if lvl == "done":
        gate.record("__done__")  # 1 分钟内 hook 不再重复闪完成灯
    return {
        **res,
        "sent": True,
        "level": lvl,
        "key": key,
        "summary": summary,
        "meaning": scene["description"],
        "duration_ms": int(duration_s * 1000),
    }


# ======================== CLI 命令行入口 ========================

def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="PixMob Wave2 手环：审批等待灯 + 实时提醒灯 (巴法云 HMAC 签名，零外部依赖)"
    )
    p.add_argument("--uid", default="", help="巴法云私钥 UID (默认读取 BEMFA_UID 或配置文件)")
    p.add_argument("--topic", default="", help="巴法云主题 Topic，如 pixmob002")
    p.add_argument("--secret", default="", help="HMAC-SHA256 密钥 (默认读取 PIXMOB_SECRET 或配置文件)")
    p.add_argument("--config", default="", help="指定配置文件路径")
    p.add_argument(
        "--channel",
        choices=["auto", "cloud", "local"],
        default="auto",
        help="发送通道: auto(优先巴法云)/cloud(仅巴法云，脱离控制台时推荐)/local(仅本机 127.0.0.1:8765)",
    )
    p.add_argument("--dry-run", action="store_true", help="只生成并打印签名报文，不发网络请求")

    sub = p.add_subparsers(dest="action", required=True)

    s_appr = sub.add_parser("approval", help="审批等待灯：一直亮到人类答复 (多个 agent 共用)")
    appr_sub = s_appr.add_subparsers(dest="approval_action", required=True)
    a_start = appr_sub.add_parser("start", help="开始等待审批 (琥珀呼吸灯，后台自动续亮)")
    a_start.add_argument("--slot", default="cli", help="槽位名，同一个 agent 用同一个槽位 (默认 cli)")
    a_start.add_argument("--agent", default="cli", help="agent 名称，只用于状态显示")
    a_start.add_argument("--reason", default="", help="待审批事项简述 (只记在本地状态文件里，不会上传)")
    a_start.add_argument("--ttl", type=int, default=HOLD_DEFAULT_TTL_S,
                         help=f"最长等待秒数 ({HOLD_MIN_TTL_S}~{HOLD_MAX_TTL_S}，默认 {HOLD_DEFAULT_TTL_S})")
    a_start.add_argument("--escalate-after", type=int, default=None,
                         help=f"多少秒无人理会后切换为急促呼吸 (默认 {HOLD_DEFAULT_ESCALATE_S}，ttl 更短时取一半)")
    a_resolve = appr_sub.add_parser("resolve", help="人类已答复：结束等待并显示结果")
    a_resolve.add_argument("outcome", choices=["approved", "rejected", "cancelled"])
    a_resolve.add_argument("--slot", default="cli", help="要结束的槽位 (默认 cli)")
    a_resolve.add_argument("--all", action="store_true", help="结束所有 agent 的等待")
    appr_sub.add_parser("status", help="查看所有等待中的审批与控制进程状态")

    sub.add_parser("_controller", help=argparse.SUPPRESS)

    s_alert = sub.add_parser("alert", help="实时提醒灯")
    s_alert.add_argument("level", choices=list(ALERT_LEVELS), help="info / notable / urgent")
    s_alert.add_argument("--key", default="", help="事件唯一标识 (如帖子 ID、比赛+比分)，用于去重")
    s_alert.add_argument("--summary", default="", help="一句话说明 (只回显，不发送到手环)")
    s_alert.add_argument("--dedupe-hours", type=float, default=ALERT_DEFAULT_DEDUPE_S / 3600,
                         help="同一 key 的去重窗口小时数 (默认 6)")
    s_alert.add_argument("--force", action="store_true", help="忽略去重与免打扰")

    s_done = sub.add_parser("done", help="任务完成灯：紫色慢闪三下 (等同 alert done)")
    s_done.add_argument("--summary", default="", help="一句话说明做完了什么 (只回显，不发送到手环)")
    s_done.add_argument("--key", default="", help="任务唯一标识，可选；同一 key 6 小时内只闪一次")
    s_done.add_argument("--force", action="store_true", help="忽略免打扰")

    s_wake = sub.add_parser("wake", help="唤醒休眠的手环 (约 36 秒)")
    s_wake.add_argument("--quick", action="store_true", help="只发一条 18 秒唤醒流")

    sub.add_parser("test", help="发 3 秒赛博青呼吸灯，验收链路是否通")
    sub.add_parser("off", help="立即关灯 (保持防休眠待机)，并撤销所有等待中的审批灯")
    sub.add_parser("sleep", help="关灯并停止保活，让手环自然休眠省电")
    sub.add_parser("gen-secret", help="生成随机 32 位 HMAC 安全密钥")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    # 非中文 Windows 的默认编码写不了中文，一打印就会崩溃；后台进程的日志统一用 UTF-8
    for stream in (sys.stdout, sys.stderr):
        with suppress(AttributeError, ValueError):
            stream.reconfigure(errors="replace", **({"encoding": "utf-8"} if args.action == "_controller" else {}))

    if args.action == "gen-secret":
        print(generate_hmac_secret())
        return 0

    overrides = {"bemfa_uid": args.uid, "bemfa_topic": args.topic, "hmac_secret": args.secret}
    # 后台控制进程从环境变量继承命令行覆盖的凭证 (不放进命令行参数，避免在进程列表里暴露密钥)
    for env_key, val in (("BEMFA_UID", args.uid), ("BEMFA_TOPIC", args.topic),
                         ("PIXMOB_SECRET", args.secret), ("PIXMOB_CONFIG", args.config)):
        if val:
            os.environ[env_key] = val.strip()

    send = make_sender(args.config or None, prefer=args.channel, dry_run=args.dry_run, client_overrides=overrides)
    ctl_opts = {"channel": args.channel, "dry_run": args.dry_run, "config_path": args.config or None}

    try:
        if args.action == "_controller":
            client = PixMobCloudClient.from_config(args.config or None)
            use_ack = client.has_cloud_credentials and args.channel != "local" and not args.dry_run
            run_controller(send, listener=AckListener(
                client.bemfa_uid, client.bemfa_topic, client.hmac_secret) if use_ack else None)
            return 0
        if args.action == "approval":
            if args.approval_action == "start":
                res = approval_start(args.slot, agent=args.agent, reason=args.reason,
                                     ttl_s=args.ttl, escalate_after_s=args.escalate_after, grace_s=0.0)
                res["controller_spawned"] = ensure_controller(**ctl_opts)
            elif args.approval_action == "resolve":
                if args.all:
                    res = approval_resolve(args.outcome, pick="all")
                else:
                    res = approval_resolve(args.outcome, slot_id=args.slot, flash_if_none=True)
                if res["flash"]:
                    ensure_controller(**ctl_opts)
            else:
                res = approval_status()
        elif args.action == "alert":
            res = send_alert(send, args.level, key=args.key, summary=args.summary, force=args.force,
                             dedupe_window_s=args.dedupe_hours * 3600, cfg=load_local_config(args.config or None))
        elif args.action == "done":
            res = send_alert(send, "done", key=args.key, summary=args.summary, force=args.force,
                             cfg=load_local_config(args.config or None))
        elif args.action == "wake":
            note_external_fx(38.0)
            res = {"ok": True, "results": wake_full(send, quick=args.quick)}
        elif args.action == "test":
            res = send(payload_pulse("cyan", 3000, 900))
        elif args.action in ("off", "sleep"):
            cancelled = approval_cancel_all(args.action)
            res = {**send(args.action), "cancelled_pending_approvals": cancelled}
        else:
            parser.error(f"未知操作: {args.action}")
            return 2
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
