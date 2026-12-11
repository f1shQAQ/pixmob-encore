"""
Cross-platform audio capture abstraction for PixMob Desktop Console:
  - Windows (win32) : Pure-ctypes WASAPI Loopback (zero external audio dependencies).
  - macOS (13+)    : ScreenCaptureKit 内置系统内录（无需 BlackHole），见 mac_system_audio.py。
                    麦克风 / BlackHole 等输入设备仍可在列表里手动选择。
  - macOS / Linux   :
      1. Primary  : sounddevice (PortAudio) — supports BlackHole / Loopback virtual
                    devices for digital system-audio loopback, as well as built-in
                    microphone for Meetup venue speakers.
      2. Fallback : PySide6.QtMultimedia (QAudioSource) — built directly into PySide6
                    so macOS works out of the box even without installing sounddevice.
"""

from __future__ import annotations

import sys
import threading
from dataclasses import dataclass
from typing import Callable

import numpy as np

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"

LOOPBACK_KEYWORDS = (
    "blackhole",
    "loopback",
    "soundflower",
    "background music",
    "vb-cable",
    "virtual",
    "aggregate",
    "multi-output",
    "monitor",
)


@dataclass
class AudioCaptureDevice:
    device_id: str | None
    name: str
    is_default: bool = False


# 向后兼容旧类型名
AudioOutputDevice = AudioCaptureDevice


def _is_loopback_name(name: str) -> bool:
    low = name.lower()
    return any(k in low for k in LOOPBACK_KEYWORDS)


def _has_sounddevice() -> bool:
    try:
        import sounddevice  # noqa: F401
        return True
    except Exception:
        return False


def _has_qt_multimedia() -> bool:
    try:
        from PySide6.QtMultimedia import QAudioSource, QMediaDevices  # noqa: F401
        return True
    except Exception:
        return False


def _has_mac_system_audio() -> bool:
    if not IS_MACOS:
        return False
    try:
        from mac_system_audio import is_available

        return is_available()
    except Exception:
        return False


def audio_backend_label() -> str:
    if IS_WINDOWS:
        return "WASAPI Loopback"
    if IS_MACOS:
        if _has_mac_system_audio():
            return "macOS 系统内录 · ScreenCaptureKit"
        if _has_sounddevice():
            return "macOS CoreAudio · PortAudio (BlackHole / 麦克风)"
        if _has_qt_multimedia():
            return "macOS CoreAudio · QtMultimedia (BlackHole / 麦克风)"
        return "macOS CoreAudio (未检测到音频后端)"
    if _has_sounddevice():
        return "PortAudio / PulseAudio"
    if _has_qt_multimedia():
        return "QtMultimedia"
    return "音频后端"


def list_audio_devices() -> list[AudioCaptureDevice]:
    """列出当前平台可用的音频捕获设备。"""
    if IS_WINDOWS:
        from wasapi_loopback import list_output_devices

        return [
            AudioCaptureDevice(
                device_id=d.device_id,
                name=d.name,
                is_default=d.is_default,
            )
            for d in list_output_devices()
        ]

    inputs: list[AudioCaptureDevice] = []
    if _has_sounddevice():
        inputs = _list_sounddevice_inputs()
    elif _has_qt_multimedia():
        inputs = _list_qt_inputs()

    if _has_mac_system_audio():
        from mac_system_audio import SYSTEM_AUDIO_DEVICE_ID

        # 系统内录放第一位作为默认；麦克风 / 虚拟声卡保留在后面可手动切换
        for d in inputs:
            d.is_default = False
        return [AudioCaptureDevice(SYSTEM_AUDIO_DEVICE_ID, "电脑系统声音 (内置内录 · 推荐)", True)] + inputs

    if inputs:
        return inputs

    return [
        AudioCaptureDevice(
            device_id=None,
            name="未检测到音频后端 (请安装 sounddevice 或 PySide6.QtMultimedia)",
            is_default=True,
        )
    ]


def _list_sounddevice_inputs() -> list[AudioCaptureDevice]:
    import sounddevice as sd

    devices: list[AudioCaptureDevice] = []
    try:
        all_devs = sd.query_devices()
        default_in = sd.default.device[0] if isinstance(sd.default.device, (list, tuple)) else sd.default.device
    except Exception:
        return [AudioCaptureDevice(None, "系统默认音频输入 (CoreAudio)", True)]

    loopback_items: list[AudioCaptureDevice] = []
    regular_items: list[AudioCaptureDevice] = []

    for idx, info in enumerate(all_devs):
        max_in = int(info.get("max_input_channels", 0) or 0)
        if max_in <= 0:
            continue
        raw_name = str(info.get("name", f"Input {idx}")).strip()
        is_def = idx == default_in
        if _is_loopback_name(raw_name):
            label = f"[内录推荐] {raw_name}" + (" (默认)" if is_def else "")
            loopback_items.append(AudioCaptureDevice(f"sd:{idx}", label, is_def))
        else:
            label = f"{raw_name}" + (" (默认麦克风)" if is_def else "")
            regular_items.append(AudioCaptureDevice(f"sd:{idx}", label, is_def))

    # 优先推荐 BlackHole 等内录虚拟声卡，其次系统默认输入，最后其他输入设备
    if loopback_items:
        devices.extend(loopback_items)
        devices.append(AudioCaptureDevice(None, "系统默认输入设备 (麦克风 / 当前默认)", False))
        devices.extend(regular_items)
    else:
        devices.append(AudioCaptureDevice(None, "系统默认输入 (麦克风 · 装 BlackHole 可系统内录)", True))
        devices.extend(regular_items)
    return devices


