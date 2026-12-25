# -*- coding: utf-8 -*-
"""H.264/HEVC 视频编解码封装（PyAV/FFmpeg）：低延迟硬件编码优先、锁外重建与安全解码。"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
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
_X264_PRESET = "veryfast"
_X265_PRESET = "veryfast"

_NVENC_PRESETS = frozenset(
    {
        "p1",
        "p2",
        "p3",
        "p4",
        "p5",
        "p6",
        "p7",
        "default",
        "lossless",
        "slow",
        "medium",
        "fast",
        "hq",
        "ll",
        "llhq",
        "llhp",
        "hp",
        "bd",
    }
)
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
    "auto": ["hevc_nvenc", "h264_nvenc", "libx265", "libx264"],
    "nvenc": ["h264_nvenc", "libx264"],
    "x264": ["libx264"],
    "hevc": ["hevc_nvenc", "libx265", "h264_nvenc", "libx264"],
}
_CODEC_BY_NAME: dict[str, int] = {
    "hevc_nvenc": CODEC_HEVC,
    "libx265": CODEC_HEVC,
    "h264_nvenc": CODEC_H264,
    "libx264": CODEC_H264,
}

_ENCODE_FAIL_LIMIT = 10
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
        self._encoder_sel = encoder_sel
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
        usable: list[str] = []
        for name in order:
            try:
                av.Codec(name, "w")
                usable.append(name)
            except Exception as exc:
                _log_unavailable_once(name, exc)
        return usable

    def _build_options(self, name: str, bitrate: int) -> dict[str, str]:
        """生成低延迟 VBR 编码选项，并按编码器家族校验 preset。"""
        b = max(64, int(bitrate))
        bufsize = max(128, int(b * 0.5))
        if name in ("h264_nvenc", "hevc_nvenc"):
            preset = self._preset or _NVENC_PRESET
            if self._preset and self._preset not in _NVENC_PRESETS:
                _warn_once(
                    "preset-mismatch-nvenc-%s" % self._preset,
                    "codec.preset=%r 不是 NVENC 预设，已改用默认 %s 以避免退回软件编码",
                    self._preset,
                    _NVENC_PRESET,
                )
                preset = _NVENC_PRESET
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
        if name == "libx265":
            preset = self._preset or _X265_PRESET
            if self._preset and self._preset not in _SW_PRESETS:
                _warn_once(
                    "preset-mismatch-sw-%s" % self._preset,
                    "codec.preset=%r 不是软件编码预设，已改用默认 %s",
                    self._preset,
                    _X265_PRESET,
                )
                preset = _X265_PRESET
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
        preset = self._preset or _X264_PRESET
        if self._preset and self._preset not in _SW_PRESETS:
            _warn_once(
                "preset-mismatch-sw-%s" % self._preset,
                "codec.preset=%r 不是软件编码预设，已改用默认 %s",
                self._preset,
                _X264_PRESET,
            )
            preset = _X264_PRESET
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
                log_note("视频编码器 %s 初始化失败: %s" % (name, exc))
        return None, ""

    @staticmethod
    def _retire_ctx(ctx: Any) -> None:
        if ctx is None:
            return
        close = getattr(ctx, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def _install_ctx(self, ctx: Any, name: str, bitrate: int) -> None:
        old = self._ctx
        self._ctx = ctx
        self.name = name
        self._last_bitrate = int(bitrate)
        self._retire_ctx(old)

    def _close_ctx(self) -> None:
        ctx, self._ctx = self._ctx, None
        self._retire_ctx(ctx)

    def _recreate(self, bitrate: int, keep_old_on_failure: bool = False) -> bool:
        if self._permafailed or self._closed:
            return False
        ctx, name = self._create_ctx_with(self._pick_encoder(), bitrate)
        if ctx is None:
            if not keep_old_on_failure:
                self._close_ctx()
                self.name = ""
            return False
        self._install_ctx(ctx, name, bitrate)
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

    def set_fps(self, fps: int) -> bool:
        """锁外按新帧率重建上下文；失败自动回滚 _fps 以便后续重试。"""
        fps = max(1, int(fps))
        with self._lock:
            if self._closed or self._permafailed or fps == self._fps:
                return fps == self._fps
            if self._reconfiguring:
                return False
            self._reconfiguring = True
            prev_fps = self._fps
            self._fps = fps
            bitrate = self._last_bitrate
            names = self._pick_encoder()
        try:
            ctx, name = self._create_ctx_with(names, bitrate)
        finally:
            with self._lock:
                self._reconfiguring = False
        if ctx is None:
            with self._lock:
                self._fps = prev_fps
            return False
        with self._lock:
            if self._closed or self._permafailed:
                self._retire_ctx(ctx)
                return False
            self._install_ctx(ctx, name, bitrate)
            return True

    def set_size(self, width: int, height: int) -> bool:
        """锁外按新分辨率重建上下文；失败回滚尺寸并保留旧上下文继续出帧。"""
        width, height = int(width), int(height)
        with self._lock:
            if self._closed or self._permafailed or self._ctx is None:
                return False
            if (width, height) == (self._ctx.width, self._ctx.height):
                return True
            if self._reconfiguring:
                return False
            self._reconfiguring = True
            prev = (self._w, self._h)
            self._w, self._h = width, height
            bitrate = self._last_bitrate
            names = self._pick_encoder()
        try:
            ctx, name = self._create_ctx_with(names, bitrate)
        finally:
            with self._lock:
                self._reconfiguring = False
        if ctx is None:
            with self._lock:
                self._w, self._h = prev
            return False
        with self._lock:
            if self._closed or self._permafailed:
                self._retire_ctx(ctx)
                return False
            self._install_ctx(ctx, name, bitrate)
            return True

    def set_bitrate(self, bps: int, hysteresis: float = 0.15) -> bool:
        """码率变化超迟滞阈值时锁外重建上下文；已关闭/永久失效后禁止复活。"""
        bps = max(64, int(bps))
        with self._lock:
            if self._closed or self._permafailed:
                return False
            if (
                self._ctx is not None
                and abs(bps - self._last_bitrate) <= self._last_bitrate * hysteresis
            ):
                return False
            if self._reconfiguring:
                return False
            self._reconfiguring = True
            names = self._pick_encoder()
        try:
            ctx, name = self._create_ctx_with(names, bps)
        finally:
            with self._lock:
                self._reconfiguring = False
        if ctx is None:
            return False
        with self._lock:
            if self._closed or self._permafailed:
                self._retire_ctx(ctx)
                return False
            self._install_ctx(ctx, name, bps)
            return True

    def encode(
        self,
        bgr: FrameBGR | None,
        raw_ts: int | None = None,
        force_key: bool = False,
    ) -> tuple[bytes, bool, float, int] | None:
        """编码单帧 BGR，返回 (annexb_bytes, is_keyframe, encode_ms, out_ts) 或 None。"""
        with self._lock:
            return self._encode_locked(bgr, raw_ts, force_key)

    def _encode_locked(
        self,
        bgr: FrameBGR | None,
        raw_ts: int | None = None,
        force_key: bool = False,
    ) -> tuple[bytes, bool, float, int] | None:
        if self._closed or self._permafailed or self._ctx is None:
            return None
        if bgr is None or bgr.size == 0:
            return None
        h, w = bgr.shape[:2]
        if (w, h) != (self._ctx.width, self._ctx.height):
            self._w, self._h = w, h
            self._recreate(self._last_bitrate)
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
                self._close_ctx()
                self.name = ""
                log_note(
                    "视频编码器连续 %d 次编码失败，永久禁用并回退 JPEG: %s"
                    % (self._encode_failures, exc)
                )
                return None
            self._recreate(self._last_bitrate)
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
            self._close_ctx()
            self.name = ""


class VideoDecoder:
    """低延迟 H.264/HEVC 解码器：禁帧级线程重排缓冲，异常自动 flush 并置 needs_keyframe。"""

    def __init__(self, codec: int = CODEC_H264) -> None:
        self._codec = codec
        self._ctx: Any = None
        self.decoded_frames = 0
        self.needs_keyframe = False
        self._init_ctx()

    def _decoder_name(self) -> str:
        return "hevc" if self._codec == CODEC_HEVC else "h264"

    @property
    def available(self) -> bool:
        return self._ctx is not None

    def _init_ctx(self) -> None:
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
        if codec == self._codec and self._ctx is not None:
            return
        self.close()
        self._codec = codec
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

    def decode_batch(self, packets: Sequence[bytes | memoryview]) -> FrameBGR | None:
        """批量解码多个 Annex-B NAL，维护帧间参考状态，仅将最后一帧 AVFrame 转为 BGR24。"""
        last_av: Any = None
        for pkt in packets:
            frames = self.decode(pkt, convert_to_bgr=False)
            if frames:
                last_av = frames[-1]
        if last_av is None:
            return None
        return self.frame_to_bgr(last_av)

    def close(self) -> None:
        ctx, self._ctx = self._ctx, None
        if ctx is None:
            return
        flush = getattr(ctx, "flush_buffers", None)
        if callable(flush):
            try:
                flush()
            except Exception:
                pass
        close = getattr(ctx, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        del ctx
