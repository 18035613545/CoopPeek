# -*- coding: utf-8 -*-
"""观看端共享上传会话：按需采集/暂停、质量反馈 ABR 与关键帧应答。"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from cooppeek.core.config import cfg_section, normalize_region, safe_int
from cooppeek.core.logging import get_logger
from cooppeek.media.audio import AudioCapturePipeline, AudioCaptureSource
from cooppeek.media.capture import FrameBGR, encode_bgr
from cooppeek.media.codec import VideoEncoder
from cooppeek.media.pipeline import CaptureSource, FrameEncoder, PipelineParams, StillGate
from cooppeek.protocol.framing import SeqCounter, pack_frame, pack_video, send_with_timeout
from cooppeek.protocol.messages import QualityFeedback, feedback_is_stuck, parse_feedback

_FB_DROP_COOLDOWN_S = 10.0
_FB_RESTORE_S = 30.0
_FB_RESTORE_STEP = 1.3
_FB_DROP_STEP = 0.7


class ScreenShareSession:
    """成员端屏幕共享上传器：独立线程运行采集→静止门控→编码→发送。"""

    def __init__(
        self,
        sock: Any,
        tx_lock: threading.Lock | None,
        cfg: dict[str, Any] | None,
        name: str,
        capture: Any = None,
        *,
        send_fn: Callable[[bytes], bool] | None = None,
        audio_send_fn: Callable[[bytes], bool] | None = None,
        audio_capture_factory: Callable[[], AudioCaptureSource] | None = None,
        share_config: dict[str, Any] | None = None,
    ) -> None:
        self._sock = sock
        self._tx = tx_lock
        self._send_fn = send_fn
        self._audio_send_fn = audio_send_fn
        self._audio_capture_factory = audio_capture_factory
        self._name = name
        self._stop = threading.Event()
        self._key_evt = threading.Event()
        # 默认置位：未收到 SHARE_DEMAND 暂停前照常上传，避免无人通知时永远黑屏。
        self._demand = threading.Event()
        self._demand.set()

        params = PipelineParams.from_config(cfg)
        host_cfg = cfg_section(cfg, "host")
        capture_cfg = cfg_section(host_cfg, "capture")
        codec_cfg = cfg_section(host_cfg, "codec")
        viewer_cfg = cfg_section(cfg, "viewer")
        viewer_share_cfg = cfg_section(viewer_cfg, "share") if "share" in viewer_cfg else {}
        eff_share: dict[str, Any] = dict(viewer_share_cfg)
        if isinstance(share_config, dict):
            eff_share.update(share_config)

        source_type = str(eff_share.get("source_type", "") or "").strip().lower()
        raw_hwnd = eff_share.get("window_hwnd")
        parsed_hwnd = safe_int(raw_hwnd, 0, 0, warn=False) if raw_hwnd is not None else 0
        self._window_hwnd: int | None = (
            parsed_hwnd
            if (source_type == "window" or (not source_type and parsed_hwnd > 0))
            and parsed_hwnd > 0
            else None
        )
        self._window_title = str(eff_share.get("window_title", "") or "")
        self._process_name = str(eff_share.get("process_name", "") or "").strip()

        if "backend" in eff_share:
            self._backend = str(eff_share.get("backend", "mss") or "mss")
        else:
            self._backend = str(capture_cfg.get("backend", "mss") or "mss")
        if "monitor" in eff_share:
            self._monitor = safe_int(eff_share.get("monitor", 1), 1, 0)
        else:
            self._monitor = safe_int(capture_cfg.get("monitor", 1), 1, 1)
        self._region = (
            None
            if self._window_hwnd is not None
            else (
                normalize_region(eff_share.get("region"))
                if "region" in eff_share
                else normalize_region(capture_cfg.get("region"))
            )
        )
        if "fps" in eff_share:
            self._fps = safe_int(eff_share.get("fps", 30), 30, 1, 240)
        else:
            self._fps = params.base_fps
        self._quality = params.base_quality
        if "target_width" in eff_share:
            self._target_width = safe_int(eff_share.get("target_width", 1280) or 0, 1280, 0)
        else:
            self._target_width = params.target_width
        self._encoder_sel = params.encoder_sel
        if "bitrate_kbps" in eff_share:
            self._bitrate = safe_int(eff_share.get("bitrate_kbps", 2500), 2500, 64) * 1000
        else:
            self._bitrate = safe_int(codec_cfg.get("bitrate_kbps", 2500), 2500, 64) * 1000
        self._audio_enabled = bool(eff_share.get("audio_enabled", False))
        audio_cfg = cfg_section(host_cfg, "audio")
        self._audio_bitrate = safe_int(audio_cfg.get("bitrate_kbps", 64), 64, 16, 128) * 1000
        self._audio_thread: threading.Thread | None = None
        self._cfg_bitrate = self._bitrate
        self._min_bitrate = min(self._cfg_bitrate, params.min_bitrate)
        self._fb_stuck_at = 0.0
        self._fb_changed_at = 0.0
        self._keyint = params.keyint
        self._preset = params.codec_preset
        self._still_enabled = params.still_enabled
        self._probe_interval = params.still_probe_interval
        self._quiet_s = params.still_quiet_s
        self._point_thr = params.point_thr
        self._ratio_thr = params.ratio_thr

        self._cap = capture
        self._cap_owned = capture is None
        self._src: CaptureSource | None = None
        self._fe = FrameEncoder(
            fps=self._fps,
            bitrate=self._bitrate,
            keyint=self._keyint,
            encoder_sel=self._encoder_sel,
            preset=self._preset,
            target_width=self._target_width,
            quality=self._quality,
            name=name,
            on_build=self._on_encoder_built,
        )
        self._thread: threading.Thread | None = None
        self._seq = SeqCounter()
        self.exit_reason: str | None = None
        self.window_state: str = "ok"
        self.status_message: str = ""

    def start(self) -> ScreenShareSession:
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        self.exit_reason = None
        self._thread = threading.Thread(target=self._run, name="share-upload", daemon=True)
        self._thread.start()
        if self._audio_enabled:
            self._audio_thread = threading.Thread(
                target=self._run_audio, name="share-audio", daemon=True
            )
            self._audio_thread.start()
        return self

    def signal_stop(self) -> None:
        self._stop.set()

    def stop(self) -> None:
        self.signal_stop()
        ath = self._audio_thread
        if ath is not None and ath.is_alive():
            ath.join(timeout=2.0)
        if ath is None or not ath.is_alive():
            self._audio_thread = None
        th = self._thread
        if th is not None:
            th.join(timeout=2.0)
            if th.is_alive():
                # 线程可能正阻塞在有界 sendall，资源交由线程 finally 释放，防止并发析构。
                return
        self._thread = None
        self._close_resources()

    def request_keyframe(self) -> None:
        self._key_evt.set()

    def set_demand(self, active: bool) -> None:
        """按需共享开关：无人订阅时暂停采集与编码但保持连接和最后一帧缓存。"""
        if active:
            self._demand.set()
        else:
            self._demand.clear()

    @property
    def demand_active(self) -> bool:
        """当前是否存在观看需求（未处于按需暂停状态）。"""
        return self._demand.is_set()

    @property
    def source_label(self) -> str:
        """返回当前共享采集源的可读标签（与 ShareSelection.display_label 保持一致）。"""
        if self._window_hwnd is not None:
            title = self._window_title.strip()
            if title and self._process_name:
                return "%s (%s)" % (title, self._process_name)
            return title if title else "应用窗口"
        if self._monitor == 0:
            return "全部屏幕"
        return "显示器 %d" % self._monitor

    @property
    def quality_label(self) -> str:
        """返回当前共享画质预设的可读摘要（分辨率档位 · 帧率）。"""
        width_labels = {
            0: "原始分辨率",
            854: "480p",
            1280: "720p",
            1920: "1080p",
        }
        res = width_labels.get(self._target_width, "%dpx" % self._target_width)
        return "%s · %d FPS" % (res, self._fps)

    def apply_feedback(self, fb: QualityFeedback | dict[str, Any] | None) -> int | None:
        """收到卡顿反馈时按冷却步进下调码率；返回新码率(Kbps)或 None。"""
        parsed = fb if isinstance(fb, QualityFeedback) else parse_feedback(fb)
        if not feedback_is_stuck(parsed):
            return None
        now = time.monotonic()
        self._fb_stuck_at = now
        if now - self._fb_changed_at < _FB_DROP_COOLDOWN_S:
            return None
        new_b = max(self._min_bitrate, int(self._bitrate * _FB_DROP_STEP))
        if new_b >= self._bitrate:
            return None
        self._bitrate = new_b
        self._fb_changed_at = now
        get_logger().info(
            "频道[%s] 观看端反馈卡顿，上行码率降至 %d Kbps", self._name, new_b // 1000
        )
        return new_b // 1000

    def _maybe_restore_bitrate(self, now: float | None = None) -> int | None:
        cur = time.monotonic() if now is None else now
        if not self._fb_stuck_at or (cur - self._fb_stuck_at) < _FB_RESTORE_S:
            return None
        if self._bitrate >= self._cfg_bitrate:
            self._fb_stuck_at = 0.0
            return None
        new_b = min(self._cfg_bitrate, int(self._bitrate * _FB_RESTORE_STEP))
        self._bitrate = new_b
        self._fb_stuck_at = cur
        get_logger().info(
            "频道[%s] 观看端反馈已恢复，上行码率回升至 %d Kbps", self._name, new_b // 1000
        )
        return new_b // 1000

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        log = get_logger()
        src_kwargs: dict[str, Any] = {
            "capture": self._cap,
            "owned": self._cap_owned,
            "name": self._name,
            "none_rebuild_s": 5.0,
            "none_rebuild_requires_dead": True,
            "none_warn_s": 30.0,
            "sleep_on_none": min(0.01, 1.0 / self._fps),
        }
        if self._window_hwnd is not None:
            src_kwargs["window_hwnd"] = self._window_hwnd
        src = CaptureSource(
            self._backend,
            self._monitor,
            self._region,
            **src_kwargs,
        )
        self._src = src
        if not src.working():
            log.error("频道[%s] 共享采集器无可用后端（dxgi/mss 均失败），已停止", self._name)
            self.exit_reason = "采集后端不可用（dxgi/mss 均失败）"
            self._close_resources()
            return

        interval = 1.0 / self._fps
        gate = (
            StillGate(self._point_thr, self._ratio_thr, self._quiet_s)
            if self._still_enabled
            else None
        )
        last_frame: FrameBGR | None = None
        last_packed: bytes | None = None
        last_is_video = False
        try:
            while not self._stop.is_set():
                t0 = time.perf_counter()
                if not self._demand.is_set():
                    if self._key_evt.is_set() and last_packed is not None:
                        if self._send_key_response(last_frame, last_packed, last_is_video):
                            self._key_evt.clear()
                    # 使用可中断等待，停止或有需求唤醒时零延迟退出。
                    self._stop.wait(min(0.1, interval))
                    continue
                self._maybe_restore_bitrate()
                ts_us = time.time_ns() // 1000
                key_wanted = self._key_evt.is_set()
                bgr = src.grab()
                win_state = src.window_state
                self.window_state = win_state
                if win_state in ("closed", "invalid"):
                    reason = src.window_status_message or "共享的窗口已关闭，请重新选择共享源"
                    self.status_message = reason
                    self.exit_reason = reason
                    log.info("频道[%s] %s", self._name, reason)
                    break
                if win_state in ("minimized", "offscreen"):
                    self.status_message = src.window_status_message
                else:
                    self.status_message = ""
                if bgr is None:
                    if key_wanted and last_packed is not None:
                        if self._send_key_response(last_frame, last_packed, last_is_video):
                            self._key_evt.clear()
                    continue
                changed = gate.check(bgr) if gate is not None else True
                if changed:
                    res = self._encode_send(bgr, ts_us, force_key=key_wanted)
                    if res is not None:
                        last_frame, last_packed, last_is_video = res
                        if key_wanted:
                            self._key_evt.clear()
                    remain = interval - (time.perf_counter() - t0)
                    if remain > 0:
                        self._stop.wait(remain)
                    continue
                if key_wanted and last_packed is not None:
                    if self._send_key_response(last_frame, last_packed, last_is_video):
                        self._key_evt.clear()
                wait = self._probe_interval if (gate is not None and gate.in_still) else interval
                remain = wait - (time.perf_counter() - t0)
                if remain > 0:
                    self._stop.wait(remain)
        finally:
            if self.exit_reason is None and not self._stop.is_set():
                self.exit_reason = "上传线程意外结束（采集或编码链路失效）"
            self._close_resources()

    def _close_resources(self) -> None:
        self._fe.close()
        if self._src is not None:
            self._src.close()
            self._src = None
            self._cap = None
        elif self._cap is not None:
            try:
                self._cap.close()
            except Exception:
                pass
            self._cap = None

    def _on_encoder_built(self, enc: VideoEncoder, w: int, h: int, bitrate: int) -> None:
        get_logger().info(
            "频道[%s] 共享编码器: %s（%dx%d，%d Kbps）",
            self._name,
            enc.name,
            w,
            h,
            bitrate // 1000,
        )

    def _encode_send(
        self,
        bgr: FrameBGR,
        ts_us: int,
        force_key: bool = False,
    ) -> tuple[FrameBGR, bytes, bool] | None:
        ef = self._fe.encode(
            bgr,
            ts_us,
            force_key=force_key,
            scale=1.0,
            quality=self._quality,
            fps=self._fps,
            bitrate=self._bitrate,
        )
        if ef is None:
            return None
        if ef.is_video:
            msg = pack_video(
                ef.data,
                ef.ts,
                keyframe=ef.is_key,
                codec=ef.codec_id,
                seq=self._seq.next(),
            )
        else:
            msg = pack_frame(ef.data, ts_us)
        if not self._send_msg(msg):
            return None
        return ef.frame, msg, ef.is_video

    def _send_key_response(
        self,
        last_frame: FrameBGR | None,
        last_packed: bytes | None,
        last_is_video: bool,
    ) -> bool:
        if last_packed is None:
            return False
        if last_is_video and last_frame is not None:
            res, err = self._fe.force_idr(last_frame)
            if err is not None:
                get_logger().warning("频道[%s] 静止期强制 IDR 失败: %s", self._name, err)
                return False
            if res is None:
                # 编码器不可用或 pre-roll 未出包：仅走自包含 JPEG 兜底，不误发无参考 P 帧。
                return self._send_jpeg_cached(last_frame)
            nal, is_key, _ms, out_ts = res
            if not is_key or self._fe.encoder is None:
                return False
            pkt = pack_video(
                nal,
                out_ts,
                keyframe=True,
                codec=self._fe.encoder.codec_id,
                seq=self._seq.next(),
            )
            if self._send_msg(pkt):
                get_logger().info("频道[%s] 静止期响应关键帧请求（%d 字节）", self._name, len(nal))
                return True
            return False
        return self._send_msg(last_packed)

    def _send_jpeg_cached(self, frame: FrameBGR | None) -> bool:
        if frame is None:
            return False
        try:
            jpeg, _ms = encode_bgr(frame, 1.0, self._quality, 0)
        except Exception as exc:
            get_logger().warning("频道[%s] 缓存帧 JPEG 回退编码失败: %s", self._name, exc)
            return False
        return self._send_msg(pack_frame(jpeg, time.time_ns() // 1000))

    def _run_audio(self) -> None:
        """队友端系统音频环回采集与 Opus 上行线程；无音频硬件时软降级且不影响画面共享。"""
        pipe: AudioCapturePipeline | None = None
        warned = False
        try:
            while not self._stop.is_set():
                if not self._demand.is_set():
                    if pipe is not None:
                        pipe.close()
                        pipe = None
                    self._stop.wait(0.1)
                    continue
                if pipe is None:
                    pipe = AudioCapturePipeline(
                        bitrate=self._audio_bitrate,
                        capture_factory=self._audio_capture_factory,
                    )
                    if not pipe.available:
                        if not warned:
                            warned = True
                            get_logger().warning(
                                "频道[%s] 系统音频环回采集不可用，继续纯画面共享", self._name
                            )
                        pipe.close()
                        pipe = None
                        self._stop.wait(2.0)
                        continue
                    warned = False
                packets = pipe.poll_packets(timeout_s=0.02)
                for pkt in packets:
                    if self._stop.is_set() or not self._demand.is_set():
                        break
                    if not self._send_audio_msg(pkt):
                        return
                if not pipe.available:
                    pipe.close()
                    pipe = None
                    self._stop.wait(1.0)
        finally:
            if pipe is not None:
                pipe.close()

    def _send_audio_msg(self, msg: bytes) -> bool:
        fn = self._audio_send_fn if self._audio_send_fn is not None else self._send_fn
        if fn is not None:
            try:
                return bool(fn(msg))
            except OSError:
                return False
        try:
            send_with_timeout(self._sock, self._tx, msg, 2.0)
            return True
        except OSError:
            return False

    def _send_msg(self, msg: bytes) -> bool:
        """优先通过单写者发送回调异步入队；未提供回调时回退到同步写锁发送。"""
        if self._send_fn is not None:
            try:
                if self._send_fn(msg):
                    return True
                get_logger().warning("频道[%s] 共享发送通道已关闭，已停止", self._name)
                self.exit_reason = "发送失败（连接已断）"
                self._stop.set()
                return False
            except OSError as exc:
                get_logger().warning("频道[%s] 共享发送失败，已停止: %s", self._name, exc)
                self.exit_reason = "发送失败（连接已断）: %s" % exc
                self._stop.set()
                return False
        try:
            send_with_timeout(self._sock, self._tx, msg, 5.0)
            return True
        except OSError as exc:
            get_logger().warning("频道[%s] 共享发送失败，已停止: %s", self._name, exc)
            self.exit_reason = "发送失败（连接已断）: %s" % exc
            self._stop.set()
            return False