def _list_qt_inputs() -> list[AudioCaptureDevice]:
    from PySide6.QtMultimedia import QMediaDevices

    devices: list[AudioCaptureDevice] = []
    default_dev = QMediaDevices.defaultAudioInput()
    default_id = bytes(default_dev.id()).decode("utf-8", errors="ignore") if not default_dev.isNull() else ""

    loopback_items: list[AudioCaptureDevice] = []
    regular_items: list[AudioCaptureDevice] = []

    for idx, dev in enumerate(QMediaDevices.audioInputs()):
        dev_id = bytes(dev.id()).decode("utf-8", errors="ignore")
        name = dev.description() or f"Audio Input {idx}"
        is_def = (dev_id == default_id) and bool(default_id)
        if _is_loopback_name(name):
            label = f"[内录推荐] {name}" + (" (默认)" if is_def else "")
            loopback_items.append(AudioCaptureDevice(f"qt:{dev_id}", label, is_def))
        else:
            label = f"{name}" + (" (默认麦克风)" if is_def else "")
            regular_items.append(AudioCaptureDevice(f"qt:{dev_id}", label, is_def))

    if loopback_items:
        devices.extend(loopback_items)
        devices.append(AudioCaptureDevice(None, "系统默认输入设备 (麦克风 / 当前默认)", False))
        devices.extend(regular_items)
    else:
        devices.append(AudioCaptureDevice(None, "系统默认输入 (麦克风 · 装 BlackHole 可系统内录)", True))
        devices.extend(regular_items)
    return devices


class _SoundDeviceCapturer:
    """PortAudio / CoreAudio 低延迟音频采集器 (macOS / Linux 首选)。"""

    def __init__(
        self,
        on_samples: Callable[[np.ndarray, int], None],
        on_error: Callable[[str], None] | None = None,
        on_started: Callable[[str, int, int], None] | None = None,
        device_id: str | None = None,
    ) -> None:
        self._on_samples = on_samples
        self._on_error = on_error
        self._on_started = on_started
        self._device_id = device_id
        self._stream = None
        self._lock = threading.Lock()

    def start(self) -> None:
        import sounddevice as sd

        self.stop()
        dev_index: int | None = None
        if self._device_id and self._device_id.startswith("sd:"):
            try:
                dev_index = int(self._device_id.split(":", 1)[1])
            except ValueError:
                dev_index = None

        try:
            info = sd.query_devices(dev_index, kind="input")
            sr = int(info.get("default_samplerate", 48000) or 48000)
            max_ch = int(info.get("max_input_channels", 1) or 1)
            ch = min(2, max(1, max_ch))
            dev_name = str(info.get("name", "CoreAudio Input"))
            blocksize = max(256, int(sr * 0.02))  # ~20 ms 帧

            def _cb(indata, frames, time_info, status):
                if indata is None or frames <= 0:
                    return
                if indata.ndim == 2 and indata.shape[1] > 1:
                    mono = indata.mean(axis=1, dtype=np.float32)
                else:
                    mono = np.asarray(indata, dtype=np.float32).reshape(-1)
                self._on_samples(mono.copy(), sr)

            stream = sd.InputStream(
                device=dev_index,
                samplerate=sr,
                channels=ch,
                dtype="float32",
                blocksize=blocksize,
                latency="low",
                callback=_cb,
            )
            stream.start()
            with self._lock:
                self._stream = stream
            if self._on_started:
                self._on_started(dev_name, sr, ch)
        except Exception as exc:
            hint = ""
            if IS_MACOS:
                hint = (
                    "\n\nmacOS 排查建议：\n"
                    "1. 请在「系统设置 -> 隐私与安全性 -> 麦克风」中允许终端 / Python 访问麦克风；\n"
                    "2. 如需纯电脑音乐内录（不收环境声），可运行 `brew install blackhole-2ch` "
                    "并在「音频 MIDI 设置」中建立多输出设备。"
                )
            if self._on_error:
                self._on_error(f"{exc}{hint}")

    def stop(self) -> None:
        with self._lock:
            stream = self._stream
            self._stream = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass


