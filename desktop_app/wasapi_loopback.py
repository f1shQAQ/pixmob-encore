"""
Pure-ctypes Windows WASAPI Loopback audio capture (zero external audio packages needed).
Works directly on Python 3.10–3.14 on Windows 10/11 by tapping the Windows audio mixer.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import time
from dataclasses import dataclass
from typing import Callable

import numpy as np

# ======================== Win32 / COM 常量与结构体 ========================
COINIT_MULTITHREADED = 0x0
CLSCTX_ALL = 0x17
E_RENDER = 0
E_CONSOLE = 0
DEVICE_STATE_ACTIVE = 0x00000001
STGM_READ = 0x00000000

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_BUFFERFLAGS_SILENT = 0x00000002

WAVE_FORMAT_PCM = 1
WAVE_FORMAT_IEEE_FLOAT = 3
WAVE_FORMAT_EXTENSIBLE = 0xFFFE


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, s: str) -> "GUID":
        s = s.strip("{}").replace("-", "")
        d1 = int(s[0:8], 16)
        d2 = int(s[8:12], 16)
        d3 = int(s[12:16], 16)
        d4 = (ctypes.c_ubyte * 8)(*[int(s[16 + i * 2 : 18 + i * 2], 16) for i in range(8)])
        return cls(d1, d2, d3, d4)


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", ctypes.c_uint32)]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", ctypes.c_uint16),
        ("wReserved1", ctypes.c_uint16),
        ("wReserved2", ctypes.c_uint16),
        ("wReserved3", ctypes.c_uint16),
        ("pwszVal", ctypes.c_void_p),
        ("extra", ctypes.c_void_p),
    ]


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", ctypes.c_uint16),
        ("nChannels", ctypes.c_uint16),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_uint16),
        ("wBitsPerSample", ctypes.c_uint16),
        ("cbSize", ctypes.c_uint16),
    ]


class WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("Format", WAVEFORMATEX),
        ("wValidBitsPerSample", ctypes.c_uint16),
        ("dwChannelMask", ctypes.c_uint32),
        ("SubFormat", GUID),
    ]


CLSID_MMDeviceEnumerator = GUID.from_string("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
IID_IMMDeviceEnumerator = GUID.from_string("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
IID_IAudioClient = GUID.from_string("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
IID_IAudioCaptureClient = GUID.from_string("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = GUID.from_string("{00000003-0000-0010-8000-00AA00389B71}")
KSDATAFORMAT_SUBTYPE_PCM = GUID.from_string("{00000001-0000-0010-8000-00AA00389B71}")
PKEY_Device_FriendlyName = PROPERTYKEY(
    GUID.from_string("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"), 14
)

ole32 = ctypes.WinDLL("ole32")
ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
ole32.CoInitializeEx.restype = ctypes.c_long
ole32.CoUninitialize.argtypes = []
ole32.CoUninitialize.restype = None
ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(GUID),
    ctypes.c_void_p,
    ctypes.c_uint32,
    ctypes.POINTER(GUID),
    ctypes.POINTER(ctypes.c_void_p),
]
ole32.CoCreateInstance.restype = ctypes.c_long
ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
ole32.CoTaskMemFree.restype = None
ole32.PropVariantClear.argtypes = [ctypes.POINTER(PROPVARIANT)]
ole32.PropVariantClear.restype = ctypes.c_long

RPC_E_CHANGED_MODE = -2147417850  # 0x80010106: 线程已被 Qt/Win32 初始化为 STA，可直接使用无需再 Uninit


def _com_init_safe() -> bool:
    """安全初始化 COM：兼容 Qt 主线程 (STA) 与后台采集线程 (MTA)，返回是否需要 CoUninitialize。"""
    hr = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    if hr in (0, 1):  # S_OK or S_FALSE
        return True
    if hr == RPC_E_CHANGED_MODE:
        return False
    _check_hr(hr, "CoInitializeEx")
    return False


def _vtable_func(com_ptr: ctypes.c_void_p, index: int, restype, *argtypes):
    vtable = ctypes.cast(com_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn_type = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return fn_type(vtable[index])


def _com_release(com_ptr: ctypes.c_void_p | None) -> None:
    if com_ptr and com_ptr.value:
        try:
            _vtable_func(com_ptr, 2, ctypes.c_uint32)(com_ptr)
        except Exception:
            pass


def _check_hr(hr: int, context: str) -> None:
    if hr < 0:
        raise OSError(f"WASAPI {context} 失败 (HRESULT=0x{hr & 0xFFFFFFFF:08X})")


def _guid_eq(a: GUID, b: GUID) -> bool:
    return ctypes.string_at(ctypes.byref(a), ctypes.sizeof(GUID)) == ctypes.string_at(
        ctypes.byref(b), ctypes.sizeof(GUID)
    )


def _get_device_id(dev_ptr: ctypes.c_void_p) -> str:
    # IMMDevice::GetId = vtable index 5
    get_id = _vtable_func(dev_ptr, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
    pwstr = ctypes.c_void_p()
    _check_hr(get_id(dev_ptr, ctypes.byref(pwstr)), "IMMDevice.GetId")
    try:
        return ctypes.wstring_at(pwstr.value) if pwstr.value else ""
    finally:
        if pwstr.value:
            ole32.CoTaskMemFree(pwstr)


def _get_device_name(dev_ptr: ctypes.c_void_p) -> str:
    # IMMDevice::OpenPropertyStore = vtable index 4
    open_store = _vtable_func(
        dev_ptr, 4, ctypes.c_long, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
    )
    store_ptr = ctypes.c_void_p()
    hr = open_store(dev_ptr, STGM_READ, ctypes.byref(store_ptr))
    if hr < 0 or not store_ptr.value:
        return "未知音频输出设备"
    try:
        # IPropertyStore::GetValue = vtable index 5
        get_val = _vtable_func(
            store_ptr,
            5,
            ctypes.c_long,
            ctypes.POINTER(PROPERTYKEY),
            ctypes.POINTER(PROPVARIANT),
        )
        pv = PROPVARIANT()
        hr = get_val(store_ptr, ctypes.byref(PKEY_Device_FriendlyName), ctypes.byref(pv))
        if hr >= 0 and pv.vt == 31 and pv.pwszVal:  # VT_LPWSTR = 31
            name = ctypes.wstring_at(pv.pwszVal)
        else:
            name = "未知音频输出设备"
        ole32.PropVariantClear(ctypes.byref(pv))
        return name
    finally:
        _com_release(store_ptr)


@dataclass
class AudioOutputDevice:
    device_id: str | None  # None 表示系统默认输出设备
    name: str
    is_default: bool = False


def list_output_devices() -> list[AudioOutputDevice]:
    """枚举当前系统所有可用的音频输出设备 (扬声器/耳机/虚拟声卡)。"""
    devices: list[AudioOutputDevice] = [
        AudioOutputDevice(None, "默认系统输出设备 (自动跟随扬声器/耳机)", True)
    ]
    need_uninit = _com_init_safe()
    enum_ptr = ctypes.c_void_p()
    coll_ptr = ctypes.c_void_p()
    def_ptr = ctypes.c_void_p()
    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            CLSCTX_ALL,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(enum_ptr),
        )
        if hr < 0:
            return devices

        default_id = ""
        get_def = _vtable_func(
            enum_ptr, 4, ctypes.c_long, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
        )
        if get_def(enum_ptr, E_RENDER, E_CONSOLE, ctypes.byref(def_ptr)) >= 0 and def_ptr.value:
            default_id = _get_device_id(def_ptr)
            def_name = _get_device_name(def_ptr)
            devices[0].name = f"默认系统输出 ({def_name})"

        # IMMDeviceEnumerator::EnumAudioEndpoints = vtable index 3
        enum_ep = _vtable_func(
            enum_ptr,
            3,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        if enum_ep(enum_ptr, E_RENDER, DEVICE_STATE_ACTIVE, ctypes.byref(coll_ptr)) >= 0:
            get_count = _vtable_func(coll_ptr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_uint32))
            get_item = _vtable_func(
                coll_ptr, 4, ctypes.c_long, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
            )
            count = ctypes.c_uint32(0)
            get_count(coll_ptr, ctypes.byref(count))
            for idx in range(count.value):
                item_ptr = ctypes.c_void_p()
                if get_item(coll_ptr, idx, ctypes.byref(item_ptr)) >= 0 and item_ptr.value:
                    try:
                        dev_id = _get_device_id(item_ptr)
                        name = _get_device_name(item_ptr)
                        devices.append(
                            AudioOutputDevice(dev_id, name, is_default=(dev_id == default_id))
                        )
                    finally:
                        _com_release(item_ptr)
    finally:
        _com_release(def_ptr)
        _com_release(coll_ptr)
        _com_release(enum_ptr)
        if need_uninit:
            ole32.CoUninitialize()
    return devices


class WasapiLoopbackCapturer:
    """后台线程实时捕获 Windows 系统音频 (WASAPI Loopback)，输出单声道 float32 PCM 块。"""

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
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="WasapiLoopback", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        need_uninit = _com_init_safe()

        enum_ptr = ctypes.c_void_p()
        dev_ptr = ctypes.c_void_p()
        client_ptr = ctypes.c_void_p()
        capture_ptr = ctypes.c_void_p()
        mix_fmt_ptr = ctypes.c_void_p()
        started = False

        try:
            _check_hr(
                ole32.CoCreateInstance(
                    ctypes.byref(CLSID_MMDeviceEnumerator),
                    None,
                    CLSCTX_ALL,
                    ctypes.byref(IID_IMMDeviceEnumerator),
                    ctypes.byref(enum_ptr),
                ),
                "CoCreateInstance(MMDeviceEnumerator)",
            )

            if self._device_id:
                # IMMDeviceEnumerator::GetDevice = vtable index 5
                get_dev = _vtable_func(
                    enum_ptr, 5, ctypes.c_long, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p)
                )
                _check_hr(get_dev(enum_ptr, self._device_id, ctypes.byref(dev_ptr)), "GetDevice")
            else:
                # IMMDeviceEnumerator::GetDefaultAudioEndpoint = vtable index 4
                get_def = _vtable_func(
                    enum_ptr,
                    4,
                    ctypes.c_long,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                _check_hr(
                    get_def(enum_ptr, E_RENDER, E_CONSOLE, ctypes.byref(dev_ptr)),
                    "GetDefaultAudioEndpoint",
                )

            dev_name = _get_device_name(dev_ptr)

            # IMMDevice::Activate = vtable index 3
            activate = _vtable_func(
                dev_ptr,
                3,
                ctypes.c_long,
                ctypes.POINTER(GUID),
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            )
            _check_hr(
                activate(
                    dev_ptr,
                    ctypes.byref(IID_IAudioClient),
                    CLSCTX_ALL,
                    None,
                    ctypes.byref(client_ptr),
                ),
                "IMMDevice.Activate(IAudioClient)",
            )

            # IAudioClient::GetMixFormat = vtable index 8
            get_mix = _vtable_func(client_ptr, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
            _check_hr(get_mix(client_ptr, ctypes.byref(mix_fmt_ptr)), "GetMixFormat")

            wfex = ctypes.cast(mix_fmt_ptr, ctypes.POINTER(WAVEFORMATEX)).contents
            sample_rate = int(wfex.nSamplesPerSec)
            channels = int(wfex.nChannels)
            bits = int(wfex.wBitsPerSample)
            fmt_tag = int(wfex.wFormatTag)
            is_float = fmt_tag == WAVE_FORMAT_IEEE_FLOAT
            if fmt_tag == WAVE_FORMAT_EXTENSIBLE:
                wext = ctypes.cast(mix_fmt_ptr, ctypes.POINTER(WAVEFORMATEXTENSIBLE)).contents
                is_float = _guid_eq(wext.SubFormat, KSDATAFORMAT_SUBTYPE_IEEE_FLOAT)

            # IAudioClient::Initialize = vtable index 3
            init_client = _vtable_func(
                client_ptr,
                3,
                ctypes.c_long,
                ctypes.c_int,
                ctypes.c_uint32,
                ctypes.c_int64,
                ctypes.c_int64,
                ctypes.c_void_p,
                ctypes.c_void_p,
            )
            _check_hr(
                init_client(
                    client_ptr,
                    AUDCLNT_SHAREMODE_SHARED,
                    AUDCLNT_STREAMFLAGS_LOOPBACK,
                    1_000_000,  # 100 ms buffer
                    0,
                    mix_fmt_ptr,
                    None,
                ),
                "IAudioClient.Initialize(LOOPBACK)",
            )

            # IAudioClient::GetService = vtable index 14
            get_service = _vtable_func(
                client_ptr,
                14,
                ctypes.c_long,
                ctypes.POINTER(GUID),
                ctypes.POINTER(ctypes.c_void_p),
            )
            _check_hr(
                get_service(
                    client_ptr, ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(capture_ptr)
                ),
                "IAudioClient.GetService(IAudioCaptureClient)",
            )

            # IAudioClient::Start = vtable index 10
            start_fn = _vtable_func(client_ptr, 10, ctypes.c_long)
            _check_hr(start_fn(client_ptr), "IAudioClient.Start")
            started = True

            if self._on_started:
                self._on_started(dev_name, sample_rate, channels)

            get_next_pkt = _vtable_func(
                capture_ptr, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_uint32)
            )
            get_buffer = _vtable_func(
                capture_ptr,
                3,
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint64),
                ctypes.POINTER(ctypes.c_uint64),
            )
            release_buffer = _vtable_func(capture_ptr, 4, ctypes.c_long, ctypes.c_uint32)

            target_chunk = max(512, int(sample_rate / 30))  # ~33 ms 分析块
            accum = np.zeros(0, dtype=np.float32)
            bytes_per_frame = channels * (bits // 8)
            last_emit = time.monotonic()

            while not self._stop_event.is_set():
                pkt_frames = ctypes.c_uint32(0)
                hr = get_next_pkt(capture_ptr, ctypes.byref(pkt_frames))
                if hr < 0:
                    _check_hr(hr, "GetNextPacketSize")

                if pkt_frames.value == 0:
                    # Windows 在完全静音时不推送 loopback 包，主动补发静音块让 UI 与灯光平滑归零
                    if time.monotonic() - last_emit >= 0.05:
                        self._on_samples(np.zeros(target_chunk, dtype=np.float32), sample_rate)
                        last_emit = time.monotonic()
                    time.sleep(0.01)
                    continue

                while pkt_frames.value > 0 and not self._stop_event.is_set():
                    data_ptr = ctypes.c_void_p()
                    num_frames = ctypes.c_uint32(0)
                    flags = ctypes.c_uint32(0)
                    dev_pos = ctypes.c_uint64(0)
                    qpc_pos = ctypes.c_uint64(0)

                    _check_hr(
                        get_buffer(
                            capture_ptr,
                            ctypes.byref(data_ptr),
                            ctypes.byref(num_frames),
                            ctypes.byref(flags),
                            ctypes.byref(dev_pos),
                            ctypes.byref(qpc_pos),
                        ),
                        "GetBuffer",
                    )

                    try:
                        n = int(num_frames.value)
                        if n > 0:
                            if (flags.value & AUDCLNT_BUFFERFLAGS_SILENT) or not data_ptr.value:
                                mono = np.zeros(n, dtype=np.float32)
                            else:
                                raw = ctypes.string_at(data_ptr.value, n * bytes_per_frame)
                                if is_float and bits == 32:
                                    arr = np.frombuffer(raw, dtype=np.float32)
                                elif bits == 16:
                                    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                                elif bits == 32:
                                    arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
                                else:
                                    arr = np.zeros(n * channels, dtype=np.float32)
                                mono = arr.reshape(-1, channels).mean(axis=1) if channels > 1 else arr.copy()
                            accum = np.concatenate((accum, mono))
                    finally:
                        release_buffer(capture_ptr, num_frames.value)

                    while len(accum) >= target_chunk:
                        chunk = accum[:target_chunk]
                        accum = accum[target_chunk:]
                        self._on_samples(chunk, sample_rate)
                        last_emit = time.monotonic()

                    _check_hr(get_next_pkt(capture_ptr, ctypes.byref(pkt_frames)), "GetNextPacketSize")

        except Exception as exc:
            if not self._stop_event.is_set() and self._on_error:
                self._on_error(str(exc))
        finally:
            if started and client_ptr.value:
                try:
                    _vtable_func(client_ptr, 11, ctypes.c_long)(client_ptr)  # Stop
                except Exception:
                    pass
            if mix_fmt_ptr.value:
                ole32.CoTaskMemFree(mix_fmt_ptr)
            _com_release(capture_ptr)
            _com_release(client_ptr)
            _com_release(dev_ptr)
            _com_release(enum_ptr)
            if need_uninit:
                ole32.CoUninitialize()
