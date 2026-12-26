# -*- coding: utf-8 -*-
"""H.264/HEVC 视频编解码封装（PyAV/FFmpeg）：低延迟硬件编码优先、锁外重建与安全解码。"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from fractions import Fraction
from typing import Any, Literal, cast, overload

import numpy as np
from numpy.typing import NDArray

from cooppeek.core.constants import CODEC_H264, CODEC_HEVC
from cooppeek.core.logging import get_logger

try:
    import av
    import av.video.frame

    _AV_AVAILABLE = True
except Exception:
    av = cast(Any, None)
    _AV_AVAILABLE = False

FrameBGR = NDArray[np.uint8]

_NVENC_PRESET = "p5"
_QSV_PRESET = "veryfast"
_AMF_PRESET = "speed"
_X264_PRESET = "veryfast"
_X265_PRESET = "veryfast"

_NVENC_PRESETS = frozenset({"p1", "p2", "p3", "p4", "p5", "p6", "p7"})
_QSV_PRESETS = frozenset({"veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"})
_AMF_PRESETS = frozenset({"speed", "balanced", "quality"})
_SW_PRESETS = frozenset(
    {
        "ultrafast",
        "superfast",
        "veryfast",
        "faster",
        "fast",
        "medium",
        "slow",
        "slower",
        "veryslow",
        "placebo",
    }
)

_ENCODER_CHAIN: dict[str, list[str]] = {
    "auto": [
        "hevc_nvenc",
        "hevc_qsv",
        "hevc_amf",
        "h264_nvenc",
        "h264_qsv",
        "h264_amf",
        "libx265",
        "libx264",
    ],
    "nvenc": ["h264_nvenc", "libx264"],
    "qsv": ["h264_qsv", "libx264"],
    "amf": ["h264_amf", "libx264"],
    "x264": ["libx264"],
    "hevc": [
        "hevc_nvenc",
        "hevc_qsv",
        "hevc_amf",
        "libx265",
        "h264_nvenc",
        "h264_qsv",
        "h264_amf",
        "libx264",
    ],
}
CANONICAL_ENCODERS: tuple[str, ...] = ("auto", "nvenc", "qsv", "amf", "hevc", "x264", "jpeg")
_LEGACY_ENCODER_MAP: dict[str, str] = {
    "auto": "auto",
    "nvenc": "nvenc",
    "h264_nvenc": "nvenc",
    "qsv": "qsv",
    "h264_qsv": "qsv",
    "hevc_qsv": "qsv",
    "amf": "amf",
    "h264_amf": "amf",
    "hevc_amf": "amf",
    "hevc": "hevc",
    "hevc_nvenc": "hevc",
    "libx265": "hevc",
    "x264": "x264",
    "libx264": "x264",
    "jpeg": "jpeg",
}


def normalize_encoder_sel(value: Any) -> str:
    """将编码器配置项规范化为受支持的规范键，兼容旧版原始 FFmpeg 名称。"""
    raw = str(value or "").strip().lower()
    return _LEGACY_ENCODER_MAP.get(raw, "auto")


_CODEC_BY_NAME: dict[str, int] = {
    "hevc_nvenc": CODEC_HEVC,
    "hevc_qsv": CODEC_HEVC,
    "hevc_amf": CODEC_HEVC,
    "libx265": CODEC_HEVC,
    "h264_nvenc": CODEC_H264,
    "h264_qsv": CODEC_H264,
    "h264_amf": CODEC_H264,
    "libx264": CODEC_H264,
}

_ENCODE_FAIL_LIMIT = 10
_BITRATE_HYSTERESIS = 0.15
_HW_ENCODERS: frozenset[str] = frozenset(
    {"hevc_nvenc", "hevc_qsv", "hevc_amf", "h264_nvenc", "h264_qsv", "h264_amf"}
)
_FAILED_HW_ENCODERS: set[str] = set()
_FAILED_HW_LOCK = threading.Lock()
_WARNED_ONCE: set[str] = set()
_UNAVAILABLE_LOGGED: set[str] = set()


def log_note(msg: str) -> None:
    """低频编码器告警统一走全局日志，异常不外抛。"""
    try:
        get_logger().warning("%s", msg)
    except Exception:
        pass


def _warn_once(key: str, msg: str, *args: Any) -> None:
    if key in _WARNED_ONCE:
        return
    if len(_WARNED_ONCE) >= 32:
        _WARNED_ONCE.clear()
    _WARNED_ONCE.add(key)
    log_note((msg % args) if args else msg)


def _log_unavailable_once(name: str, exc: Exception) -> None:
    if name in _UNAVAILABLE_LOGGED:
        return
    _UNAVAILABLE_LOGGED.add(name)
    log_note("视频编码器 %s 不可用（%s）；候选链中将跳过" % (name, exc))


class VideoEncoder:
    """低延迟 H.264/HEVC 编码器：锁外构造新上下文、锁内微秒级切换、失败保留旧上下文。"""

    def __init__(
        self,
        width: int,
        height: int,
        fps: int,
        bitrate: int,
        keyint: int = 30,
        encoder_sel: str = "auto",
        preset: str = "",
    ) -> None:
        self._w = int(width)
        self._h = int(height)
        self._fps = max(1, int(fps))
        self._bitrate = int(bitrate)
        self._keyint = max(1, int(keyint))
        self._encoder_sel = normalize_encoder_sel(encoder_sel)
        self._preset = (preset or "").strip()
        self._ctx: Any = None
        self._lock = threading.RLock()
        self.name = ""
        self.keyframe_sent = 0
        self._last_bitrate = 0
        self._reconfiguring = False
        self._encode_failures = 0
        self._permafailed = False
        self._closed = False
        self._recreate(self._bitrate)

    def _pick_encoder(self) -> list[str]:
        if not _AV_AVAILABLE:
            _warn_once(
                "av-missing",
                "PyAV 不可用：视频编码禁用，将以 JPEG 逐帧上传。打包版请确认 collect_all('av')",
            )
            return []
        if self._encoder_sel == "jpeg":
            return []
        order = _ENCODER_CHAIN.get(self._encoder_sel, _ENCODER_CHAIN["auto"])
        if self.name and self.name in order:
            # 优先复用当前已正常工作的编码器，避免重建时重复探测其他候选
            order = [self.name, *(n for n in order if n != self.name)]
        with _FAILED_HW_LOCK:
            failed_hw = frozenset(_FAILED_HW_ENCODERS)
        usable: list[str] = []
        for name in order:
            if name in failed_hw:
                continue
            try:
                av.Codec(name, "w")
                usable.append(name)
            except Exception as exc:
                if name in _HW_ENCODERS:
                    with _FAILED_HW_LOCK:
                        _FAILED_HW_ENCODERS.add(name)
                _log_unavailable_once(name, exc)
        return usable

    def _resolve_preset(
        self, valid: frozenset[str], default: str, key_prefix: str, warn_msg: str
    ) -> str:
        """按编码器家族校验预设名；为空或不合法时告警一次并回退默认值。"""
        if not self._preset:
            return default
        if self._preset not in valid:
            _warn_once("%s-%s" % (key_prefix, self._preset), warn_msg, self._preset, default)
            return default
        return self._preset

    def _build_options(self, name: str, bitrate: int) -> dict[str, str]:
        """生成低延迟 VBR 编码选项，并按编码器家族校验 preset。"""
        b = max(64, int(bitrate))
        bufsize = max(128, int(b * 0.5))
        if name in ("h264_nvenc", "hevc_nvenc"):
            preset = self._resolve_preset(
                _NVENC_PRESETS,
                _NVENC_PRESET,
                "preset-mismatch-nvenc",
                "codec.preset=%r 不是 NVENC 预设，已改用默认 %s 以避免退回软件编码",
            )
            return {
                "preset": preset,
                "tune": "ull",
                "zerolatency": "1",
                "delay": "0",
                "repeat_headers": "1",
                "forced-idr": "1",
                "rc": "vbr",
                "b": str(b),
                "maxrate": str(int(b * 1.5)),
                "bufsize": str(b),
            }
        if name in ("h264_qsv", "hevc_qsv"):
            preset = self._resolve_preset(
                _QSV_PRESETS,
                _QSV_PRESET,
                "preset-mismatch-qsv",
                "codec.preset=%r 不是 QSV 预设，已改用默认 %s",
            )
            return {
                "preset": preset,
                "async_depth": "1",
                "look_ahead": "0",
                "bf": "0",
                "b": str(b),
                "maxrate": str(int(b * 1.5)),
                "bufsize": str(b),
            }
        if name in ("h264_amf", "hevc_amf"):
            quality = self._resolve_preset(
                _AMF_PRESETS,
                _AMF_PRESET,
                "preset-mismatch-amf",
                "codec.preset=%r 不是 AMF 预设，已改用默认 %s",
            )
            return {
                "usage": "ultralowlatency",
                "quality": quality,
                "rc": "vbr_latency",
                "header_insertion_mode": "idr",
                "b": str(b),
                "maxrate": str(int(b * 1.5)),
                "bufsize": str(b),
            }
        if name == "libx265":
            preset = self._resolve_preset(
                _SW_PRESETS,
                _X265_PRESET,
                "preset-mismatch-sw",
                "codec.preset=%r 不是软件编码预设，已改用默认 %s",
            )
            return {
                "preset": preset,
                "b": str(b),
                "maxrate": str(b),
                "bufsize": str(bufsize),
                # frame-threads=1 消除 libx265 默认 4 帧流水线缓冲延迟。
                "x265-params": (
                    "keyint=%d:min-keyint=%d:scenecut=0:bframes=0:rc-lookahead=0:frame-threads=1"
                    % (self._keyint, self._keyint)
                ),
            }
        preset = self._resolve_preset(
            _SW_PRESETS,
            _X264_PRESET,
            "preset-mismatch-sw",
            "codec.preset=%r 不是软件编码预设，已改用默认 %s",
        )
        return {
            "preset": preset,
            "tune": "zerolatency",
            "profile": "baseline",
            "b": str(b),
            "maxrate": str(b),
            "bufsize": str(bufsize),
            "x264-params": "keyint=%d:min-keyint=%d:scenecut=0:bframes=0"
            % (self._keyint, self._keyint),
        }

    def _create_ctx(self, name: str, bitrate: int) -> Any:
        ctx: Any = av.CodecContext.create(name, "w")
        ctx.width, ctx.height = self._w, self._h
        ctx.time_base = Fraction(1, self._fps)
        ctx.framerate = Fraction(self._fps, 1)
        ctx.pix_fmt = "yuv420p"
        ctx.gop_size = self._keyint
        try:
            ctx.max_b_frames = 0
        except Exception:
            pass
        ctx.options = self._build_options(name, bitrate)
        ctx.open()
        return ctx

    def _create_ctx_with(self, names: list[str], bitrate: int) -> tuple[Any, str]:
        """在锁外构造新上下文，避免 NVENC ~100ms 拆装卡住编码线程。"""
        for name in names:
            try:
                return self._create_ctx(name, bitrate), name
            except Exception as exc:
                # 仅缓存硬件编码器打开失败，避免无 GPU 主机重复探测 NVENC；软件编码器不永久缓存
                if name in _HW_ENCODERS:
                    with _FAILED_HW_LOCK:
                        _FAILED_HW_ENCODERS.add(name)
                log_note("视频编码器 %s 初始化失败: %s" % (name, exc))
        return None, ""

    def _install_ctx(self, ctx: Any, name: str, bitrate: int) -> Any:
        """原子替换上下文并返回被顶替的旧上下文，交由调用方在锁外释放。"""
        old, self._ctx = self._ctx, ctx
        self.name = name
        self._last_bitrate = int(bitrate)
        return old

    def _close_ctx(self) -> Any:
        """清空当前上下文并返回旧引用，交由调用方在锁外释放。"""
        old, self._ctx = self._ctx, None
        return old

    def _recreate(
        self,
        bitrate: int,
        keep_old_on_failure: bool = False,
        retired: list[Any] | None = None,
    ) -> bool:
        if self._permafailed or self._closed:
            return False
        ctx, name = self._create_ctx_with(self._pick_encoder(), bitrate)
        if ctx is None:
            if not keep_old_on_failure:
                old = self._close_ctx()
                if retired is not None and old is not None:
                    retired.append(old)
                self.name = ""
            return False
        old = self._install_ctx(ctx, name, bitrate)
        if retired is not None and old is not None:
            retired.append(old)
        return True

    @property
    def available(self) -> bool:
        with self._lock:
            return self._ctx is not None and not self._permafailed

    @property
    def bitrate(self) -> int:
        with self._lock:
            return self._last_bitrate

    @property
    def codec_id(self) -> int:
        with self._lock:
            return _CODEC_BY_NAME.get(self.name, CODEC_H264)

    def _reconfigure(
        self,
        prepare: Callable[[], int | bool],
        rollback: Callable[[], None] | None = None,
    ) -> bool:
        """锁外重建上下文的四阶段公共协议：锁内校验更新、锁外构造、失败回滚、锁内原子切换。"""
        with self._lock:
            if self._closed or self._permafailed or self._reconfiguring:
                return False
            result = prepare()
            if isinstance(result, bool):
                return result
            self._reconfiguring = True
            names = self._pick_encoder()
        try:
            ctx, name = self._create_ctx_with(names, result)
        finally:
            with self._lock:
                self._reconfiguring = False
        if ctx is None:
            if rollback is not None:
                with self._lock:
                    rollback()
            return False
        old: Any = None
        installed = False
        with self._lock:
            if not self._closed and not self._permafailed:
                old = self._install_ctx(ctx, name, result)
                installed = True
        # 严格在释放 self._lock 后丢弃旧/废弃上下文，避免 avcodec_free_context 阻塞编码线程
        if not installed:
            del ctx
            return False
        del old
        return True

    def set_fps(self, fps: int) -> bool:
        """锁外按新帧率重建上下文；失败自动回滚 _fps 以便后续重试。"""
        fps = max(1, int(fps))
        prev_fps = 0

        def _prepare() -> int | bool:
            nonlocal prev_fps
            if fps == self._fps:
                return True
            prev_fps, self._fps = self._fps, fps
            return self._last_bitrate

        return self._reconfigure(_prepare, lambda: setattr(self, "_fps", prev_fps))

    def set_size(self, width: int, height: int) -> bool:
        """锁外按新分辨率重建上下文；失败回滚尺寸并保留旧上下文继续出帧。"""
        width, height = int(width), int(height)
        prev = (0, 0)

        def _prepare() -> int | bool:
            nonlocal prev
            if self._ctx is None:
                return False
            if (width, height) == (self._ctx.width, self._ctx.height):
                return True
            prev, self._w, self._h = (self._w, self._h), width, height
            return self._last_bitrate

        def _rollback() -> None:
            self._w, self._h = prev

        return self._reconfigure(_prepare, _rollback)

    def set_bitrate(self, bps: int, hysteresis: float = _BITRATE_HYSTERESIS) -> bool:
        """码率变化超迟滞阈值时锁外重建上下文；已关闭/永久失效后禁止复活。"""
        bps = max(64, int(bps))

        def _prepare() -> int | bool:
            if (
                self._ctx is not None
                and abs(bps - self._last_bitrate) <= self._last_bitrate * hysteresis
            ):
                return False
            return bps

        return self._reconfigure(_prepare)

    def encode(
        self,
        bgr: FrameBGR | None,
        raw_ts: int | None = None,
        force_key: bool = False,
    ) -> tuple[bytes, bool, float, int] | None:
        """编码单帧 BGR，返回 (annexb_bytes, is_keyframe, encode_ms, out_ts) 或 None。"""
        retired: list[Any] = []
        try:
            with self._lock:
                return self._encode_locked(bgr, raw_ts, force_key, retired)
        finally:
            retired.clear()

    def _encode_locked(
        self,
        bgr: FrameBGR | None,
        raw_ts: int | None = None,
        force_key: bool = False,
        retired: list[Any] | None = None,
    ) -> tuple[bytes, bool, float, int] | None:
        if self._closed or self._permafailed or self._ctx is None:
            return None
        if bgr is None or bgr.size == 0:
            return None
        h, w = bgr.shape[:2]
        if (w, h) != (self._ctx.width, self._ctx.height):
            self._w, self._h = w, h
            self._recreate(self._last_bitrate, retired=retired)
            if self._ctx is None:
                return None
        start = time.perf_counter()
        try:
            frame = av.VideoFrame.from_ndarray(bgr, format="bgr24")
            frame.pts = int(raw_ts) if raw_ts is not None else time.time_ns() // 1000
            if force_key:
                frame.pict_type = av.video.frame.PictureType.I
            pkts = list(self._ctx.encode(frame))
        except Exception as exc:
            self._encode_failures += 1
            if self._encode_failures >= _ENCODE_FAIL_LIMIT:
                self._permafailed = True
                old = self._close_ctx()
                if retired is not None and old is not None:
                    retired.append(old)
                self.name = ""
                log_note(
                    "视频编码器连续 %d 次编码失败，永久禁用并回退 JPEG: %s"
                    % (self._encode_failures, exc)
                )
                return None
            self._recreate(self._last_bitrate, retired=retired)
            return None
        if not pkts:
            return None
        data = b"".join(raw for p in pkts if (raw := bytes(p)))
        if not data:
            return None
        self._encode_failures = 0
        encode_ms = (time.perf_counter() - start) * 1000.0
        pkt = pkts[-1]
        is_key = any(bool(getattr(p, "is_keyframe", False)) for p in pkts)
        if is_key:
            self.keyframe_sent += 1
        out_ts = getattr(pkt, "pts", None)
        if out_ts is None:
            out_ts = int(raw_ts) if raw_ts is not None else 0
        return data, is_key, encode_ms, int(out_ts)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            old = self._close_ctx()
            self.name = ""
        del old


class VideoDecoder:
    """低延迟 H.264/HEVC 解码器：禁帧级线程重排缓冲，异常自动 flush 并置 needs_keyframe。"""

    def __init__(self, codec: int = CODEC_H264, *, lazy: bool = False) -> None:
        self._codec = codec
        self._lazy = bool(lazy)
        self._init_attempted = False
        self._ctx: Any = None
        self.decoded_frames = 0
        self.needs_keyframe = False
        if not self._lazy:
            self._init_ctx()

    def _decoder_name(self) -> str:
        return "hevc" if self._codec == CODEC_HEVC else "h264"

    @property
    def available(self) -> bool:
        if self._ctx is None and self._lazy and not self._init_attempted:
            self._init_ctx()
        return self._ctx is not None

    def _init_ctx(self) -> None:
        self._init_attempted = True
        if not _AV_AVAILABLE:
            return
        try:
            ctx = av.CodecContext.create(self._decoder_name(), "r")
            # 切片级多线程避免帧级线程引入的额外 1~N 帧解码输出延迟。
            try:
                ctx.thread_type = "SLICE"
            except Exception:
                pass
            ctx.open()
            self._ctx = ctx
        except Exception:
            self._ctx = None

    def set_codec(self, codec: int) -> None:
        if codec == self._codec and (
            self._ctx is not None or (self._lazy and not self._init_attempted)
        ):
            return
        self.close()
        self._codec = codec
        if self._lazy:
            self._init_attempted = False
        else:
            self._init_ctx()

    def reset(self) -> None:
        """优先 flush 复用现有上下文，避免重连风暴下重复创建/泄露解码器线程。"""
        if self._ctx is not None:
            try:
                self._ctx.flush_buffers()
                self.needs_keyframe = False
                return
            except Exception:
                pass
        self.close()
        if self._lazy:
            self._init_attempted = False
        else:
            self._init_ctx()
        self.needs_keyframe = False

    def clear_needs_keyframe(self) -> None:
        self.needs_keyframe = False

    @staticmethod
    def frame_to_bgr(frame: Any) -> FrameBGR | None:
        """将单个 AVFrame 转换为 C 连续 BGR24 数组；异常时返回 None。"""
        try:
            arr = frame.to_ndarray(format="bgr24")
            # PyAV 按 AVFrame 行步长对齐的数组可能非 C 连续，归一后下游 QImage 零报错。
            if not arr.flags["C_CONTIGUOUS"]:
                arr = np.ascontiguousarray(arr)
            return cast(FrameBGR, arr)
        except Exception:
            return None

    @overload
    def decode(
        self, annexb: bytes | memoryview, *, convert_to_bgr: Literal[True] = ...
    ) -> list[FrameBGR]: ...

    @overload
    def decode(
        self, annexb: bytes | memoryview, *, convert_to_bgr: Literal[False]
    ) -> list[Any]: ...

    @overload
    def decode(self, annexb: bytes | memoryview, *, convert_to_bgr: bool) -> list[Any]: ...

    def decode(self, annexb: bytes | memoryview, *, convert_to_bgr: bool = True) -> list[Any]:
        """解码 Annex-B NAL；默认返回 C 连续 BGR 数组列表，convert_to_bgr=False 时保留原始 AVFrame。"""
        if self._ctx is None and self._lazy and not self._init_attempted:
            self._init_ctx()
        if self._ctx is None:
            return []
        try:
            raw = bytes(annexb) if isinstance(annexb, memoryview) else annexb
            frames = self._ctx.decode(av.Packet(raw))
        except Exception:
            self.needs_keyframe = True
            try:
                self._ctx.flush_buffers()
            except Exception:
                self.close()
                try:
                    self._init_ctx()
                except Exception:
                    pass
            return []
        if not convert_to_bgr:
            # 仅更新解码器参考帧状态，跳过中间帧的 swscale 颜色转换与连续拷贝。
            out_raw = list(frames)
            self.decoded_frames += len(out_raw)
            return out_raw
        out: list[FrameBGR] = []
        for frame in frames:
            arr = self.frame_to_bgr(frame)
            if arr is not None:
                out.append(arr)
        self.decoded_frames += len(out)
        return out

    def close(self) -> None:
        self._init_attempted = True
        ctx, self._ctx = self._ctx, None
        if ctx is None:
            return
        flush = getattr(ctx, "flush_buffers", None)
        if callable(flush):
            try:
                flush()
            except Exception:
                pass
        del ctx
