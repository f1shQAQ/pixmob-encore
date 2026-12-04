"""
Thread-safe USB Serial controller for ESP32 + CC1101 PixMob Wave2 (922.36 MHz) firmware.
Supports wired music streaming + dynamic Wi-Fi / Bemfa / HMAC provisioning & NETSTATUS parsing.
"""

from __future__ import annotations

import sys
import threading
import time
import urllib.parse
from typing import Callable

import serial
import serial.tools.list_ports


def list_serial_ports() -> list[tuple[str, str]]:
    """返回 [(port_name, description), ...]，跨平台优先把 ESP32 常用串口芯片排在前面。"""
    ports = list(serial.tools.list_ports.comports())
    if sys.platform == "darwin":
        # macOS 上 /dev/tty.* 是呼入阻塞口，只保留 /dev/cu.* 呼出口，避免串口打开卡死
        cu_ports = [p for p in ports if p.device.startswith("/dev/cu.")]
        if cu_ports:
            ports = cu_ports

    esp_keywords = (
        "cp210",
        "slab",
        "ch340",
        "ch9102",
        "wchusbserial",
        "usbserial",
        "usbmodem",
        "silicon labs",
        "uart",
        "esp32",
        "usb serial",
    )
    deprioritize_keywords = ("bluetooth", "debug-console", "wlan-debug")

    def score(p) -> tuple[int, str]:
        text = f"{p.device} {p.description} {p.manufacturer or ''}".lower()
        if any(k in text for k in esp_keywords):
            return (0, p.device)
        if any(k in text for k in deprioritize_keywords):
            return (2, p.device)
        return (1, p.device)

    ports.sort(key=score)
    return [(p.device, f"{p.device} — {p.description}") for p in ports]


def parse_netstatus_line(line: str) -> dict[str, str] | None:
    """解析固件输出的 'NETSTATUS WIFI=1 IP=192.168.x.x BEMFA=1 LOCK=0 ...' 行。"""
    stripped = line.strip()
    if not stripped.startswith("NETSTATUS"):
        return None
    parts = stripped.split()
    result: dict[str, str] = {}
    for item in parts[1:]:
        if "=" in item:
            k, v = item.split("=", 1)
            result[k.strip().upper()] = v.strip()
    return result