class _QtMultimediaCapturer:
    """零额外依赖的 PySide6.QtMultimedia 音频采集器 (macOS / Linux 兜底方案)。"""

    def __init__(
        self,
        on_samples: Callable[[np.ndarray, int], None],
        on_error: Callable[[str], None] | None = None,
        on_started: Callable[[str, int, int], None] | None = None,
        device_id: str | None = None,
    ) -> None:
        self._on_samples = on_samples
        self._on_error = on_error
        self._on_started = on_started
        self._device_id = device_id
        self._source = None
        self._io = None
        self._sr = 48000
        self._channels = 1
        self._is_float = True

    def start(self) -> None:
        from PySide6.QtMultimedia import QAudioFormat, QAudioSource, QMediaDevices

        self.stop()
        try:
            target = QMediaDevices.defaultAudioInput()
            if self._device_id and self._device_id.startswith("qt:"):
                want = self._device_id.split(":", 1)[1]
                for dev in QMediaDevices.audioInputs():
                    if bytes(dev.id()).decode("utf-8", errors="ignore") == want:
                        target = dev
                        break
            if target.isNull():
                raise RuntimeError("未找到可用的音频输入设备")

            fmt = target.preferredFormat()
            if fmt.sampleRate() <= 0:
                fmt.setSampleRate(48000)
            if fmt.channelCount() <= 0:
                fmt.setChannelCount(1)
            if fmt.sampleFormat() not in (QAudioFormat.SampleFormat.Float, QAudioFormat.SampleFormat.Int16):
                fmt.setSampleFormat(QAudioFormat.SampleFormat.Float)
                if not target.isFormatSupported(fmt):
                    fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)

            self._sr = int(fmt.sampleRate())
            self._channels = int(fmt.channelCount())
            self._is_float = fmt.sampleFormat() == QAudioFormat.SampleFormat.Float

            src = QAudioSource(target, fmt)
            src.setBufferSize(max(4096, int(self._sr * self._channels * (4 if self._is_float else 2) * 0.08)))
            io_dev = src.start()
            if io_dev is None:
                raise RuntimeError("无法启动 QtMultimedia QAudioSource（请检查 macOS 麦克风权限）")

            io_dev.readyRead.connect(self._on_ready_read)
            self._source = src
            self._io = io_dev

            if self._on_started:
                self._on_started(target.description() or "CoreAudio Input", self._sr, self._channels)
        except Exception as exc:
            hint = ""
            if IS_MACOS:
                hint = "\n\n请在 macOS「系统设置 -> 隐私与安全性 -> 麦克风」中允许终端 / Python 访问麦克风。"
            if self._on_error:
                self._on_error(f"{exc}{hint}")

    def _on_ready_read(self) -> None:
        if self._io is None:
            return
        raw = bytes(self._io.readAll())
        if not raw:
            return
        if self._is_float:
            n = len(raw) // 4
            if n <= 0:
                return
            arr = np.frombuffer(raw[: n * 4], dtype=np.float32)
        else:
            n = len(raw) // 2
            if n <= 0:
                return
            arr = np.frombuffer(raw[: n * 2], dtype=np.int16).astype(np.float32) / 32768.0

        ch = max(1, self._channels)
        frames = len(arr) // ch
        if frames <= 0:
            return
        arr = arr[: frames * ch]
        mono = arr.reshape(frames, ch).mean(axis=1) if ch > 1 else arr
        self._on_samples(mono.copy(), self._sr)

    def stop(self) -> None:
        if self._io is not None:
            try:
                self._io.readyRead.disconnect(self._on_ready_read)
            except Exception:
                pass
            self._io = None
        if self._source is not None:
            try:
                self._source.stop()
            except Exception:
                pass
            self._source = None


class AudioCapturer:
    """统一跨平台音频捕获门面，自动选择当前系统最佳后端。"""

    def __init__(
        self,
        on_samples: Callable[[np.ndarray, int], None],
        on_error: Callable[[str], None] | None = None,
        on_started: Callable[[str, int, int], None] | None = None,
        device_id: str | None = None,
    ) -> None:
        if IS_WINDOWS:
            from wasapi_loopback import WasapiLoopbackCapturer

            self._impl = WasapiLoopbackCapturer(
                on_samples=on_samples,
                on_error=on_error,
                on_started=on_started,
                device_id=device_id,
            )
        elif device_id == "sck:system" and _has_mac_system_audio():
            from mac_system_audio import MacSystemAudioCapturer

            self._impl = MacSystemAudioCapturer(
                on_samples=on_samples,
                on_error=on_error,
                on_started=on_started,
                device_id=device_id,
            )
        elif _has_sounddevice() and not (device_id or "").startswith("qt:"):
            self._impl = _SoundDeviceCapturer(
                on_samples=on_samples,
                on_error=on_error,
                on_started=on_started,
                device_id=device_id,
            )
        elif _has_qt_multimedia():
            self._impl = _QtMultimediaCapturer(
                on_samples=on_samples,
                on_error=on_error,
                on_started=on_started,
                device_id=device_id,
            )
        else:
            self._impl = None
            self._on_error = on_error

    def start(self) -> None:
        if self._impl is None:
            if self._on_error:
                self._on_error("当前环境未检测到可用音频后端，请运行: pip install sounddevice")
            return
        self._impl.start()

    def stop(self) -> None:
        if self._impl is not None:
            self._impl.stop()
