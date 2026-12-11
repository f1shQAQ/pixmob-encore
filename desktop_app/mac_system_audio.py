"""
macOS 内置系统音频内录（无需 BlackHole 等虚拟声卡）。

基于 Apple ScreenCaptureKit（macOS 13+）：SCStream 开启 capturesAudio 后，
可以直接拿到系统混音后的输出声音。依赖 pyobjc-framework-ScreenCaptureKit，
首次使用需要在「系统设置 -> 隐私与安全性 -> 屏幕与系统录音」中授权。

音频样本 (CMSampleBuffer) 通过 ctypes 直接调用 CoreMedia 拷出 PCM，
避免依赖 pyobjc 对 AudioBufferList 的包装细节。
"""

from __future__ import annotations

import ctypes
import platform
import sys
import threading
from typing import Callable

import numpy as np

IS_MACOS = sys.platform == "darwin"

SYSTEM_AUDIO_DEVICE_ID = "sck:system"

_SC_OUTPUT_SCREEN = 0
_SC_OUTPUT_AUDIO = 1

_K_FLAG_IS_FLOAT = 1 << 0
_K_FLAG_NON_INTERLEAVED = 1 << 5

PERMISSION_HINT = (
    "请在「系统设置 -> 隐私与安全性 -> 屏幕与系统录音」（旧版系统叫「屏幕录制」）中"
    "允许 PixMob Encore（若用脚本启动，则允许「终端」或你的 Python），授权后需要重新打开程序。"
)


def _macos_version() -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in platform.mac_ver()[0].split(".") if x.isdigit())
    except Exception:
        return ()


_available_cache: bool | None = None


def is_available() -> bool:
    """当前系统能否使用 ScreenCaptureKit 内录系统声音（macOS 13+ 且装了 pyobjc）。"""
    global _available_cache
    if _available_cache is not None:
        return _available_cache
    ok = False
    if IS_MACOS and _macos_version() >= (13,):
        try:
            import ScreenCaptureKit  # noqa: F401
            import objc  # noqa: F401

            ok = True
        except Exception:
            ok = False
    _available_cache = ok
    return ok


# --------------------------------------------------------------------------- #
# CoreMedia (ctypes)
# --------------------------------------------------------------------------- #
class _ASBD(ctypes.Structure):
    _fields_ = [
        ("mSampleRate", ctypes.c_double),
        ("mFormatID", ctypes.c_uint32),
        ("mFormatFlags", ctypes.c_uint32),
        ("mBytesPerPacket", ctypes.c_uint32),
        ("mFramesPerPacket", ctypes.c_uint32),
        ("mBytesPerFrame", ctypes.c_uint32),
        ("mChannelsPerFrame", ctypes.c_uint32),
        ("mBitsPerChannel", ctypes.c_uint32),
        ("mReserved", ctypes.c_uint32),
    ]


_cm = None


def _coremedia():
    global _cm
    if _cm is not None:
        return _cm
    lib = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreMedia.framework/CoreMedia")
    lib.CMSampleBufferGetDataBuffer.restype = ctypes.c_void_p
    lib.CMSampleBufferGetDataBuffer.argtypes = [ctypes.c_void_p]
    lib.CMSampleBufferGetNumSamples.restype = ctypes.c_long
    lib.CMSampleBufferGetNumSamples.argtypes = [ctypes.c_void_p]
    lib.CMSampleBufferGetFormatDescription.restype = ctypes.c_void_p
    lib.CMSampleBufferGetFormatDescription.argtypes = [ctypes.c_void_p]
    lib.CMAudioFormatDescriptionGetStreamBasicDescription.restype = ctypes.POINTER(_ASBD)
    lib.CMAudioFormatDescriptionGetStreamBasicDescription.argtypes = [ctypes.c_void_p]
    lib.CMBlockBufferGetDataLength.restype = ctypes.c_size_t
    lib.CMBlockBufferGetDataLength.argtypes = [ctypes.c_void_p]
    lib.CMBlockBufferCopyDataBytes.restype = ctypes.c_int32
    lib.CMBlockBufferCopyDataBytes.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_void_p]
    _cm = lib
    return lib


def _raw_pointer(obj) -> int | None:
    """取出 pyobjc 包装对象背后的 C 指针。"""
    if obj is None:
        return None
    p = getattr(obj, "__pointer__", None)
    if isinstance(p, int):
        return p
    try:
        import objc

        return int(objc.pyobjc_id(obj))
    except Exception:
        pass
    try:
        return int(obj.__c_void_p__().value)
    except Exception:
        return None