class PixMobSerialController:
    """封装 ESP32 串口收发，带限频防堵塞、动态无线配网、安全关灯和异步日志读取。"""

    def __init__(
        self,
        on_log: Callable[[str], None] | None = None,
        on_disconnect: Callable[[str], None] | None = None,
        on_netstatus: Callable[[dict[str, str]], None] | None = None,
    ) -> None:
        self._on_log = on_log
        self._on_disconnect = on_disconnect
        self._on_netstatus = on_netstatus
        self._ser: serial.Serial | None = None
        self._lock = threading.Lock()
        self._stop_rx = threading.Event()
        self._rx_thread: threading.Thread | None = None
        self._last_color_send: float = 0.0
        self.port_name: str = ""
        # 指令旁听：每条灯光指令 (无论是否连着 ESP32) 都会回调 (kind, args)，
        # 给虚拟手环模拟器用，让预览按固件真实收到的指令序列来演
        self.on_command: Callable[[str, tuple], None] | None = None

    def _notify(self, kind: str, args: tuple = ()) -> None:
        cb = self.on_command
        if cb is not None:
            try:
                cb(kind, args)
            except Exception:
                pass

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._ser is not None and self._ser.is_open

    def connect(self, port: str, baud: int = 115200) -> None:
        self.disconnect()
        # 显式关闭 DTR/RTS 再打开端口 (与 Arduino IDE 串口监视器一致)，
        # 避免淘宝 ESP32/CP2102 自动下载电路把 EN 拉低导致板子卡死在复位态!
        ser = serial.Serial()
        ser.port = port
        ser.baudrate = baud
        ser.timeout = 0.15
        ser.write_timeout = 0.5
        try:
            ser.dtr = False
            ser.rts = False
        except OSError:
            pass
        ser.open()
        with self._lock:
            self._ser = ser
            self.port_name = port
        self._stop_rx.clear()
        self._rx_thread = threading.Thread(target=self._rx_loop, name="PixMobSerialRx", daemon=True)
        self._rx_thread.start()
        self._emit_log(f"[串口] 已打开 {port} @ {baud} (DTR=0, RTS=0)，正在握手 PING...")
        threading.Thread(target=self._delayed_ping, daemon=True).start()

    def _delayed_ping(self) -> None:
        time.sleep(0.4)
        if self.is_connected:
            self.send_raw("PING")
        time.sleep(1.5)
        if self.is_connected:
            self.send_raw("PING")

    def disconnect(self, send_sleep: bool = False) -> None:
        if send_sleep and self.is_connected:
            try:
                self.send_raw("sleep")
                time.sleep(0.15)
            except Exception:
                pass
        self._stop_rx.set()
        with self._lock:
            ser = self._ser
            self._ser = None
            self.port_name = ""
        if ser:
            try:
                ser.close()
            except Exception:
                pass
        if self._rx_thread and self._rx_thread.is_alive():
            self._rx_thread.join(timeout=1.0)
        self._rx_thread = None

    def send_raw(self, line: str) -> bool:
        with self._lock:
            if self._ser is None or not self._ser.is_open:
                return False
            try:
                self._ser.write((line.strip() + "\n").encode("utf-8"))
                return True
            except Exception as exc:
                self._emit_log(f"[串口写入失败] {exc}")
                return False

    def send_rgb(
        self,
        r: int,
        g: int,
        b: int,
        attack: int = 0,
        hold: int = 7,
        release: int = 2,
        fps_limit: float = 14.0,
        force: bool = False,
    ) -> bool:
        """返回 True 表示这条颜色通过了限频并已发出 (未连接 ESP32 时只交给预览模拟)。"""
        now = time.monotonic()
        if not force and (now - self._last_color_send) < (1.0 / max(1.0, fps_limit)):
            return False
        self._last_color_send = now
        self._notify("C", (r, g, b, attack, hold, release))
        self.send_raw(f"C {r} {g} {b} {attack} {hold} {release}")
        return True

    def send_flash(self, r: int, g: int, b: int, attack: int = 0, hold: int = 2, release: int = 1) -> bool:
        """校准用单次闪光 (需要支持 FLASH 指令的新固件)：只发 1 帧，看手环自然熄灭。"""
        self._notify("FLASH", (r, g, b, attack, hold, release))
        return self.send_raw(f"FLASH {r} {g} {b} {attack} {hold} {release}")

    def send_keepalive(self) -> bool:
        self._notify("K")
        return self.send_raw("K")

    def send_off(self) -> bool:
        self._notify("o")
        return self.send_raw("o")

    def send_sleep(self) -> bool:
        self._notify("sleep")
        return self.send_raw("sleep")

    def send_demo_toggle(self) -> bool:
        return self.send_raw("demo")

    def send_freq(self, mhz: float) -> bool:
        return self.send_raw(f"f {mhz:.2f}")

    # ---- 动态无线配网与安全控制 ----
    def send_wifi_config(self, ssid: str, password: str) -> bool:
        ssid_clean = ssid.strip()
        if not ssid_clean:
            return self.send_raw("wifi CLEAR")
        esc_ssid = urllib.parse.quote(ssid_clean, safe="")
        esc_pass = urllib.parse.quote(password, safe="")
        return self.send_raw(f"wifi {esc_ssid} {esc_pass}")

    def send_bemfa_config(self, uid: str, topic: str, secret: str) -> bool:
        uid_clean = uid.strip()
        topic_clean = topic.strip()
        if not uid_clean or not topic_clean:
            return False
        esc_uid = urllib.parse.quote(uid_clean, safe="")
        esc_topic = urllib.parse.quote(topic_clean, safe="")
        esc_sec = urllib.parse.quote(secret.strip(), safe="") if secret.strip() else "-"
        return self.send_raw(f"bemfa {esc_uid} {esc_topic} {esc_sec}")

    def send_publock(self, locked: bool) -> bool:
        return self.send_raw(f"publock {1 if locked else 0}")

    def request_netstatus(self) -> bool:
        return self.send_raw("netstatus")

    def _emit_log(self, text: str) -> None:
        if self._on_log:
            self._on_log(text)

    def _rx_loop(self) -> None:
        while not self._stop_rx.is_set():
            with self._lock:
                ser = self._ser
            if ser is None or not ser.is_open:
                break
            try:
                raw = ser.readline()
                if raw:
                    line = raw.decode("utf-8", errors="ignore").strip()
                    if line:
                        ns = parse_netstatus_line(line)
                        if ns is not None:
                            if self._on_netstatus:
                                self._on_netstatus(ns)
                        else:
                            self._emit_log(f"[ESP32] {line}")
            except Exception as exc:
                if not self._stop_rx.is_set():
                    self._emit_log(f"[串口断开] {exc}")
                    with self._lock:
                        try:
                            if self._ser:
                                self._ser.close()
                        except Exception:
                            pass
                        self._ser = None
                    if self._on_disconnect:
                        self._on_disconnect(str(exc))
                break
