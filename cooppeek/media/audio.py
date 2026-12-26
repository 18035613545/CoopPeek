# -*- coding: utf-8 -*-
"""音频采集（Windows WASAPI 环回）、Opus 编解码（PyAV）与 PySide6 播放引擎。"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

import numpy as np

from cooppeek.core.constants import (
    AUDIO_BITRATE_BPS,
    AUDIO_CHANNELS,
    AUDIO_FRAME_SAMPLES,
    AUDIO_SAMPLE_RATE,
    CODEC_OPUS,
)
from cooppeek.core.logging import get_logger
from cooppeek.protocol.framing import SeqCounter, pack_audio

try:
    import av as _av
except Exception:  # pragma: no cover - 无 PyAV 时的软回退
    _av = None  # type: ignore[assignment]

#: 单帧 20 ms 48 kHz 立体声 int16 PCM 字节数（960 * 2 * 2 = 3840）。
PCM_FRAME_BYTES = AUDIO_FRAME_SAMPLES * AUDIO_CHANNELS * 2
#: 观看端抖动缓冲默认上限（10 帧 = 200 ms）与起播预缓冲（2 帧 = 40 ms）。
DEFAULT_JITTER_MAX_FRAMES = 10
DEFAULT_JITTER_PREFILL_FRAMES = 2


@runtime_checkable
class AudioCaptureSource(Protocol):
    """音频 PCM 采集源协议（支持 WASAPI 实机与测试替身注入）。"""

    @property
    def available(self) -> bool: ...

    def read_pcm(self, timeout_s: float = 0.02) -> bytes | None: ...

    def close(self) -> None: ...


def scale_pcm_s16(pcm: bytes, volume: float, muted: bool) -> bytes:
    """对 16-bit 小端交错 PCM 应用静音与线性音量缩放。"""
    if not pcm:
        return b""
    vol = 0.0 if muted else max(0.0, min(1.0, float(volume)))
    if vol <= 0.0:
        return bytes(len(pcm))
    if vol >= 0.999:
        return pcm
    nbytes = len(pcm) - (len(pcm) % 2)
    if nbytes <= 0:
        return b""
    samples = np.frombuffer(pcm[:nbytes], dtype="<i2").astype(np.float32)
    scaled = np.clip(np.rint(samples * vol), -32768.0, 32767.0).astype("<i2")
    return scaled.tobytes()


class OpusEncoder:
    """基于内置 PyAV libopus 的 48 kHz 立体声 20 ms 音频编码器。"""

    def __init__(
        self,
        sample_rate: int = AUDIO_SAMPLE_RATE,
        channels: int = AUDIO_CHANNELS,
        bitrate: int = AUDIO_BITRATE_BPS,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.channels = int(channels)
        self.bitrate = max(16_000, min(128_000, int(bitrate)))
        self.codec_id = CODEC_OPUS
        self._ctx: Any = None
        self._buf = bytearray()
        self._pts = 0
        self._frame_bytes = AUDIO_FRAME_SAMPLES * self.channels * 2
        self._open()

    @property
    def available(self) -> bool:
        return self._ctx is not None

    def _open(self) -> None:
        if _av is None:
            return
        try:
            ctx = _av.CodecContext.create("libopus", "w")
            ctx.sample_rate = self.sample_rate
            ctx.layout = "stereo" if self.channels == 2 else "mono"
            ctx.format = "s16"
            ctx.bit_rate = self.bitrate
            ctx.options = {"application": "lowdelay"}
            ctx.open()
            self._ctx = ctx
        except Exception as exc:
            get_logger().warning("Opus 编码器初始化失败（音频功能已降级禁用）: %s", exc)
            self._ctx = None

    def encode(self, pcm_s16: bytes) -> list[bytes]:
        """输入任意长度 48 kHz 立体声 s16 PCM，按 20 ms 帧切分并返回 Opus 包列表。"""
        if self._ctx is None or not pcm_s16:
            return []
        self._buf.extend(pcm_s16)
        out: list[bytes] = []
        while len(self._buf) >= self._frame_bytes:
            chunk = bytes(self._buf[: self._frame_bytes])
            del self._buf[: self._frame_bytes]
            try:
                arr = np.frombuffer(chunk, dtype="<i2").reshape(1, -1)
                frame = _av.AudioFrame.from_ndarray(
                    arr,
                    format="s16",
                    layout="stereo" if self.channels == 2 else "mono",
                )
                frame.sample_rate = self.sample_rate
                frame.pts = self._pts
                self._pts += AUDIO_FRAME_SAMPLES
                for pkt in self._ctx.encode(frame):
                    raw = bytes(pkt)
                    if raw:
                        out.append(raw)
            except Exception as exc:
                get_logger().debug("Opus 编码异常（已跳过当前帧）: %s", exc)
        return out

    def reset(self) -> None:
        self._buf.clear()
        self._pts = 0

    def close(self) -> None:
        self._buf.clear()
        ctx, self._ctx = self._ctx, None
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass


class OpusDecoder:
    """基于内置 PyAV libopus 的 48 kHz 立体声音频解码器。"""

    def __init__(
        self,
        sample_rate: int = AUDIO_SAMPLE_RATE,
        channels: int = AUDIO_CHANNELS,
        *,
        lazy: bool = False,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.channels = int(channels)
        self._lazy = bool(lazy)
        self._init_attempted = False
        self._ctx: Any = None
        self._resampler: Any = None
        if not self._lazy:
            self._open()

    @property
    def available(self) -> bool:
        if self._ctx is None and self._lazy and not self._init_attempted:
            self._open()
        return self._ctx is not None

    def _open(self) -> None:
        self._init_attempted = True
        if _av is None:
            return
        try:
            ctx = _av.CodecContext.create("libopus", "r")
            ctx.sample_rate = self.sample_rate
            ctx.layout = "stereo" if self.channels == 2 else "mono"
            ctx.open()
            self._ctx = ctx
            self._resampler = _av.AudioResampler(
                format="s16",
                layout="stereo" if self.channels == 2 else "mono",
                rate=self.sample_rate,
            )
        except Exception as exc:
            get_logger().warning("Opus 解码器初始化失败（音频播放不可用）: %s", exc)
            self._ctx = None
            self._resampler = None

    def decode(self, opus_bytes: bytes) -> bytes | None:
        """解码单个 Opus 包并返回 48 kHz 立体声 s16 PCM 字节。"""
        if not opus_bytes:
            return None
        if self._ctx is None and self._lazy and not self._init_attempted:
            self._open()
        if self._ctx is None:
            return None
        try:
            frames = self._ctx.decode(_av.Packet(opus_bytes))
            if not frames:
                return None
            chunks: list[bytes] = []
            for frame in frames:
                if self._resampler is not None:
                    for resampled in self._resampler.resample(frame):
                        chunks.append(resampled.to_ndarray().astype("<i2", copy=False).tobytes())
                else:
                    chunks.append(frame.to_ndarray().astype("<i2", copy=False).tobytes())
            return b"".join(chunks) if chunks else None
        except Exception as exc:
            get_logger().debug("Opus 解码异常（已跳过当前包）: %s", exc)
            return None

    def reset(self) -> None:
        """切源或断线时重建解码器状态，防止残留前一个声源的回声。"""
        self.close()
        if self._lazy:
            self._init_attempted = False
        else:
            self._open()

    def close(self) -> None:
        self._init_attempted = True
        ctx, self._ctx = self._ctx, None
        self._resampler = None
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass


# ------------------------- Windows WASAPI Loopback 采集 -------------------------


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _make_guid(d1: int, d2: int, d3: int, d4: tuple[int, ...]) -> _GUID:
    return _GUID(d1, d2, d3, (ctypes.c_ubyte * 8)(*d4))


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", ctypes.c_uint16),
        ("nChannels", ctypes.c_uint16),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_uint16),
        ("wBitsPerSample", ctypes.c_uint16),
        ("cbSize", ctypes.c_uint16),
    ]


class _WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _fields_ = [
        ("Format", _WAVEFORMATEX),
        ("wValidBitsPerSample", ctypes.c_uint16),
        ("dwChannelMask", ctypes.c_uint32),
        ("SubFormat", _GUID),
    ]


_CLSID_MMDEVICE_ENUMERATOR = _make_guid(
    0xBCDE0395, 0xE52F, 0x467C, (0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E)
)
_IID_IMMDEVICE_ENUMERATOR = _make_guid(
    0xA95664D2, 0x9614, 0x4F35, (0xA7, 0x46, 0xDE, 0x8D, 0xB6, 0x36, 0x17, 0xE6)
)
_IID_IAUDIO_CLIENT = _make_guid(
    0x1CB9AD4C, 0xDBFA, 0x4C32, (0xB1, 0x78, 0xC2, 0xF5, 0x68, 0xA7, 0x03, 0xB2)
)
_IID_IAUDIO_CAPTURE_CLIENT = _make_guid(
    0xC8ADBD64, 0xE71E, 0x48A0, (0xA4, 0xDE, 0x18, 0x5C, 0x39, 0x5C, 0xD3, 0x17)
)
_KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = _make_guid(
    0x00000003, 0x0000, 0x0010, (0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71)
)
_WAVE_FORMAT_PCM = 0x0001
_WAVE_FORMAT_IEEE_FLOAT = 0x0003
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE
_CLSCTX_ALL = 23
_E_RENDER = 0
_E_CONSOLE = 0
_AUDCLNT_SHAREMODE_SHARED = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_BUFFERFLAGS_SILENT = 0x2
_COINIT_MULTITHREADED = 0x0


def _vtable_call(
    ptr: ctypes.c_void_p,
    index: int,
    restype: Any,
    argtypes: tuple[Any, ...],
    *args: Any,
) -> Any:
    """按 COM 接口虚函数表索引调用成员函数。"""
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn_type = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)  # type: ignore[attr-defined]
    fn = fn_type(vtable[index])
    return fn(ptr, *args)


def _com_release(ptr: ctypes.c_void_p | None) -> None:
    if ptr is not None and ptr.value:
        try:
            _vtable_call(ptr, 2, ctypes.c_ulong, ())
        except Exception:
            pass


def _resample_to_48k_stereo_s16(
    raw: bytes,
    src_rate: int,
    src_channels: int,
    is_float: bool,
    bits_per_sample: int,
) -> bytes:
    """将设备原生混合格式 PCM 重采样并转换为 48 kHz 立体声 int16 PCM。"""
    if not raw or src_channels <= 0 or src_rate <= 0:
        return b""
    if is_float and bits_per_sample == 32:
        arr = np.frombuffer(raw, dtype="<f4").reshape(-1, src_channels)
        data = np.clip(arr, -1.0, 1.0)
    elif bits_per_sample == 16:
        arr_i16 = np.frombuffer(raw, dtype="<i2").reshape(-1, src_channels)
        data = arr_i16.astype(np.float32) / 32768.0
    elif bits_per_sample == 32:
        arr_i32 = np.frombuffer(raw, dtype="<i4").reshape(-1, src_channels)
        data = arr_i32.astype(np.float32) / 2147483648.0
    else:
        return b""

    if data.shape[0] == 0:
        return b""

    # 通道归一至立体声
    if src_channels == 1:
        stereo = np.repeat(data, 2, axis=1)
    elif src_channels == 2:
        stereo = data
    else:
        stereo = data[:, :2]

    # 采样率归一至 48 kHz
    if src_rate != AUDIO_SAMPLE_RATE:
        n_in = stereo.shape[0]
        n_out = max(1, int(round(n_in * AUDIO_SAMPLE_RATE / float(src_rate))))
        x_old = np.linspace(0.0, 1.0, n_in, endpoint=False)
        x_new = np.linspace(0.0, 1.0, n_out, endpoint=False)
        left = np.interp(x_new, x_old, stereo[:, 0])
        right = np.interp(x_new, x_old, stereo[:, 1])
        stereo = np.stack((left, right), axis=1).astype(np.float32)

    s16 = np.clip(np.rint(stereo * 32767.0), -32768.0, 32767.0).astype("<i2")
    return s16.tobytes()


class WasapiLoopbackCapture:
    """Windows 默认输出设备 WASAPI 环回采集器；无设备或非 Windows 时软降级。"""

    def __init__(self) -> None:
        self._available = False
        self._co_init = False
        self._enumerator: ctypes.c_void_p | None = None
        self._device: ctypes.c_void_p | None = None
        self._audio_client: ctypes.c_void_p | None = None
        self._capture_client: ctypes.c_void_p | None = None
        self._src_rate = AUDIO_SAMPLE_RATE
        self._src_channels = AUDIO_CHANNELS
        self._src_bits = 32
        self._src_is_float = True
        self._block_align = 8
        self._open()

    @property
    def available(self) -> bool:
        return self._available

    def _open(self) -> None:
        if sys.platform != "win32":
            return
        ole32: Any = None
        mix_ptr = ctypes.c_void_p()
        try:
            ole32 = ctypes.oledll.ole32  # type: ignore[attr-defined]
            hr = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
            # S_OK (0) / S_FALSE (1) 表示成功；RPC_E_CHANGED_MODE 表示线程已初始化 COM
            if hr in (0, 1):
                self._co_init = True

            enum_ptr = ctypes.c_void_p()
            hr = ole32.CoCreateInstance(
                ctypes.byref(_CLSID_MMDEVICE_ENUMERATOR),
                None,
                _CLSCTX_ALL,
                ctypes.byref(_IID_IMMDEVICE_ENUMERATOR),
                ctypes.byref(enum_ptr),
            )
            if hr != 0 or not enum_ptr.value:
                raise OSError(
                    "CoCreateInstance(MMDeviceEnumerator) 失败: 0x%08X" % (hr & 0xFFFFFFFF)
                )
            self._enumerator = enum_ptr

            dev_ptr = ctypes.c_void_p()
            hr = _vtable_call(
                enum_ptr,
                4,  # IMMDeviceEnumerator::GetDefaultAudioEndpoint
                ctypes.c_long,
                (ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)),
                _E_RENDER,
                _E_CONSOLE,
                ctypes.byref(dev_ptr),
            )
            if hr != 0 or not dev_ptr.value:
                raise OSError("未找到默认音频输出设备: 0x%08X" % (hr & 0xFFFFFFFF))
            self._device = dev_ptr

            client_ptr = ctypes.c_void_p()
            hr = _vtable_call(
                dev_ptr,
                3,  # IMMDevice::Activate
                ctypes.c_long,
                (
                    ctypes.POINTER(_GUID),
                    ctypes.c_uint32,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_void_p),
                ),
                ctypes.byref(_IID_IAUDIO_CLIENT),
                _CLSCTX_ALL,
                None,
                ctypes.byref(client_ptr),
            )
            if hr != 0 or not client_ptr.value:
                raise OSError("IMMDevice::Activate(IAudioClient) 失败: 0x%08X" % (hr & 0xFFFFFFFF))
            self._audio_client = client_ptr

            hr = _vtable_call(
                client_ptr,
                8,  # IAudioClient::GetMixFormat
                ctypes.c_long,
                (ctypes.POINTER(ctypes.c_void_p),),
                ctypes.byref(mix_ptr),
            )
            if hr != 0 or not mix_ptr.value:
                raise OSError("IAudioClient::GetMixFormat 失败: 0x%08X" % (hr & 0xFFFFFFFF))

            wf = ctypes.cast(mix_ptr, ctypes.POINTER(_WAVEFORMATEX)).contents
            self._src_rate = int(wf.nSamplesPerSec) or AUDIO_SAMPLE_RATE
            self._src_channels = int(wf.nChannels) or AUDIO_CHANNELS
            self._src_bits = int(wf.wBitsPerSample) or 32
            self._block_align = int(wf.nBlockAlign) or (self._src_channels * (self._src_bits // 8))
            if wf.wFormatTag == _WAVE_FORMAT_IEEE_FLOAT:
                self._src_is_float = True
            elif wf.wFormatTag == _WAVE_FORMAT_EXTENSIBLE:
                wfx = ctypes.cast(mix_ptr, ctypes.POINTER(_WAVEFORMATEXTENSIBLE)).contents
                self._src_is_float = (
                    wfx.SubFormat.Data1 == _KSDATAFORMAT_SUBTYPE_IEEE_FLOAT.Data1
                    and wfx.SubFormat.Data2 == _KSDATAFORMAT_SUBTYPE_IEEE_FLOAT.Data2
                    and wfx.SubFormat.Data3 == _KSDATAFORMAT_SUBTYPE_IEEE_FLOAT.Data3
                )
            else:
                self._src_is_float = False

            # 缓冲时长 100 ms（100ns 单位 = 1_000_000）
            hr = _vtable_call(
                client_ptr,
                3,  # IAudioClient::Initialize
                ctypes.c_long,
                (
                    ctypes.c_uint32,
                    ctypes.c_uint32,
                    ctypes.c_int64,
                    ctypes.c_int64,
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                ),
                _AUDCLNT_SHAREMODE_SHARED,
                _AUDCLNT_STREAMFLAGS_LOOPBACK,
                1_000_000,
                0,
                mix_ptr,
                None,
            )
            if hr != 0:
                raise OSError("IAudioClient::Initialize(LOOPBACK) 失败: 0x%08X" % (hr & 0xFFFFFFFF))

            cap_ptr = ctypes.c_void_p()
            hr = _vtable_call(
                client_ptr,
                14,  # IAudioClient::GetService
                ctypes.c_long,
                (ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)),
                ctypes.byref(_IID_IAUDIO_CAPTURE_CLIENT),
                ctypes.byref(cap_ptr),
            )
            if hr != 0 or not cap_ptr.value:
                raise OSError(
                    "IAudioClient::GetService(IAudioCaptureClient) 失败: 0x%08X" % (hr & 0xFFFFFFFF)
                )
            self._capture_client = cap_ptr

            hr = _vtable_call(client_ptr, 10, ctypes.c_long, ())  # IAudioClient::Start
            if hr != 0:
                raise OSError("IAudioClient::Start 失败: 0x%08X" % (hr & 0xFFFFFFFF))

            self._available = True
            get_logger().info(
                "WASAPI 环回采集已启动（%d Hz，%d 声道，%d-bit %s）",
                self._src_rate,
                self._src_channels,
                self._src_bits,
                "float" if self._src_is_float else "pcm",
            )
        except Exception as exc:
            get_logger().warning("WASAPI 环回音频采集不可用（已保持纯画面共享）: %s", exc)
            self.close()
        finally:
            if ole32 is not None and mix_ptr.value:
                try:
                    ole32.CoTaskMemFree(mix_ptr)
                except Exception:
                    pass

    def read_pcm(self, timeout_s: float = 0.02) -> bytes | None:
        """读取一段已就绪的系统音频并转换为 48 kHz 立体声 int16 PCM；无新数据时等待并返回 None。"""
        if not self._available or self._capture_client is None:
            return None
        chunks: list[bytes] = []
        try:
            pkt_len = ctypes.c_uint32(0)
            hr = _vtable_call(
                self._capture_client,
                5,  # IAudioCaptureClient::GetNextPacketSize
                ctypes.c_long,
                (ctypes.POINTER(ctypes.c_uint32),),
                ctypes.byref(pkt_len),
            )
            if hr != 0:
                self._available = False
                return None
            if pkt_len.value == 0:
                if timeout_s > 0:
                    time.sleep(min(timeout_s, 0.02))
                return None

            while pkt_len.value > 0:
                data_ptr = ctypes.c_void_p()
                num_frames = ctypes.c_uint32(0)
                flags = ctypes.c_uint32(0)
                hr = _vtable_call(
                    self._capture_client,
                    3,  # IAudioCaptureClient::GetBuffer
                    ctypes.c_long,
                    (
                        ctypes.POINTER(ctypes.c_void_p),
                        ctypes.POINTER(ctypes.c_uint32),
                        ctypes.POINTER(ctypes.c_uint32),
                        ctypes.c_void_p,
                        ctypes.c_void_p,
                    ),
                    ctypes.byref(data_ptr),
                    ctypes.byref(num_frames),
                    ctypes.byref(flags),
                    None,
                    None,
                )
                if hr != 0:
                    self._available = False
                    break
                n_frames = int(num_frames.value)
                try:
                    if n_frames > 0:
                        if flags.value & _AUDCLNT_BUFFERFLAGS_SILENT or not data_ptr.value:
                            n_out = max(
                                1, int(round(n_frames * AUDIO_SAMPLE_RATE / float(self._src_rate)))
                            )
                            chunks.append(bytes(n_out * AUDIO_CHANNELS * 2))
                        else:
                            nbytes = n_frames * self._block_align
                            raw = ctypes.string_at(data_ptr.value, nbytes)
                            pcm = _resample_to_48k_stereo_s16(
                                raw,
                                self._src_rate,
                                self._src_channels,
                                self._src_is_float,
                                self._src_bits,
                            )
                            if pcm:
                                chunks.append(pcm)
                finally:
                    _vtable_call(
                        self._capture_client,
                        4,  # IAudioCaptureClient::ReleaseBuffer
                        ctypes.c_long,
                        (ctypes.c_uint32,),
                        num_frames.value,
                    )
                pkt_len = ctypes.c_uint32(0)
                hr = _vtable_call(
                    self._capture_client,
                    5,
                    ctypes.c_long,
                    (ctypes.POINTER(ctypes.c_uint32),),
                    ctypes.byref(pkt_len),
                )
                if hr != 0:
                    break
        except Exception as exc:
            get_logger().warning("WASAPI 读取音频失败，已降级停用音频采集: %s", exc)
            self._available = False
            return None
        return b"".join(chunks) if chunks else None

    def close(self) -> None:
        self._available = False
        if self._audio_client is not None:
            try:
                _vtable_call(self._audio_client, 11, ctypes.c_long, ())  # IAudioClient::Stop
            except Exception:
                pass
        _com_release(self._capture_client)
        _com_release(self._audio_client)
        _com_release(self._device)
        _com_release(self._enumerator)
        self._capture_client = None
        self._audio_client = None
        self._device = None
        self._enumerator = None
        if self._co_init and sys.platform == "win32":
            self._co_init = False
            try:
                ctypes.oledll.ole32.CoUninitialize()  # type: ignore[attr-defined]
            except Exception:
                pass


class AudioCapturePipeline:
    """采集 → Opus 20 ms 编码 → CP03 MSG_AUDIO 封包流水线（支持注入采集源）。"""

    def __init__(
        self,
        *,
        bitrate: int = AUDIO_BITRATE_BPS,
        capture: AudioCaptureSource | None = None,
        capture_factory: Callable[[], AudioCaptureSource] | None = None,
    ) -> None:
        self._encoder = OpusEncoder(bitrate=bitrate)
        self._seq = SeqCounter()
        self._owned_capture = capture is None
        if capture is not None:
            self._capture: AudioCaptureSource | None = capture
        elif capture_factory is not None:
            self._capture = capture_factory()
        else:
            self._capture = WasapiLoopbackCapture()

    @property
    def available(self) -> bool:
        return (
            self._encoder.available and self._capture is not None and bool(self._capture.available)
        )

    def poll_packets(self, timeout_s: float = 0.02) -> list[bytes]:
        """拉取一轮 PCM 并编码封包为 MSG_AUDIO 完整线消息列表。"""
        if not self.available or self._capture is None:
            return []
        pcm = self._capture.read_pcm(timeout_s=timeout_s)
        if not pcm:
            return []
        ts_us = time.time_ns() // 1000
        packets: list[bytes] = []
        for opus_raw in self._encoder.encode(pcm):
            packets.append(pack_audio(opus_raw, ts=ts_us, codec=CODEC_OPUS, seq=self._seq.next()))
            ts_us += 20_000
        return packets

    def close(self) -> None:
        self._encoder.close()
        cap, self._capture = self._capture, None
        if cap is not None and self._owned_capture:
            try:
                cap.close()
            except Exception:
                pass


# ------------------------- PySide6 QAudioSink 播放器 -------------------------


class AudioPlayer:
    """观看端音频播放器：基于 PySide6 QAudioSink，内置有界抖动缓冲、音量与静音控制。

    在无音频输出设备（如 CI 离屏环境）或 QtMultimedia 不可用时自动软降级，
    仍保持抖动缓冲、静音与音量状态一致且不抛异常。
    """

    def __init__(
        self,
        *,
        sample_rate: int = AUDIO_SAMPLE_RATE,
        channels: int = AUDIO_CHANNELS,
        max_jitter_frames: int = DEFAULT_JITTER_MAX_FRAMES,
        prefill_frames: int = DEFAULT_JITTER_PREFILL_FRAMES,
        muted: bool = False,
        volume: float = 1.0,
        sink_factory: Callable[[int, int], tuple[Any, Any]] | None = None,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.channels = int(channels)
        self._max_frames = max(1, int(max_jitter_frames))
        self._prefill_frames = max(1, min(self._max_frames, int(prefill_frames)))
        self._lock = threading.Lock()
        self._muted = bool(muted)
        self._volume = max(0.0, min(1.0, float(volume)))
        self._jitter: deque[bytes] = deque()
        self._started_playback = False
        self._sink_factory = sink_factory
        self._sink: Any = None
        self._io_dev: Any = None
        self._sink_initialized = False
        self._closed = False
        self.dropped_frames = 0
        self.played_frames = 0

    @property
    def muted(self) -> bool:
        with self._lock:
            return self._muted

    @property
    def volume(self) -> float:
        with self._lock:
            return self._volume

    @property
    def buffered_frames(self) -> int:
        with self._lock:
            return len(self._jitter)

    def _ensure_sink_locked(self) -> bool:
        if self._closed:
            return False
        if self._sink_initialized:
            return self._io_dev is not None
        self._sink_initialized = True
        if self._sink_factory is not None:
            try:
                self._sink, self._io_dev = self._sink_factory(self.sample_rate, self.channels)
                if self._sink is not None and hasattr(self._sink, "setVolume"):
                    self._sink.setVolume(0.0 if self._muted else self._volume)
                return self._io_dev is not None
            except Exception as exc:
                get_logger().warning("自定义音频输出初始化失败: %s", exc)
                self._sink = None
                self._io_dev = None
                return False
        try:
            from PySide6.QtMultimedia import QAudioFormat, QAudioSink, QMediaDevices

            dev = QMediaDevices.defaultAudioOutput()
            if dev.isNull():
                return False
            fmt = QAudioFormat()
            fmt.setSampleRate(self.sample_rate)
            fmt.setChannelCount(self.channels)
            fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
            sink = QAudioSink(dev, fmt)
            sink.setBufferSize(PCM_FRAME_BYTES * self._max_frames)
            sink.setVolume(0.0 if self._muted else self._volume)
            io_dev = sink.start()
            if io_dev is None:
                sink.stop()
                return False
            self._sink = sink
            self._io_dev = io_dev
            return True
        except Exception as exc:
            get_logger().debug("PySide6 QAudioSink 不可用（静音兜底）: %s", exc)
            self._sink = None
            self._io_dev = None
            return False

    def set_muted(self, muted: bool) -> None:
        with self._lock:
            self._muted = bool(muted)
            if self._sink is not None and hasattr(self._sink, "setVolume"):
                try:
                    self._sink.setVolume(0.0 if self._muted else self._volume)
                except Exception:
                    pass

    def set_volume(self, volume: float) -> None:
        with self._lock:
            self._volume = max(0.0, min(1.0, float(volume)))
            if self._sink is not None and hasattr(self._sink, "setVolume"):
                try:
                    self._sink.setVolume(0.0 if self._muted else self._volume)
                except Exception:
                    pass

    def push_pcm(self, pcm_s16: bytes) -> bool:
        """写入一帧解码后的 48 kHz 立体声 s16 PCM，并按抖动缓冲策略冲刷到 QAudioSink。"""
        if not pcm_s16:
            return False
        with self._lock:
            if self._closed:
                return False
            while len(self._jitter) >= self._max_frames:
                self._jitter.popleft()
                self.dropped_frames += 1
            self._jitter.append(pcm_s16)
            if not self._started_playback and len(self._jitter) < self._prefill_frames:
                return True
            self._started_playback = True
            has_sink = self._ensure_sink_locked()
            if not has_sink or self._io_dev is None:
                # 无音频输出设备时也保持有界缓冲不溢出
                return True
            while self._jitter:
                frame = self._jitter.popleft()
                scaled = scale_pcm_s16(frame, self._volume, self._muted)
                try:
                    self._io_dev.write(scaled)
                    self.played_frames += 1
                except Exception as exc:
                    get_logger().debug("写入音频设备失败: %s", exc)
                    break
            return True

    def flush(self) -> None:
        """切源或停播时立即清空抖动缓冲与底层播放缓冲，杜绝旧源残音。"""
        with self._lock:
            self._jitter.clear()
            self._started_playback = False
            if self._sink is not None:
                try:
                    self._sink.reset()
                    self._io_dev = self._sink.start()
                    if hasattr(self._sink, "setVolume"):
                        self._sink.setVolume(0.0 if self._muted else self._volume)
                except Exception:
                    self._sink = None
                    self._io_dev = None
                    self._sink_initialized = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._jitter.clear()
            self._started_playback = False
            sink, self._sink = self._sink, None
            self._io_dev = None
            self._sink_initialized = False
        if sink is not None:
            try:
                sink.stop()
            except Exception:
                pass