def _sample_buffer_to_mono(sbuf) -> tuple[np.ndarray, int] | None:
    ptr = _raw_pointer(sbuf)
    if not ptr:
        return None
    cm = _coremedia()
    fmt = cm.CMSampleBufferGetFormatDescription(ptr)
    if not fmt:
        return None
    asbd_p = cm.CMAudioFormatDescriptionGetStreamBasicDescription(fmt)
    if not asbd_p:
        return None
    asbd = asbd_p.contents
    sr = int(asbd.mSampleRate) or 48000
    ch = max(1, int(asbd.mChannelsPerFrame))
    is_float = bool(asbd.mFormatFlags & _K_FLAG_IS_FLOAT)
    non_interleaved = bool(asbd.mFormatFlags & _K_FLAG_NON_INTERLEAVED)
    bits = int(asbd.mBitsPerChannel) or 32

    block = cm.CMSampleBufferGetDataBuffer(ptr)
    if not block:
        return None
    length = int(cm.CMBlockBufferGetDataLength(block))
    if length <= 0:
        return None
    raw = ctypes.create_string_buffer(length)
    if cm.CMBlockBufferCopyDataBytes(block, 0, length, raw) != 0:
        return None

    if is_float and bits == 32:
        arr = np.frombuffer(raw.raw, dtype=np.float32)
    elif bits == 16:
        arr = np.frombuffer(raw.raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif bits == 32:
        arr = np.frombuffer(raw.raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        return None

    frames = len(arr) // ch
    if frames <= 0:
        return None
    arr = arr[: frames * ch]
    if ch == 1:
        mono = arr
    elif non_interleaved:
        mono = arr.reshape(ch, frames).mean(axis=0)
    else:
        mono = arr.reshape(frames, ch).mean(axis=1)
    return np.ascontiguousarray(mono, dtype=np.float32), sr


# --------------------------------------------------------------------------- #
# Objective-C 委托类（全局只能定义一次）
# --------------------------------------------------------------------------- #
_classes: tuple | None = None


def _objc_classes():
    global _classes
    if _classes is not None:
        return _classes

    import objc
    from Foundation import NSObject
    import ScreenCaptureKit  # noqa: F401  确保协议已注册

    def _proto(name):
        try:
            return [objc.protocolNamed(name)]
        except Exception:
            return []

    class PixmobSCAudioOutput(NSObject, protocols=_proto("SCStreamOutput")):
        def stream_didOutputSampleBuffer_ofType_(self, stream, sbuf, output_type):
            if output_type != _SC_OUTPUT_AUDIO:
                return
            handler = getattr(self, "py_handler", None)
            if handler is None:
                return
            try:
                res = _sample_buffer_to_mono(sbuf)
            except Exception:
                res = None
            if res is not None:
                handler(*res)

    class PixmobSCStreamDelegate(NSObject, protocols=_proto("SCStreamDelegate")):
        def stream_didStopWithError_(self, stream, error):
            handler = getattr(self, "py_on_stop", None)
            if handler is not None:
                handler(str(error.localizedDescription()) if error is not None else "未知错误")

    _classes = (PixmobSCAudioOutput, PixmobSCStreamDelegate)
    return _classes


# --------------------------------------------------------------------------- #
# 采集器
# --------------------------------------------------------------------------- #
class MacSystemAudioCapturer:
    """用 ScreenCaptureKit 内录 macOS 系统输出声音。接口与其他采集器一致。"""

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
        self._lock = threading.Lock()
        self._stream = None
        self._output = None
        self._delegate = None
        self._queue = None
        self._generation = 0

    # 在后台线程里启动，避免首次弹权限框时卡住界面
    def start(self) -> None:
        self.stop()
        with self._lock:
            self._generation += 1
            gen = self._generation
        threading.Thread(target=self._start_worker, args=(gen,), daemon=True).start()

    def _fail(self, msg: str) -> None:
        if self._on_error:
            self._on_error(msg)

    def _start_worker(self, gen: int) -> None:
        try:
            self._start_blocking(gen)
        except Exception as exc:
            self._fail(f"系统内录启动失败：{exc}\n\n{PERMISSION_HINT}")

    def _start_blocking(self, gen: int) -> None:
        if not is_available():
            self._fail("系统内录需要 macOS 13 及以上，并安装 pyobjc-framework-ScreenCaptureKit。")
            return

        from ScreenCaptureKit import (
            SCContentFilter,
            SCShareableContent,
            SCStream,
            SCStreamConfiguration,
        )

        out_cls, delegate_cls = _objc_classes()

        # 1. 取可共享内容（首次会触发系统权限请求）
        got = threading.Event()
        box: dict = {}

        def _content_handler(content, error):
            box["content"] = content
            box["error"] = error
            got.set()

        SCShareableContent.getShareableContentWithCompletionHandler_(_content_handler)
        if not got.wait(15):
            self._fail(f"等待系统授权超时。\n\n{PERMISSION_HINT}")
            return
        if box.get("error") is not None or box.get("content") is None:
            err = box.get("error")
            desc = str(err.localizedDescription()) if err is not None else "无法获取屏幕内容"
            self._fail(f"没有系统录音权限：{desc}\n\n{PERMISSION_HINT}")
            return
        displays = list(box["content"].displays() or [])
        if not displays:
            self._fail("未找到可用显示器，无法建立系统内录。")
            return

        # 2. 配置：只要音频，视频压到最小
        cfg = SCStreamConfiguration.alloc().init()
        cfg.setCapturesAudio_(True)
        cfg.setExcludesCurrentProcessAudio_(True)
        cfg.setSampleRate_(48000)
        cfg.setChannelCount_(2)
        cfg.setWidth_(2)
        cfg.setHeight_(2)
        cfg.setQueueDepth_(3)
        try:
            from CoreMedia import CMTimeMake

            cfg.setMinimumFrameInterval_(CMTimeMake(1, 1))
        except Exception:
            pass

        content_filter = SCContentFilter.alloc().initWithDisplay_excludingWindows_(displays[0], [])

        output = out_cls.alloc().init()
        output.py_handler = self._on_samples
        delegate = delegate_cls.alloc().init()
        delegate.py_on_stop = lambda msg: self._on_stream_stopped(gen, msg)

        stream = SCStream.alloc().initWithFilter_configuration_delegate_(content_filter, cfg, delegate)

        queue = None
        try:
            import dispatch

            queue = dispatch.dispatch_queue_create(b"com.pixmob.encore.audio", None)
        except Exception:
            queue = None

        for out_type in (_SC_OUTPUT_AUDIO, _SC_OUTPUT_SCREEN):
            res = stream.addStreamOutput_type_sampleHandlerQueue_error_(output, out_type, queue, None)
            ok, err = res if isinstance(res, tuple) else (res, None)
            if not ok and out_type == _SC_OUTPUT_AUDIO:
                self._fail(f"无法添加音频输出：{err}")
                return

        # 3. 启动
        started = threading.Event()
        start_box: dict = {}

        def _start_handler(error):
            start_box["error"] = error
            started.set()

        stream.startCaptureWithCompletionHandler_(_start_handler)
        if not started.wait(10):
            self._fail("启动系统内录超时。")
            return
        if start_box.get("error") is not None:
            desc = str(start_box["error"].localizedDescription())
            self._fail(f"启动系统内录失败：{desc}\n\n{PERMISSION_HINT}")
            return

        with self._lock:
            if gen != self._generation:  # 启动过程中已被 stop()
                self._stop_stream(stream, output)
                return
            self._stream, self._output, self._delegate, self._queue = stream, output, delegate, queue

        if self._on_started:
            self._on_started("系统声音 (ScreenCaptureKit 内录)", 48000, 2)

    def _on_stream_stopped(self, gen: int, msg: str) -> None:
        with self._lock:
            if gen != self._generation or self._stream is None:
                return
            self._stream = None
        self._fail(f"系统内录被中断：{msg}")

    @staticmethod
    def _stop_stream(stream, output) -> None:
        if output is not None:
            output.py_handler = None
        done = threading.Event()
        try:
            stream.stopCaptureWithCompletionHandler_(lambda error: done.set())
            done.wait(2)
        except Exception:
            pass

    def stop(self) -> None:
        with self._lock:
            self._generation += 1
            stream, output = self._stream, self._output
            self._stream = self._output = self._delegate = self._queue = None
        if stream is not None:
            self._stop_stream(stream, output)
