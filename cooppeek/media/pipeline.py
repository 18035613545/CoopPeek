# -*- coding: utf-8 -*-
"""共享采集→静止门控→编码流水线组件（host 与成员端上传共用）。"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import cv2

from cooppeek.core.config import cfg_section, safe_float, safe_int
from cooppeek.core.logging import get_logger
from cooppeek.media import codec as codec_mod
from cooppeek.media.capture import (
    CaptureManager,
    FrameBGR,
    MonitorRect,
    calc_output_size,
    downsample_frame,
    encode_bgr,
    motion_changed,
    still_gate_update,
)


@dataclass(slots=True)
class EncodedFrame:
    """单次成功编码的产物（视频 NAL 或 JPEG 字节 + 尺寸与统计）。"""

    data: bytes
    is_key: bool
    is_video: bool
    ts: int
    ms: float
    frame: FrameBGR
    w: int
    h: int
    codec_id: int = 0
    bitrate: int = 0
    keyframes: int = 0


class FrameEncoder:
    """视频优先、JPEG 回退的编码器生命周期管理（单线程独占使用）。

    所有 `encoder.encode(...)` 调用均位于 try 内，防止编码器异常杀掉采集/上传线程。
    """

    def __init__(
        self,
        *,
        fps: int,
        bitrate: int,
        keyint: int,
        encoder_sel: str,
        preset: str = "",
        target_width: int = 0,
        quality: int = 80,
        name: str = "",
        on_build: Callable[[codec_mod.VideoEncoder, int, int, int], None] | None = None,
        on_drop: Callable[[], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self._fps = max(1, int(fps))
        self._bitrate = int(bitrate)
        self._keyint = max(1, int(keyint))
        self._encoder_sel = codec_mod.normalize_encoder_sel(encoder_sel)
        self._preset = preset or ""
        self._target_width = max(0, int(target_width or 0))
        self._quality = int(quality)
        self._name = name
        self._on_build = on_build
        self._on_drop = on_drop
        self._on_error = on_error
        self._encoder: codec_mod.VideoEncoder | None = None
        self._enc_fps = 0
        self._retry_at = 0.0
        self._backoff = 1.0
        self._enc_w = 0
        self._enc_h = 0
        self._size_retry_at = 0.0
        self._size_backoff = 1.0
        self._size_retry_enc_id: int | None = None
        self._fps_retry_at = 0.0
        self._fps_backoff = 1.0
        self._fps_retry_enc_id: int | None = None
        self._bitrate_retry_at = 0.0
        self._bitrate_backoff = 1.0
        self._bitrate_retry_enc_id: int | None = None

    @property
    def encoder(self) -> codec_mod.VideoEncoder | None:
        return self._encoder

    @property
    def video_mode(self) -> bool:
        return self._encoder is not None

    @property
    def backoff(self) -> float:
        return self._backoff

    @property
    def fps_backoff(self) -> float:
        return self._fps_backoff

    @property
    def bitrate_backoff(self) -> float:
        return self._bitrate_backoff

    @property
    def encoder_sel(self) -> str:
        return self._encoder_sel

    @property
    def target_width(self) -> int:
        return self._target_width

    def _tag(self) -> str:
        return ("频道[%s] 共享" % self._name) if self._name else ""

    def _drop_encoder(self) -> None:
        enc, self._encoder = self._encoder, None
        self._enc_w, self._enc_h = 0, 0
        self._enc_fps = 0
        if enc is not None:
            try:
                enc.close()
            except Exception:
                pass
            if self._on_drop is not None:
                try:
                    self._on_drop()
                except Exception:
                    pass

    def _ensure_encoder(
        self,
        w: int,
        h: int,
        fps: int | None,
        bitrate: int | None,
    ) -> None:
        log = get_logger()
        if self._encoder is not None and not self._encoder.available:
            self._drop_encoder()
        enc_id = id(self._encoder) if self._encoder is not None else None
        if enc_id != self._fps_retry_enc_id:
            self._fps_retry_enc_id = enc_id
            self._fps_retry_at = 0.0
            self._fps_backoff = 1.0
        if enc_id != self._size_retry_enc_id:
            self._size_retry_enc_id = enc_id
            self._size_retry_at = 0.0
            self._size_backoff = 1.0
            if self._encoder is None:
                self._enc_w, self._enc_h = 0, 0
        if enc_id != self._bitrate_retry_enc_id:
            self._bitrate_retry_enc_id = enc_id
            self._bitrate_retry_at = 0.0
            self._bitrate_backoff = 1.0

        if self._encoder is not None:
            if (w, h) != (self._enc_w, self._enc_h) and (self._enc_w, self._enc_h) != (0, 0):
                now = time.monotonic()
                if now >= self._size_retry_at:
                    try:
                        ok = self._encoder.set_size(w, h)
                    except Exception as exc:
                        log.debug("%s分辨率切换异常: %s", self._tag(), exc)
                        ok = False
                    if ok:
                        self._enc_w, self._enc_h = w, h
                        self._size_retry_at = 0.0
                        self._size_backoff = 1.0
                    else:
                        self._size_retry_at = now + self._size_backoff
                        self._size_backoff = min(30.0, self._size_backoff * 2.0)
            if fps is not None and fps != self._enc_fps:
                now = time.monotonic()
                if now >= self._fps_retry_at:
                    if self._encoder.set_fps(fps):
                        self._enc_fps = fps
                        self._fps_retry_at = 0.0
                        self._fps_backoff = 1.0
                    else:
                        self._fps_retry_at = now + self._fps_backoff
                        self._fps_backoff = min(30.0, self._fps_backoff * 2.0)
            if bitrate is not None:
                target_bps = max(64, int(bitrate))
                cur_bps = int(getattr(self._encoder, "bitrate", 0) or 0)
                # 先校验 15% 迟滞带，避免稳态未变码率误触发 set_bitrate 与假退避
                if abs(target_bps - cur_bps) > cur_bps * codec_mod._BITRATE_HYSTERESIS:
                    now = time.monotonic()
                    if now >= self._bitrate_retry_at:
                        try:
                            ok = bool(self._encoder.set_bitrate(target_bps))
                        except Exception as exc:
                            log.debug("%s码率下发失败（维持原码率）: %s", self._tag(), exc)
                            ok = False
                        if ok:
                            self._bitrate_retry_at = 0.0
                            self._bitrate_backoff = 1.0
                        else:
                            self._bitrate_retry_at = now + self._bitrate_backoff
                            self._bitrate_backoff = min(30.0, self._bitrate_backoff * 2.0)
            return

        if self._encoder_sel == "jpeg":
            return
        now = time.monotonic()
        if now < self._retry_at:
            return
        build_bitrate = self._bitrate if bitrate is None else int(bitrate)
        build_fps = fps or self._fps
        enc: codec_mod.VideoEncoder | None = None
        try:
            enc = codec_mod.VideoEncoder(
                w,
                h,
                build_fps,
                build_bitrate,
                self._keyint,
                self._encoder_sel,
                self._preset,
            )
        except Exception as exc:
            log.warning("%s编码器构造异常: %s", self._tag(), exc)
            enc = None
        if enc is None or not enc.available:
            self._retry_at = now + self._backoff
            self._backoff = min(30.0, self._backoff * 2.0)
            return
        self._encoder = enc
        self._enc_fps = build_fps
        self._enc_w, self._enc_h = w, h
        self._backoff = 1.0
        self._fps_retry_enc_id = id(enc)
        self._fps_retry_at = 0.0
        self._fps_backoff = 1.0
        self._size_retry_enc_id = id(enc)
        self._size_retry_at = 0.0
        self._size_backoff = 1.0
        self._bitrate_retry_enc_id = id(enc)
        self._bitrate_retry_at = 0.0
        self._bitrate_backoff = 1.0
        if self._on_build is not None:
            try:
                self._on_build(enc, w, h, build_bitrate)
            except Exception as exc:
                log.warning("%s编码器回调异常: %s", self._tag(), exc)

    def encode(
        self,
        bgr: FrameBGR,
        ts_us: int,
        *,
        force_key: bool = False,
        scale: float = 1.0,
        quality: int | None = None,
        fps: int | None = None,
        bitrate: int | None = None,
        target_width: int | None = None,
        encoder_sel: str | None = None,
    ) -> EncodedFrame | None:
        """缩放并编码一帧；异常由内部吞掉并经 on_error 通知。"""
        try:
            if bitrate is not None:
                self._bitrate = int(bitrate)
            if quality is not None:
                self._quality = int(quality)
            if target_width is not None:
                self._target_width = max(0, int(target_width))
            encoder_switched = False
            if encoder_sel is not None:
                norm_sel = codec_mod.normalize_encoder_sel(encoder_sel)
                if norm_sel != self._encoder_sel:
                    self._encoder_sel = norm_sel
                    self._drop_encoder()
                    self._retry_at = 0.0
                    self._backoff = 1.0
                    encoder_switched = True
            w, h = calc_output_size(bgr.shape[1], bgr.shape[0], scale, self._target_width)
            self._ensure_encoder(w, h, fps, self._bitrate)
            frame: FrameBGR = bgr
            if (w, h) != (bgr.shape[1], bgr.shape[0]):
                frame = cv2.resize(bgr, (w, h), interpolation=cv2.INTER_AREA)  # type: ignore[assignment]
            if self._encoder is not None:
                ew, eh = self._enc_w, self._enc_h
                if (ew, eh) not in ((0, 0), (w, h)):
                    if frame.shape[0] < eh or frame.shape[1] < ew:
                        return None
                    frame = cv2.resize(frame, (ew, eh), interpolation=cv2.INTER_AREA)  # type: ignore[assignment]
                    w, h = ew, eh
                res = self._encoder.encode(
                    frame, raw_ts=ts_us, force_key=(force_key or encoder_switched)
                )
                if res is None:
                    return None
                nal, is_key, ms, out_ts = res
                return EncodedFrame(
                    data=nal,
                    is_key=is_key,
                    is_video=True,
                    ts=out_ts,
                    ms=ms,
                    frame=frame,
                    w=w,
                    h=h,
                    codec_id=self._encoder.codec_id,
                    bitrate=self._encoder.bitrate,
                    keyframes=self._encoder.keyframe_sent,
                )
            jpeg, ms = encode_bgr(frame, 1.0, self._quality, 0)
            return EncodedFrame(
                data=jpeg,
                is_key=False,
                is_video=False,
                ts=ts_us,
                ms=ms,
                frame=frame,
                w=w,
                h=h,
            )
        except Exception as exc:
            if self._on_error is not None:
                try:
                    self._on_error(exc)
                except Exception:
                    pass
            else:
                get_logger().warning("%s编码失败（已跳过本帧）: %s", self._tag(), exc)
            return None

    def force_idr(
        self,
        last_frame: FrameBGR | None,
    ) -> tuple[tuple[bytes, bool, float, int] | None, Exception | None]:
        """静止或空闲期强制生成一帧 IDR；异常不外抛，返回 (结果, 异常)。"""
        if self._encoder is None or not self._encoder.available or last_frame is None:
            return None, None
        try:
            res = self._encoder.encode(
                last_frame,
                raw_ts=time.time_ns() // 1000,
                force_key=True,
            )
        except Exception as exc:
            return None, exc
        return res, None

    def close(self) -> None:
        self._drop_encoder()


class CaptureSource:
    """采集句柄及其故障自愈状态机（host 与成员上传共用）。"""

    def __init__(
        self,
        backend: str = "dxgi",
        monitor: int = 1,
        region: MonitorRect | None = None,
        *,
        window_hwnd: int | None = None,
        capture: Any = None,
        owned: bool = True,
        name: str = "",
        rebuild_on_errors: int = 5,
        none_rebuild_frames: int | None = None,
        none_rebuild_s: float | None = None,
        none_rebuild_requires_dead: bool = False,
        none_warn_s: float | None = None,
        sleep_on_none: float = 0.01,
        sleep_on_error: float = 0.5,
    ) -> None:
        self._backend = backend
        self._monitor = int(monitor)
        self._region = region
        self._window_hwnd = (
            window_hwnd if (window_hwnd is not None and int(window_hwnd) > 0) else None
        )
        self._owned = owned
        self._name = name
        self._rebuild_on_errors = max(1, int(rebuild_on_errors))
        self._none_rebuild_frames = none_rebuild_frames
        self._none_rebuild_s = none_rebuild_s
        self._none_rebuild_requires_dead = bool(none_rebuild_requires_dead)
        self._none_warn_s = none_warn_s
        self._sleep_on_none = sleep_on_none
        self._sleep_on_error = sleep_on_error
        self._errors = 0
        self._nones = 0
        self._none_since: float | None = None
        self._none_warned = False
        self._warn_at = 0.0
        self.cap: Any = capture
        if self.cap is None:
            self._open()

    def _tag(self) -> str:
        return ("频道[%s] 共享" % self._name) if self._name else ""

    def _warn_throttled(self, msg: str, *args: Any, interval: float = 10.0) -> None:
        log = get_logger()
        now = time.monotonic()
        if self._warn_at <= 0.0 or (now - self._warn_at) >= interval:
            self._warn_at = now
            log.warning(msg, *args)
        else:
            log.debug(msg, *args)

    def working(self) -> bool:
        cap = self.cap
        if cap is None:
            return False
        if not bool(getattr(cap, "working", True)):
            return False
        return int(getattr(cap, "consecutive_errors", 0)) < self._rebuild_on_errors

    @property
    def window_state(self) -> str:
        cap = self.cap
        if cap is None:
            return "ok"
        raw = getattr(cap, "window_state", "ok")
        return raw if isinstance(raw, str) else "ok"

    @property
    def window_status_message(self) -> str:
        cap = self.cap
        if cap is None:
            return ""
        raw = getattr(cap, "window_status_message", "")
        return raw if isinstance(raw, str) else ""

    def _open(self) -> None:
        try:
            self.cap = CaptureManager(
                self._backend,
                self._monitor,
                self._region,
                window_hwnd=self._window_hwnd,
            )
        except Exception as exc:
            get_logger().error("%s采集器初始化失败: %s", self._tag(), exc)
            self.cap = None

    def _rebuild(self, reason: str, level: str = "warning") -> None:
        if not self._owned:
            return
        log = get_logger()
        getattr(log, level)("%s%s", self._tag(), reason)
        old, self.cap = self.cap, None
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        self._open()
        if self.working():
            log.info("%s采集器已重建", self._tag())
        else:
            log.error("%s重建后的采集后端仍不可用，请检查采集源设置", self._tag())

    def set_params(
        self,
        backend: str,
        monitor: int,
        region: MonitorRect | None,
        window_hwnd: int | None = None,
    ) -> bool:
        norm_hwnd = window_hwnd if (window_hwnd is not None and int(window_hwnd) > 0) else None
        self._backend, self._monitor, self._region, self._window_hwnd = (
            backend,
            int(monitor),
            region,
            norm_hwnd,
        )
        if self.cap is None:
            self._errors += 1
            self._warn_throttled(
                "%s采集句柄缺失，尝试重建采集器（连续 %d 次）",
                self._tag(),
                self._errors,
            )
            self._rebuild("采集句柄缺失，尝试重建采集器", level="error")
            self._errors = 0
            time.sleep(self._sleep_on_error)
            return self.working()
        try:
            if norm_hwnd is not None:
                self.cap.set_params(backend, self._monitor, region, window_hwnd=norm_hwnd)
            else:
                try:
                    self.cap.set_params(backend, self._monitor, region, window_hwnd=None)
                except TypeError:
                    # 兼容单测中仅接收 3 个参数的自定义采集替身
                    self.cap.set_params(backend, self._monitor, region)
            return True
        except Exception as exc:
            self._errors += 1
            get_logger().warning(
                "%s采集参数重建失败: %s（连续 %d 次）", self._tag(), exc, self._errors
            )
            time.sleep(self._sleep_on_error)
            return False

    def _should_rebuild_none(self, now: float) -> bool:
        if not self._owned:
            return False
        if self._none_rebuild_requires_dead and self.working():
            return False
        if self._none_rebuild_frames is not None and self._nones >= self._none_rebuild_frames:
            return True
        return (
            self._none_rebuild_s is not None
            and self._none_since is not None
            and (now - self._none_since) >= self._none_rebuild_s
        )

    def grab(self) -> FrameBGR | None:
        if self.cap is None:
            self._errors += 1
            self._warn_throttled(
                "%s采集句柄缺失（后端初始化失败），连续 %d 次",
                self._tag(),
                self._errors,
            )
            if self._errors >= self._rebuild_on_errors:
                self._rebuild("采集句柄缺失，尝试重建采集器", level="error")
                self._errors = 0
            time.sleep(self._sleep_on_error)
            return None
        try:
            bgr: FrameBGR | None = self.cap.grab()
        except Exception as exc:
            self._errors += 1
            self._warn_throttled("%s采集错误: %s（连续 %d 次）", self._tag(), exc, self._errors)
            if self._errors >= self._rebuild_on_errors:
                self._rebuild("采集后端持续异常，尝试重建采集器")
                self._errors = 0
            time.sleep(self._sleep_on_error)
            return None
        if bgr is None:
            self._errors = 0
            if self.window_state in ("minimized", "offscreen", "closed", "invalid"):
                # 窗口最小化、离屏或关闭属于预期暂停/终止态，不应误触发死后端重建
                self._nones = 0
                self._none_since = None
                self._none_warned = False
                time.sleep(self._sleep_on_none)
                return None
            self._nones += 1
            now = time.monotonic()
            if self._none_since is None:
                self._none_since = now
            if self._should_rebuild_none(now):
                dead = not self.working()
                self._rebuild(
                    "采集后端已失效（dxgi/mss 均无句柄），重建采集器"
                    if dead
                    else "采集连续无画面，尝试重建采集器",
                    level="error" if dead else "warning",
                )
                self._nones = 0
                self._none_since = None
                self._none_warned = False
                time.sleep(self._sleep_on_error)
                return None
            if (
                self._none_warn_s is not None
                and not self._none_warned
                and (now - self._none_since) >= self._none_warn_s
            ):
                self._none_warned = True
                get_logger().warning(
                    "%s已连续 %.0f 秒采集不到新帧（画面静止或独占全屏）",
                    self._tag(),
                    now - self._none_since,
                )
            time.sleep(self._sleep_on_none)
            return None
        self._nones = 0
        self._none_since = None
        self._none_warned = False
        self._errors = 0
        return bgr

    def close(self) -> None:
        cap, self.cap = self.cap, None
        if cap is not None:
            try:
                cap.close()
            except Exception:
                pass


class StillGate:
    """静止检测闸门：异常按有变化处理，宁可多发一帧也绝不画面冻结。"""

    def __init__(
        self,
        point_thr: int,
        ratio_thr: float,
        quiet_s: float,
        on_edge: Callable[[bool], None] | None = None,
    ) -> None:
        self._point_thr = int(point_thr)
        self._ratio_thr = float(ratio_thr)
        self._quiet_s = float(quiet_s)
        self._on_edge = on_edge
        self._ref: FrameBGR | None = None
        self._quiet_since: float | None = None
        self.in_still = False

    def check(self, bgr: FrameBGR) -> bool:
        sample = downsample_frame(bgr)
        try:
            changed, self._ref = motion_changed(
                self._ref,
                sample,
                self._point_thr,
                self._ratio_thr,
            )
        except Exception:
            changed, self._ref = True, sample
        was_still = self.in_still
        self.in_still, self._quiet_since = still_gate_update(
            self.in_still,
            self._quiet_since,
            changed,
            time.perf_counter(),
            self._quiet_s,
        )
        if self._on_edge is not None and self.in_still != was_still:
            self._on_edge(self.in_still)
        return changed


@dataclass(slots=True)
class PipelineParams:
    """共享端采集/编码/发送/性能流水线的安全归一化参数。"""

    base_fps: int
    base_quality: int
    base_scale: float
    quality_min: int
    scale_min: float
    fps_min: int
    still_enabled: bool
    still_probe_interval: float
    still_quiet_s: float
    point_thr: int
    ratio_thr: float
    encoder_sel: str
    min_bitrate: int
    max_bitrate: int
    keyint: int
    codec_preset: str
    target_width: int

    @classmethod
    def from_config(cls, cfg: dict[str, Any] | None) -> PipelineParams:
        host_cfg = cfg_section(cfg, "host")
        perf_cfg = cfg_section(host_cfg, "perf")
        codec_cfg = cfg_section(host_cfg, "codec")
        still_cfg = cfg_section(perf_cfg, "still")

        probe_fps = safe_int(still_cfg.get("probe_fps", 5), 5, 1, 240)
        probe_interval = 1.0 / probe_fps
        still_frames = safe_int(still_cfg.get("still_frames", 3), 3, 1, 3600)
        min_b = safe_int(codec_cfg.get("min_bitrate_kbps", 400), 400, 64) * 1000
        max_b = safe_int(codec_cfg.get("max_bitrate_kbps", 6000), 6000, 64) * 1000
        if max_b < min_b:
            min_b, max_b = max_b, min_b
        return cls(
            base_fps=safe_int(host_cfg.get("fps", 30), 30, 1, 240),
            base_quality=safe_int(host_cfg.get("jpeg_quality", 80), 80, 1, 100),
            base_scale=safe_float(host_cfg.get("scale", 1.0), 1.0, 0.05, 4.0),
            quality_min=safe_int(perf_cfg.get("quality_min", 40), 40, 1, 100),
            scale_min=safe_float(perf_cfg.get("scale_min", 0.25), 0.25, 0.05, 1.0),
            fps_min=safe_int(perf_cfg.get("fps_min", 10), 10, 1, 240),
            still_enabled=bool(still_cfg.get("enabled", False)),
            still_probe_interval=probe_interval,
            still_quiet_s=still_frames * probe_interval,
            point_thr=safe_int(still_cfg.get("point_thr", 10), 10, 0, 255),
            ratio_thr=safe_float(still_cfg.get("ratio_thr", 0.005), 0.005, 0.0, 1.0),
            encoder_sel=codec_mod.normalize_encoder_sel(codec_cfg.get("encoder", "auto")),
            min_bitrate=min_b,
            max_bitrate=max_b,
            keyint=safe_int(codec_cfg.get("keyint", 60), 60, 1, 3600),
            codec_preset=str(codec_cfg.get("preset", "") or ""),
            target_width=safe_int(codec_cfg.get("target_width", 1280) or 0, 1280, 0),
        )
