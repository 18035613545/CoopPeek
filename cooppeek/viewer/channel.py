# -*- coding: utf-8 -*-
"""单频道连接、v3.0 挑战-应答认证、视频批解码、质量反馈与房间状态管理。"""

from __future__ import annotations

import json
import math
import secrets
import select
import socket
import ssl
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np

from cooppeek.core.config import cfg_section, safe_float, safe_int
from cooppeek.core.constants import (
    CODEC_H264,
    CODEC_HEVC,
    KDF_SALT_HEX_LEN,
    MAX_USERNAME_LEN,
    MSG_AUDIO,
    MSG_FRAME,
    MSG_VIDEO,
    PBKDF2_ITERATIONS,
    PROTOCOL_VERSION,
    VIDEO_FLAG_KEY,
)
from cooppeek.core.logging import get_logger
from cooppeek.core.win32 import dpapi_decrypt, dpapi_encrypt, parse_addr
from cooppeek.media.audio import AudioPlayer, OpusDecoder
from cooppeek.media.capture import FrameBGR
from cooppeek.media.codec import VideoDecoder
from cooppeek.media.share import ScreenShareSession
from cooppeek.protocol.auth import b64d, b64e, challenge_mac, derive_dk, is_hex_str
from cooppeek.protocol.framing import (
    RecvBuffer,
    VideoPacket,
    client_handshake,
    message_pump,
    pack_msg,
    parse_audio,
    recv_msg,
    send_msg,
    send_with_timeout,
    tune_socket,
)
from cooppeek.protocol.messages import (
    KICK_CODE_ACCOUNT_REVOKED,
    Act,
    QualityFeedback,
    RoomMember,
    RoomState,
    feedback_to_dict,
    parse_feedback,
    parse_kick_msg,
    parse_room_state,
)
from cooppeek.protocol.tls import (
    CertificatePinError,
    normalize_fingerprint,
    wrap_client_socket,
)
from cooppeek.viewer.port import CredResult, ViewerPort

_LATENCY_RING_MAX = 1800
_GAP_WARN_THRESHOLD = 30
_BACKLOG_LAG_MS = 600.0
_BACKLOG_BATCH_THRESHOLD = 12
_BACKLOG_RESYNC_GIVEUP_S = 5.0
_KEY_REQUEST_COOLDOWN_S = 0.5
_SHARE_INVITE_COOLDOWN_S = 10.0
#: 服务端认证错误、断线原因与共享邀请来源名长度上限，防止超长报文撑爆对话框/通知条布局
_MAX_AUTH_MSG_LEN = 200
_MAX_DISCONNECT_REASON_LEN = 200
_MAX_INVITE_FROM_LEN = MAX_USERNAME_LEN
#: 单连接控制消息 FIFO 队列上限与发送线程固定写超时（秒）。
_CTRL_QUEUE_MAX = 64
_SENDER_TIMEOUT_S = 5.0
#: 单次接收循环在 TLS 1.3 突发下最多排空的字节数与额外读取次数，防止小帧洪泛耗尽内存或阻塞 on_tick。
_MAX_DRAIN_BYTES = 256 * 1024
_MAX_DRAIN_READS = 32


def _clamp_ui_text(raw: object, max_len: int, default: str = "") -> str:
    """将服务端发来的界面展示文案归一为可控长度单行可打印文本（不做 HTML 转义，由 Qt PlainText 负责渲染安全）。"""
    text = str(raw or "").replace("\r", " ").replace("\n", " ")
    text = "".join(ch for ch in text if ch.isprintable()).strip()
    if not text:
        return default
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


def classify_disconnect_error(exc: BaseException) -> tuple[str, str]:
    """将非认证连接异常归类为稳定的错误码与用户可读单行说明。"""
    if isinstance(exc, ConnectionRefusedError):
        return "refused", "连接被拒绝，请确认共享端已启动且端口正确"
    if isinstance(exc, socket.gaierror):
        return "dns", "无法解析主机地址，请检查域名或网络连接"
    if isinstance(exc, TimeoutError):
        return "timeout", "连接超时，请检查网络或防火墙设置"
    if isinstance(exc, ssl.SSLError):
        detail = _clamp_ui_text(exc, _MAX_DISCONNECT_REASON_LEN)
        if "timed out" in detail.lower():
            return "timeout", "TLS 握手超时，请检查网络连接"
        return (
            "tls",
            _clamp_ui_text(
                "TLS 安全连接失败：%s" % detail if detail else "TLS 安全连接失败",
                _MAX_DISCONNECT_REASON_LEN,
                default="TLS 安全连接失败",
            ),
        )
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, EOFError)):
        return "eof", "连接已被远端关闭"
    if isinstance(exc, ValueError):
        detail = _clamp_ui_text(exc, _MAX_DISCONNECT_REASON_LEN)
        return (
            "invalid_addr",
            _clamp_ui_text(
                "服务器地址无效：%s" % detail if detail else "服务器地址格式无效",
                _MAX_DISCONNECT_REASON_LEN,
                default="服务器地址格式无效",
            ),
        )

    msg = _clamp_ui_text(exc, _MAX_DISCONNECT_REASON_LEN)
    if isinstance(exc, ConnectionError):
        if "CP03" in msg or "握手" in msg:
            return "handshake", "协议握手失败，请确认共享端已启动且端口正确"
        if "连接停滞" in msg or "追新超时" in msg:
            return "idle", msg or "连接停滞，未收到画面数据"
        if "连接关闭" in msg or "EOF" in msg.upper():
            return "eof", "连接已被远端关闭"
    return "network", msg or "网络连接中断"


@dataclass(slots=True)
class ChannelSnapshot:
    """单频道用于面板/悬浮窗展示的线程安全快照。"""

    name: str
    addr: str
    status: str
    auth_msg: str
    fps: float
    latency_ms: float
    latency_p50: float
    latency_p95: float
    video_mode: bool
    codec_name: str
    watch_source: str
    sharing: bool
    backlog_ms: float
    drop_pct: float
    room_name: str
    auth_pending: bool = False
    auth_error: str = ""
    username: str = ""
    has_saved_auth: bool = False
    kicked: bool = False
    kick_code: str = ""
    kick_reason: str = ""
    disconnect_code: str = ""
    disconnect_reason: str = ""
    reconnect_at: float = 0.0
    share_source_label: str = ""
    share_quality_label: str = ""
    share_demand_active: bool = True
    tls_reason: str = ""
    tls_error: str = ""
    pinned_fp: str = ""
    observed_peer_fp: str = ""


class Channel:
    """单个联机频道：独立接收/解码线程 + 零轮询事件通知 + 按需共享会话。"""

    def __init__(
        self,
        name: str,
        addr: str,
        *,
        auth: dict[str, Any] | None = None,
        cert_fp: str = "",
        owner: ViewerPort | None = None,
        ephemeral: bool = False,
        auto_start: bool = True,
        active: bool = True,
    ) -> None:
        self.name = name
        self.addr = addr
        self.auth: dict[str, Any] = dict(auth) if isinstance(auth, dict) else {}
        raw_fp = cert_fp.strip() if isinstance(cert_fp, str) else ""
        try:
            self.cert_fp = normalize_fingerprint(raw_fp)
        except ValueError:
            # 保留非法非空指纹以在握手阶段 fail-closed，绝不静默降级为 TOFU。
            self.cert_fp = raw_fp
        self.owner = owner
        self.ephemeral = bool(ephemeral)
        self._active = bool(active)

        self.username = str(self.auth.get("username", "") or "")
        self.auth_msg = ""
        self._auth_error_text = ""
        self._last_auth_user = ""
        self._last_auth_mode = "login"
        self.allow_register = True
        self.register_reason = ""
        self.disconnect_code = ""
        self.disconnect_reason = ""
        self.reconnect_at = 0.0
        self._tls_blocked = False
        self.tls_reason = ""
        self.tls_error = ""
        self.observed_peer_fp = ""
        self._password: str | None = None
        self._prompt_blocked_until = 0.0
        self._auth_pending = False
        self._cred_timeout = False
        self._cred_evicted = False
        self._cred_deferred = False
        self._cred_cooldown = False

        viewer_cfg = cfg_section(owner.cfg if owner is not None else {}, "viewer")
        net_cfg = cfg_section(viewer_cfg, "net")
        rc_cfg = cfg_section(viewer_cfg, "reconnect")
        self._rcvbuf = safe_int(net_cfg.get("rcvbuf_kb", 4096), 4096, 0) * 1024
        self._read_idle_s = safe_float(net_cfg.get("read_idle_s", 5.0), 5.0, 0.5, 600.0)
        self._ping_interval = safe_float(viewer_cfg.get("ping_interval_s", 2.0), 2.0, 0.2, 600.0)
        self._fb_interval = safe_float(viewer_cfg.get("feedback_interval_s", 3.0), 3.0, 0.0, 600.0)
        self._backoff_base = safe_float(rc_cfg.get("base_s", 1.0), 1.0, 0.1, 600.0)
        self._backoff_max = safe_float(rc_cfg.get("max_s", 30.0), 30.0, 0.5, 3600.0)
        self._backoff_factor = safe_float(rc_cfg.get("factor", 2.0), 2.0, 1.0, 10.0)
        self._retry_delay = 0.0

        # 解码器延迟到后台接收线程首次解码时打开，避免 UI 线程新增频道阻塞在 FFmpeg 上下文创建上
        self._decoder = VideoDecoder(lazy=True)
        self._dec_lock = threading.Lock()
        self._audio_decoder = OpusDecoder(lazy=True)
        self._audio_lock = threading.Lock()
        audio_muted = bool(viewer_cfg.get("audio_muted", False))
        audio_volume = safe_float(viewer_cfg.get("audio_volume", 1.0), 1.0, 0.0, 1.0)
        self._audio_player = AudioPlayer(muted=audio_muted, volume=audio_volume)
        self.audio_capable = False
        self._got_key = False
        self._resync = False
        self._resync_at = 0.0
        self._gen = 0
        self._video_unavailable_warned = False
        self._key_requested_at = 0.0

        self.video_mode = False
        self.cur_codec = CODEC_H264
        self.status = "connecting"
        self._kicked = False
        self.kick_code = ""
        self.kick_reason = ""
        self.fps = 0.0
        self.latency_ms = 0.0
        self.round_trip_ms = 0.0
        self.last_frame: FrameBGR | None = None
        self.frame_serial = 0
        self.lock = threading.Lock()

        self._tx_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._send_cond = threading.Condition(self._send_lock)
        self._ctrl_queue: deque[tuple[bytes, int | None]] = deque()
        self._ctrl_queue_max = _CTRL_QUEUE_MAX
        self._audio_queue: deque[bytes] = deque()
        self._audio_queue_max = 16
        self._pending_video: bytes | None = None
        self._sender_sock: socket.socket | None = None
        self._sender_stop = threading.Event()
        self._sender_thread: threading.Thread | None = None
        self._sender_active = False
        self._share_lock = threading.RLock()
        self.multiview = False
        self._cap_event = threading.Event()
        self.room_state: RoomState | None = None
        self.watch_source = "local"
        self.share_enabled = False
        self._share: ScreenShareSession | None = None
        self._share_config: dict[str, Any] | None = None
        self._last_share_invite_at: float | None = None

        self._running = True
        self._stop_evt = threading.Event()
        self._sleep_cond = threading.Condition()
        self._wake_requested = False
        self._active_sock: socket.socket | None = None
        self._share_sync_timer: threading.Timer | None = None
        self._recv_thread: threading.Thread | None = None

        self._ping_lock = threading.Lock()
        self._ping_sent: dict[int, float] = {}
        self._fps_times: deque[float] = deque()
        self._latency_samples: deque[int] = deque(maxlen=5)
        self._latency_ring: deque[tuple[float, int]] = deque(maxlen=_LATENCY_RING_MAX)
        self._p_stats_cache: tuple[float, float, float, int] | None = None

        self._lag_base_d: float | None = None
        self._last_video_seq: int | None = None
        self._video_seq_gaps = 0
        self._gap_warned = False
        self._fb_gaps = 0
        self._fb_frames_seen = 0
        self._fb_backlog_ms = 0.0
        self._fb_decode_avg_ms = 0.0
        self._fb_drop_pct = 0.0
        self._fb_src_fps = 0.0
        self._src_ts_samples: deque[tuple[float, int]] = deque()
        self._fb_sent_at = 0.0

        if auto_start:
            self.start()

    def start(self) -> None:
        if self._recv_thread is not None and self._recv_thread.is_alive():
            return
        self._running = True
        self._stop_evt.clear()
        self._recv_thread = threading.Thread(
            target=self._receiver_loop,
            name="channel-recv-%s" % self.name,
            daemon=True,
        )
        self._recv_thread.start()

    def request_stop(self) -> None:
        """非阻塞第一阶段停止：置位退出事件、取消定时器和共享上传。"""
        self._running = False
        self._stop_evt.set()
        with self._sleep_cond:
            self._sleep_cond.notify_all()
        if self._share_sync_timer is not None:
            self._share_sync_timer.cancel()
        with self._share_lock:
            if self._share is not None:
                self._share.signal_stop()
        self._stop_sender(join=False)
        sock = self._active_sock
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def stop(self) -> None:
        """完整停止频道并回收解码器与共享会话资源。"""
        self.request_stop()
        self._stop_share()
        self._stop_sender(join=True)
        th = self._recv_thread
        if th is not None and th is not threading.current_thread():
            th.join(timeout=2.0)
        with self._dec_lock:
            self._decoder.close()
        with self._audio_lock:
            self._audio_player.close()
            self._audio_decoder.close()

    # ---------- 音频控制 ----------

    def set_audio_muted(self, muted: bool) -> None:
        self._audio_player.set_muted(bool(muted))

    def set_audio_volume(self, volume: float) -> None:
        self._audio_player.set_volume(float(volume))

    def flush_audio(self) -> None:
        """清空观看端音频抖动缓冲并复位 Opus 解码器，切源或停用时杜绝旧源残音。"""
        with self._audio_lock:
            self._audio_player.flush()
            self._audio_decoder.reset()

    def _handle_audio_packet(self, payload: bytes | memoryview) -> None:
        if not self._active:
            return
        try:
            pkt = parse_audio(payload)
        except ValueError:
            return
        with self._audio_lock:
            pcm = self._audio_decoder.decode(pkt.data)
            if pcm:
                self._audio_player.push_pcm(pcm)

    # ---------- 对外状态与控制 ----------

    @property
    def is_active(self) -> bool:
        return self._active

    def set_active(self, active: bool) -> None:
        """切换频道的激活状态：非激活时切入待机并跳过解析解码，重新激活时恢复订阅源并请求关键帧。"""
        want = bool(active)
        if want == self._active:
            return
        if not want:
            self._active = False
            self._gen += 1
            # 退出追新状态，防止非激活期间 _on_idle 因未解码关键帧而误判超时重连。
            self._resync = False
            self._resync_at = 0.0
            self.flush_audio()
            sock = self._active_sock
            if sock is not None and self._running and not self._stop_evt.is_set():
                try:
                    self._send_locked(
                        sock,
                        {"action": Act.WATCH.value, "source": "none"},
                        timeout=1.2,
                    )
                except OSError:
                    pass
            return
        with self.lock:
            target = self.watch_source or "local"
            if target != "local" and self.room_state is not None:
                live_sharers = {m.id for m in self.room_state.members if m.sharing}
                if target not in live_sharers:
                    target = "local"
                    self.watch_source = "local"
        self._gen += 1
        self._got_key = False
        self._resync = False
        self._resync_at = 0.0
        self._lag_base_d = None
        self._last_video_seq = None
        self._video_seq_gaps = 0
        self._gap_warned = False
        self._fb_gaps = 0
        self._fb_frames_seen = 0
        with self._dec_lock:
            self._decoder.reset()
        self._active = True
        sock = self._active_sock
        if sock is not None:
            self._key_requested_at = time.monotonic()
            try:
                self._send_locked(
                    sock,
                    {"action": Act.WATCH.value, "source": target},
                    timeout=1.2,
                )
            except OSError:
                pass
            try:
                self._send_locked(
                    sock,
                    {"action": Act.REQ_KEYFRAME.value, "t": time.time_ns()},
                    timeout=1.2,
                )
            except OSError:
                pass
        elif (
            self._auth_pending or self.status == "auth"
        ) and time.monotonic() >= self._prompt_blocked_until:
            # 切到待认证后台频道时立刻唤醒重连，无需等待退避定时器
            self.wake_reconnect()

    def _wait_reconnect(self, delay: float) -> bool:
        """等待重连退避或立即唤醒信号；若已请求停止返回 True。"""
        with self._sleep_cond:
            if not self._running or self._stop_evt.is_set():
                return True
            if self._wake_requested:
                self._wake_requested = False
                return False
            self._sleep_cond.wait(timeout=max(0.0, delay))
            if not self._running or self._stop_evt.is_set():
                return True
            self._wake_requested = False
            return False

    def _clear_disconnect_state(self) -> None:
        """清除非认证断线原因与下次重连时间，供进入 receiving 或认证失败接管时调用。"""
        with self.lock:
            self.disconnect_code = ""
            self.disconnect_reason = ""
            self.reconnect_at = 0.0

    def _clear_tls_blocked_state(self) -> None:
        """清除 TLS 证书拦截暂停状态与已观测对端指纹。"""
        with self.lock:
            self._tls_blocked = False
            self.tls_reason = ""
            self.tls_error = ""
            self.observed_peer_fp = ""

    def _wait_tls_recovery(self) -> bool:
        """在 tls_blocked 状态下无限期等待用户触发证书恢复或停止信号；若已停止返回 True。"""
        with self._sleep_cond:
            while self._running and not self._stop_evt.is_set() and self._tls_blocked:
                if self._wake_requested:
                    self._wake_requested = False
                    if not self._tls_blocked:
                        return False
                    continue
                self._sleep_cond.wait()
            if not self._running or self._stop_evt.is_set():
                return True
            self._wake_requested = False
            return False

    def wake_reconnect(self) -> None:
        """归零重连退避并立即唤醒接收线程，不阻塞调用方。"""
        self._retry_delay = 0.0
        with self.lock:
            self.reconnect_at = 0.0
        with self._sleep_cond:
            self._wake_requested = True
            self._sleep_cond.notify_all()

    def reconnect(self) -> None:
        """清除踢出/暂停状态并手动重新发起连接，不阻塞调用方。"""
        with self._sleep_cond:
            with self.lock:
                self._kicked = False
                self.kick_code = ""
                self.kick_reason = ""
                self.disconnect_code = ""
                self.disconnect_reason = ""
                self.reconnect_at = 0.0
                self.status = "connecting"
            self._retry_delay = 0.0
            self._prompt_blocked_until = 0.0
            need_start = self._recv_thread is None or not self._recv_thread.is_alive()
            if not need_start:
                self._wake_requested = True
                self._sleep_cond.notify_all()
        if need_start:
            self.start()
        self._notify_status()

    def mark_auth_pending(self, msg: str = "") -> None:
        """标记频道处于待认证状态（供后台门控或队列延迟时调用）。"""
        self._auth_pending = True
        self.status = "auth"
        self._clear_disconnect_state()
        if msg:
            self.auth_msg = msg
        elif not self.auth_msg:
            self.auth_msg = self._auth_error_text or "需要登录"
        self._notify_status()

    def retry_auth(self) -> None:
        """清除取消登录冷却并立即唤醒重连认证。"""
        self._prompt_blocked_until = 0.0
        if self.auth_msg == "用户取消登录":
            self.auth_msg = self._auth_error_text or "需要登录"
        self.wake_reconnect()
        self._notify_status()

    def switch_account(self, *, persist: bool = True) -> None:
        """清除已保存凭据与会话认证状态，断开当前连接并立即重新发起认证。"""
        had_saved = bool(self.auth)
        self.username = ""
        self._password = None
        self._last_auth_user = ""
        self._last_auth_mode = "login"
        self._auth_error_text = ""
        self.auth_msg = "需要登录"
        self._auth_pending = True
        self._prompt_blocked_until = 0.0
        self._clear_disconnect_state()
        self.auth = {}
        if persist and had_saved and self.owner is not None:
            try:
                self.owner.save_channels()
            except Exception as exc:
                get_logger().warning("频道[%s] 清除凭据持久化失败: %s", self.name, exc)
        sock = self._active_sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        with self._sleep_cond:
            with self.lock:
                self._kicked = False
                self.kick_code = ""
                self.kick_reason = ""
            self._retry_delay = 0.0
            need_start = self._recv_thread is None or not self._recv_thread.is_alive()
            if not need_start:
                self._wake_requested = True
                self._sleep_cond.notify_all()
        if need_start:
            self.start()
        self._notify_status()

    def reverify_certificate(self, *, persist: bool = True) -> None:
        """清除当前频道的固定 TLS 证书指纹（保留已保存账户凭据），退出 tls_blocked 并立即重连验证。"""
        had_pin = bool(self.cert_fp)
        self.cert_fp = ""
        if persist and had_pin and self.owner is not None:
            try:
                self.owner.save_channels()
            except Exception as exc:
                get_logger().warning("频道[%s] 清除证书指纹持久化失败: %s", self.name, exc)
        with self._sleep_cond:
            with self.lock:
                self._tls_blocked = False
                self.tls_reason = ""
                self.tls_error = ""
                self.observed_peer_fp = ""
                self.disconnect_code = ""
                self.disconnect_reason = ""
                self.reconnect_at = 0.0
                self.status = "connecting"
            self._retry_delay = 0.0
            self._prompt_blocked_until = 0.0
            need_start = self._recv_thread is None or not self._recv_thread.is_alive()
            if not need_start:
                self._wake_requested = True
                self._sleep_cond.notify_all()
        if need_start:
            self.start()
        self._notify_status()

    def update_cert_pin(self, new_fp: str, *, persist: bool = True) -> str:
        """校验并保存新的固定 TLS 证书指纹（保留已保存账户凭据），退出 tls_blocked 并立即重连。"""
        norm_fp = normalize_fingerprint(new_fp)
        if not norm_fp:
            raise ValueError("新证书指纹不能为空")
        self.cert_fp = norm_fp
        if persist and self.owner is not None:
            try:
                self.owner.save_channels()
            except Exception as exc:
                get_logger().warning("频道[%s] 更新证书指纹持久化失败: %s", self.name, exc)
        with self._sleep_cond:
            with self.lock:
                self._tls_blocked = False
                self.tls_reason = ""
                self.tls_error = ""
                self.observed_peer_fp = ""
                self.disconnect_code = ""
                self.disconnect_reason = ""
                self.reconnect_at = 0.0
                self.status = "connecting"
            self._retry_delay = 0.0
            self._prompt_blocked_until = 0.0
            need_start = self._recv_thread is None or not self._recv_thread.is_alive()
            if not need_start:
                self._wake_requested = True
                self._sleep_cond.notify_all()
        if need_start:
            self.start()
        self._notify_status()
        return norm_fp

    @property
    def codec_label(self) -> str:
        if not self.video_mode:
            return "JPEG" if self.fps > 0 else "—"
        return "HEVC" if self.cur_codec == CODEC_HEVC else "H.264"

    @property
    def room_members(self) -> list[RoomMember]:
        with self.lock:
            return list(self.room_state.members) if self.room_state is not None else []

    @property
    def room_name(self) -> str:
        with self.lock:
            return self.room_state.room_name if self.room_state is not None else ""

    @property
    def sharer_members(self) -> list[RoomMember]:
        return [m for m in self.room_members if m.sharing]

    def effective_latency_ms(self) -> float:
        if self.round_trip_ms > 0.0:
            return self.round_trip_ms / 2.0
        return self.latency_ms

    def get_frame(self) -> tuple[int, FrameBGR | None]:
        with self.lock:
            return self.frame_serial, self.last_frame

    def snapshot(self) -> ChannelSnapshot:
        p50, p95, _ = self.latency_percentiles()
        with self.lock:
            fps = self.fps
            lat = self.effective_latency_ms()
            status = self.status
            auth_msg = self.auth_msg
            watch_src = self.watch_source
            rname = self.room_state.room_name if self.room_state else ""
            kicked = self._kicked
            kick_code = self.kick_code
            kick_reason = self.kick_reason
            disconnect_code = self.disconnect_code
            disconnect_reason = self.disconnect_reason
            reconnect_at = self.reconnect_at
            tls_reason = self.tls_reason
            tls_error = self.tls_error
            pinned_fp = self.cert_fp
            observed_peer_fp = self.observed_peer_fp
        with self._share_lock:
            sess = self._share
            sharing = self.share_enabled and sess is not None and sess.alive
            if sharing and sess is not None:
                raw_source = getattr(sess, "source_label", "")
                raw_quality = getattr(sess, "quality_label", "")
                raw_demand = getattr(sess, "demand_active", True)
                share_source_label = raw_source if isinstance(raw_source, str) else ""
                share_quality_label = raw_quality if isinstance(raw_quality, str) else ""
                share_demand_active = raw_demand if isinstance(raw_demand, bool) else True
            else:
                share_source_label = ""
                share_quality_label = ""
                share_demand_active = True
        return ChannelSnapshot(
            name=self.name,
            addr=self.addr,
            status=status,
            auth_msg=auth_msg,
            fps=fps,
            latency_ms=lat,
            latency_p50=p50,
            latency_p95=p95,
            video_mode=self.video_mode,
            codec_name=self.codec_label,
            watch_source=watch_src,
            sharing=sharing,
            backlog_ms=self._fb_backlog_ms,
            drop_pct=self._fb_drop_pct,
            room_name=rname,
            auth_pending=self._auth_pending or status == "auth",
            auth_error=self._auth_error_text,
            username=self.username,
            has_saved_auth=bool(self.auth),
            kicked=kicked,
            kick_code=kick_code,
            kick_reason=kick_reason,
            disconnect_code=disconnect_code,
            disconnect_reason=disconnect_reason,
            reconnect_at=reconnect_at,
            share_source_label=share_source_label,
            share_quality_label=share_quality_label,
            share_demand_active=share_demand_active,
            tls_reason=tls_reason,
            tls_error=tls_error,
            pinned_fp=pinned_fp,
            observed_peer_fp=observed_peer_fp,
        )

    @property
    def share_alive(self) -> bool:
        sess = self._share
        return sess is not None and sess.alive

    def set_share_config(self, config: dict[str, Any] | None) -> None:
        """设置本次共享上传使用的源与画质配置，供 _start_share 创建 ScreenShareSession。"""
        with self._share_lock:
            self._share_config = dict(config) if isinstance(config, dict) else None

    def share_status_message(self) -> str:
        """返回活跃共享会话的实时窗口状态提示（如最小化/离屏暂停），正常或未共享时返回空串。"""
        with self._share_lock:
            sess = self._share
            if not self.share_enabled or sess is None or not sess.alive:
                return ""
            msg = getattr(sess, "status_message", "")
            return msg if isinstance(msg, str) else ""

    def check_share_health(self) -> str | None:
        """巡检共享会话是否意外退出；若已终止则同步发 UNSHARE 并返回原因。"""
        with self._share_lock:
            sess = self._share
            if not self.share_enabled or sess is None or sess.alive:
                return None
            reason = sess.exit_reason or "共享会话意外终止"
            self._share = None
            self.share_enabled = False
        sock = self._active_sock
        if sock is not None:
            try:
                self._send_locked(sock, {"action": Act.UNSHARE.value}, timeout=1.2)
            except OSError:
                pass
        return reason

    def switch_source(self, source: str) -> bool:
        """切换当前订阅源（local / peer:<n>），激活态下发 WATCH/关键帧并作废旧源帧。"""
        source = source or "local"
        if source == "none":
            return False
        with self.lock:
            prev = self.watch_source
            if source == prev:
                return True
            self.watch_source = source
            self.frame_serial += 1
            self.last_frame = None
            self._reset_stats_locked()
        self._got_key = False
        self._resync = False
        self._resync_at = 0.0
        self._last_video_seq = None
        self._video_seq_gaps = 0
        self._gap_warned = False
        self._gen += 1
        with self._dec_lock:
            self._decoder.reset()
        self.flush_audio()
        sock = self._active_sock
        if sock is not None and self._active:
            try:
                self._send_locked(sock, {"action": Act.WATCH.value, "source": source}, timeout=1.2)
            except OSError:
                with self.lock:
                    self.watch_source = prev
                return False
            try:
                self._send_locked(
                    sock, {"action": Act.REQ_KEYFRAME.value, "t": time.time_ns()}, timeout=1.2
                )
            except OSError:
                pass
        self._notify_status()
        return True

    def request_member_share(self, member_id: str) -> bool:
        """向房间内指定成员发送"请开启屏幕共享"请求。"""
        sock = self._active_sock
        if sock is None or not member_id:
            return False
        try:
            self._send_locked(
                sock,
                {"action": Act.SHARE_REQUEST.value, "target": member_id},
                timeout=1.2,
            )
            return True
        except OSError:
            return False

    def set_share(self, enabled: bool) -> tuple[bool, str]:
        """开启或停止本机向当前频道共享屏幕（离线 fail-closed，绝不在未连接时预置开启态）。"""
        want = bool(enabled)
        if not want:
            with self._share_lock:
                self.share_enabled = False
            self._stop_share()
            sock = self._active_sock
            if sock is not None:
                try:
                    self._send_locked(sock, {"action": Act.UNSHARE.value}, timeout=1.2)
                except OSError:
                    pass
            return True, "已停止共享屏幕"
        sock = self._active_sock
        if sock is None:
            with self._share_lock:
                self.share_enabled = False
            return False, "频道尚未连接，连接成功后可开启共享"
        if not self.multiview:
            self._cap_event.wait(timeout=2.0)
        if self._active_sock is not sock:
            with self._share_lock:
                self.share_enabled = False
            return False, "连接已断开，请重连后再开启共享"
        if not self.multiview:
            with self._share_lock:
                self.share_enabled = False
            return False, "服务端未确认支持多人共享"
        with self._share_lock:
            if self._active_sock is not sock:
                self.share_enabled = False
                return False, "连接已断开，请重连后再开启共享"
            self.share_enabled = True
            ok, msg = self._start_share(sock)
            if not ok:
                self.share_enabled = False
            return ok, msg

    def switch_share_source(self, config: dict[str, Any] | None) -> tuple[bool, str]:
        """在不发送 UNSHARE 的前提下热切换当前共享采集源，并保留按需暂停状态。"""
        sock = self._active_sock
        if sock is None:
            return False, "尚未连接到共享端，无法切换共享源"
        if not self.multiview:
            return False, "服务端未确认支持多人共享"
        with self._share_lock:
            if not self.share_enabled:
                return False, "当前未开启屏幕共享"
            old = self._share
            prev_demand = True
            if old is not None:
                raw_demand = getattr(old, "demand_active", True)
                prev_demand = raw_demand if isinstance(raw_demand, bool) else True
            self._share = None
            if isinstance(config, dict):
                self._share_config = dict(config)
        if old is not None:
            old.stop()
        if self._active_sock is not sock or not self.share_enabled:
            self.share_enabled = False
            self._notify_status()
            return False, "连接已断开，无法切换共享源"
        try:
            ok, msg = self._start_share(sock, demand_active=prev_demand)
        except Exception as exc:
            self.share_enabled = False
            self._notify_status()
            return False, "切换共享源失败：%s" % exc
        if not ok:
            self.share_enabled = False
            self._notify_status()
            return False, msg
        self._notify_status()
        return True, "已切换共享源"

    def _start_share(self, sock: socket.socket, *, demand_active: bool = True) -> tuple[bool, str]:
        with self._share_lock:
            if self._share is not None and self._share.alive:
                return True, "正在共享屏幕"
            cfg = self.owner.cfg if self.owner is not None else {}
            share_cfg = dict(self._share_config) if isinstance(self._share_config, dict) else None
            if self._sender_active and self._sender_sock is sock:
                sess = ScreenShareSession(
                    sock,
                    None,
                    cfg,
                    self.name,
                    send_fn=lambda data: self._enqueue_video(sock, data),
                    audio_send_fn=lambda data: self._enqueue_audio(sock, data),
                    share_config=share_cfg,
                )
            else:
                sess = ScreenShareSession(
                    sock,
                    self._tx_lock,
                    cfg,
                    self.name,
                    share_config=share_cfg,
                )
            if not demand_active:
                # 在启动采集线程前先应用按需暂停态，避免无人观看时短暂上传多余帧。
                sess.set_demand(False)
            sess.start()
            self._share = sess
        return True, "已开始共享屏幕"

    def _stop_share(self) -> None:
        with self._share_lock:
            old, self._share = self._share, None
        if old is not None:
            old.stop()

    def _share_sync_after_connect(self, sock: socket.socket) -> None:
        if not self._running or not self.share_enabled or self._active_sock is not sock:
            return
        if self.multiview:
            self._start_share(sock)

    def request_keyframe(self) -> None:
        with self._share_lock:
            sess = self._share
        if sess is not None:
            sess.request_keyframe()

    # ---------- 内部通知 ----------

    def _notify_frame(self) -> None:
        if self.owner is not None:
            try:
                self.owner.notify_frame(self)
            except Exception:
                pass

    def _notify_status(self) -> None:
        if self.owner is not None:
            try:
                self.owner.notify_status(self)
            except Exception:
                pass

    def _notify_room(self) -> None:
        if self.owner is not None:
            try:
                self.owner.notify_room_changed(self)
            except Exception:
                pass

    def _invalidate_media(self) -> None:
        with self.lock:
            self.frame_serial += 1
            self.last_frame = None
            self._reset_stats_locked()
        self._last_video_seq = None
        self._video_seq_gaps = 0
        self._gap_warned = False
        self._notify_status()

    # ---------- 统计与反馈 ----------

    def _note_no_media(self) -> None:
        now = time.monotonic()
        with self.lock:
            cutoff = now - 1.0
            while self._fps_times and self._fps_times[0] <= cutoff:
                self._fps_times.popleft()
            self.fps = float(len(self._fps_times))

    def _reset_stats_locked(self) -> None:
        self._lag_base_d = None
        self.round_trip_ms = 0.0
        self.latency_ms = 0.0
        self.fps = 0.0
        self._fps_times.clear()
        self._latency_samples.clear()
        self._latency_ring.clear()
        self._p_stats_cache = None
        self._src_ts_samples.clear()
        self._fb_backlog_ms = 0.0
        self._fb_drop_pct = 0.0
        self._fb_src_fps = 0.0
        self._fb_gaps = 0
        self._fb_frames_seen = 0

    def _store_frame(self, frame: FrameBGR, ts_us: int) -> None:
        now = time.monotonic()
        latency_us = time.time_ns() // 1000 - ts_us
        fresh = 0 <= latency_us <= 10_000_000
        with self.lock:
            self._fps_times.append(now)
            cutoff = now - 1.0
            while self._fps_times and self._fps_times[0] <= cutoff:
                self._fps_times.popleft()
            if fresh:
                self._latency_samples.append(latency_us)
                self._latency_ring.append((now, latency_us))
            self.frame_serial += 1
            self.last_frame = frame
            self.fps = float(len(self._fps_times))
            self.latency_ms = (
                sum(self._latency_samples) / len(self._latency_samples) / 1000.0
                if self._latency_samples
                else 0.0
            )
        self._notify_frame()

    def latency_percentiles(self) -> tuple[float, float, int]:
        with self.lock:
            now = time.monotonic()
            cache = self._p_stats_cache
            if cache is not None and (now - cache[0]) < 5.0:
                return cache[1], cache[2], cache[3]
            vals = sorted(v for t, v in self._latency_ring if (now - t) <= 30.0)
            n = len(vals)
            if n < 10:
                p50 = p95 = 0.0
            else:
                p50 = vals[min(n - 1, max(0, int(math.ceil(0.50 * n)) - 1))] / 1000.0
                p95 = vals[min(n - 1, max(0, int(math.ceil(0.95 * n)) - 1))] / 1000.0
            self._p_stats_cache = (now, p50, p95, n)
            return p50, p95, n

    def _note_video_seq(self, seq: int) -> None:
        if self._last_video_seq is not None:
            delta = (seq - self._last_video_seq) & 0xFFFFFFFF
            if 1 < delta < 0x80000000:
                gap = delta - 1
                self._video_seq_gaps += gap
                self._fb_gaps += gap
                if not self._gap_warned and self._video_seq_gaps >= _GAP_WARN_THRESHOLD:
                    self._gap_warned = True
                    get_logger().warning(
                        "频道[%s] 视频帧序号缺口累计 %d 帧",
                        self.name,
                        self._video_seq_gaps,
                    )
        self._last_video_seq = seq
        self._fb_frames_seen += 1

    def _note_src_fps(self, ts_us: int) -> None:
        now = time.monotonic()
        self._src_ts_samples.append((now, int(ts_us)))
        cutoff = now - 1.0
        while self._src_ts_samples and self._src_ts_samples[0][0] <= cutoff:
            self._src_ts_samples.popleft()
        if len(self._src_ts_samples) < 2:
            return
        span_us = self._src_ts_samples[-1][1] - self._src_ts_samples[0][1]
        if span_us > 0:
            self._fb_src_fps = (len(self._src_ts_samples) - 1) * 1_000_000.0 / float(span_us)

    def _note_decode_ms(self, ms: float) -> None:
        self._fb_decode_avg_ms = (
            ms if self._fb_decode_avg_ms <= 0.0 else (0.8 * self._fb_decode_avg_ms + 0.2 * ms)
        )

    def _check_backlog(self, sock: socket.socket, batch: list[VideoPacket]) -> None:
        now_us = time.time_ns() // 1000
        oldest_d = float(now_us - batch[0].ts) / 1000.0
        if self._lag_base_d is None or oldest_d < self._lag_base_d:
            self._lag_base_d = oldest_d
        else:
            # 缓慢跟踪时钟漂移，避免长期运行后基线过旧。
            self._lag_base_d = 0.995 * self._lag_base_d + 0.005 * oldest_d
        backlog_ms = max(0.0, oldest_d - self._lag_base_d)
        self._fb_backlog_ms = backlog_ms
        if not self._resync and (
            backlog_ms >= _BACKLOG_LAG_MS or len(batch) >= _BACKLOG_BATCH_THRESHOLD
        ):
            self._resync = True
            self._resync_at = time.monotonic()
            with self._dec_lock:
                self._decoder.reset()
            self._got_key = False
            self._request_keyframe(sock)
            get_logger().warning(
                "频道[%s] 检测到解码积压（%.0f ms / %d 帧），进入追新模式",
                self.name,
                backlog_ms,
                len(batch),
            )

    def _maybe_send_feedback(self, sock: socket.socket) -> None:
        if not self._active or self._fb_interval <= 0.0:
            return
        now = time.monotonic()
        if (now - self._fb_sent_at) < self._fb_interval:
            return
        self._fb_sent_at = now
        seen = self._fb_frames_seen
        gaps = self._fb_gaps
        self._fb_frames_seen = 0
        self._fb_gaps = 0
        total = seen + gaps
        drop_pct = (gaps * 100.0 / total) if total > 0 else 0.0
        self._fb_drop_pct = drop_pct
        fb = QualityFeedback(
            fps=round(self.fps, 1),
            src_fps=round(self._fb_src_fps, 1) if self._fb_src_fps > 0 else None,
            lat_ms=round(self.effective_latency_ms(), 1),
            rtt_ms=round(self.round_trip_ms, 1) if self.round_trip_ms > 0 else None,
            backlog_ms=round(self._fb_backlog_ms, 1),
            drop_pct=round(drop_pct, 2),
            decode_ms=round(self._fb_decode_avg_ms, 2) if self._fb_decode_avg_ms > 0 else None,
        )
        payload: dict[str, Any] = {"action": Act.FEEDBACK.value}
        payload.update(feedback_to_dict(fb))
        try:
            self._send_locked(sock, payload, timeout=1.5)
        except OSError:
            pass

    # ---------- 认证、解码与接收循环 ----------

    def _record_ping_sent(self, ts_ns: int) -> None:
        with self._ping_lock:
            self._ping_sent[ts_ns] = time.monotonic()
            if len(self._ping_sent) > 16:
                oldest = min(self._ping_sent)
                self._ping_sent.pop(oldest, None)

    def _start_sender(self, sock: socket.socket, send_timeout: float = _SENDER_TIMEOUT_S) -> None:
        """启动当前已认证连接的唯一发送线程：先排空控制队列，再发送最新视频帧。"""
        self._stop_sender(join=True)
        with self._send_cond:
            self._ctrl_queue.clear()
            self._audio_queue.clear()
            self._pending_video = None
            self._sender_stop.clear()
            self._sender_sock = sock
            self._sender_active = True
            th = threading.Thread(
                target=self._sender_loop,
                args=(sock, send_timeout),
                name="channel-send-%s" % self.name,
                daemon=True,
            )
            self._sender_thread = th
        th.start()

    def _stop_sender(self, sock: socket.socket | None = None, *, join: bool = True) -> None:
        """停止并按需 join 发送线程，防止陈旧线程写入已关闭或已替换的 socket。"""
        with self._send_cond:
            if sock is not None and self._sender_sock is not None and self._sender_sock is not sock:
                return
            self._sender_stop.set()
            self._sender_active = False
            self._ctrl_queue.clear()
            self._audio_queue.clear()
            self._pending_video = None
            th = self._sender_thread
            self._send_cond.notify_all()
        if join and th is not None and th is not threading.current_thread() and th.is_alive():
            th.join(timeout=2.0)
        if th is None or not th.is_alive():
            with self._send_cond:
                if self._sender_thread is th:
                    self._sender_thread = None

    def _enqueue_video(self, sock: socket.socket, frame: bytes) -> bool:
        """原子覆盖单槽待发视频帧（丢旧保新），不阻塞共享上传线程或控制发送。"""
        with self._send_cond:
            if (
                not self._sender_active
                or self._sender_sock is not sock
                or self._sender_stop.is_set()
            ):
                return False
            self._pending_video = frame
            self._send_cond.notify()
            return True

    def _enqueue_audio(self, sock: socket.socket, packet: bytes) -> bool:
        """向独立有界音频上行队列入队 Opus 包，避免被单槽视频帧覆盖。"""
        with self._send_cond:
            if (
                not self._sender_active
                or self._sender_sock is not sock
                or self._sender_stop.is_set()
            ):
                return False
            while len(self._audio_queue) >= self._audio_queue_max:
                self._audio_queue.popleft()
            self._audio_queue.append(packet)
            self._send_cond.notify()
            return True

    def _send_all_blocking(self, sock: socket.socket, data: bytes, timeout: float) -> None:
        """在共享 TLS 套接字可能短暂切为非阻塞排空时，按时限安全写完完整报文。"""
        send_fn = getattr(sock, "send", None)
        if not callable(send_fn):
            sock.sendall(data)
            return
        view = memoryview(data)
        total = len(view)
        sent = 0
        deadline = time.monotonic() + timeout
        while sent < total:
            try:
                written = send_fn(view[sent:])
                if written <= 0:
                    raise ConnectionError("发送连接已关闭")
                sent += written
            except (ssl.SSLWantWriteError, BlockingIOError):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("发送超时") from None
                try:
                    _, writable, _ = select.select([], [sock], [], min(remaining, 0.2))
                except ValueError as exc:
                    raise ConnectionError("发送套接字已关闭") from exc
                if not writable and (
                    not self._running or self._stop_evt.is_set() or self._sender_stop.is_set()
                ):
                    raise ConnectionError("发送已停止") from None
            except ssl.SSLWantReadError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("发送超时") from None
                try:
                    readable, _, _ = select.select([sock], [], [], min(remaining, 0.2))
                except ValueError as exc:
                    raise ConnectionError("发送套接字已关闭") from exc
                if not readable and (
                    not self._running or self._stop_evt.is_set() or self._sender_stop.is_set()
                ):
                    raise ConnectionError("发送已停止") from None

    def _sender_loop(self, sock: socket.socket, send_timeout: float = _SENDER_TIMEOUT_S) -> None:
        """单写者发送循环：启动时配置一次超时，优先排空控制帧，再写出最新视频帧。"""
        try:
            try:
                sock.settimeout(send_timeout)
            except OSError:
                pass
            while self._running and not self._stop_evt.is_set() and not self._sender_stop.is_set():
                ctrl_item: tuple[bytes, int | None] | None = None
                audio_pkt: bytes | None = None
                video_frame: bytes | None = None
                with self._send_cond:
                    if (
                        not self._ctrl_queue
                        and not self._audio_queue
                        and self._pending_video is None
                    ):
                        self._send_cond.wait(timeout=0.2)
                    if not self._running or self._stop_evt.is_set() or self._sender_stop.is_set():
                        break
                    if self._ctrl_queue:
                        ctrl_item = self._ctrl_queue.popleft()
                    elif self._audio_queue:
                        audio_pkt = self._audio_queue.popleft()
                    elif self._pending_video is not None:
                        video_frame = self._pending_video
                        self._pending_video = None
                if ctrl_item is not None:
                    raw, ping_ts_ns = ctrl_item
                    if ping_ts_ns is not None:
                        # 在实际出队写入网卡前记录发送时刻，避免视频上传拥塞扭曲 RTT 估算。
                        self._record_ping_sent(ping_ts_ns)
                    try:
                        self._send_all_blocking(sock, raw, send_timeout)
                    except OSError as exc:
                        get_logger().debug("频道[%s] 异步发送控制消息失败: %s", self.name, exc)
                        self._close_sock(sock)
                        return
                    continue
                if audio_pkt is not None:
                    try:
                        self._send_all_blocking(sock, audio_pkt, send_timeout)
                    except OSError as exc:
                        get_logger().debug("频道[%s] 异步发送音频包失败: %s", self.name, exc)
                        self._close_sock(sock)
                        return
                    continue
                if video_frame is not None:
                    try:
                        self._send_all_blocking(sock, video_frame, send_timeout)
                    except OSError as exc:
                        get_logger().debug("频道[%s] 异步发送视频帧失败: %s", self.name, exc)
                        self._close_sock(sock)
                        return
        finally:
            with self._send_cond:
                if self._sender_sock is sock:
                    self._sender_active = False
                    self._sender_sock = None
                    self._ctrl_queue.clear()
                    self._audio_queue.clear()
                    self._pending_video = None
                    self._send_cond.notify_all()

    def _send_locked(
        self,
        sock: socket.socket,
        obj: dict[str, Any],
        timeout: float = 5.0,
        *,
        ping_ts_ns: int | None = None,
    ) -> None:
        if self._sender_active and self._sender_sock is sock:
            raw = pack_msg(obj)
            overflow = False
            with self._send_cond:
                if (
                    not self._sender_active
                    or self._sender_sock is not sock
                    or self._sender_stop.is_set()
                ):
                    raise OSError("频道发送通道已关闭")
                if len(self._ctrl_queue) >= self._ctrl_queue_max:
                    self._sender_stop.set()
                    self._sender_active = False
                    self._ctrl_queue.clear()
                    self._pending_video = None
                    self._send_cond.notify_all()
                    overflow = True
                else:
                    self._ctrl_queue.append((raw, ping_ts_ns))
                    self._send_cond.notify()
                    return
            if overflow:
                self._close_sock(sock)
                raise OSError("控制消息发送队列已满")
        data = pack_msg(obj)
        if ping_ts_ns is not None:
            self._record_ping_sent(ping_ts_ns)
        send_with_timeout(sock, self._tx_lock, data, timeout)

    def _request_keyframe(self, sock: socket.socket) -> None:
        now = time.monotonic()
        if (now - self._key_requested_at) < _KEY_REQUEST_COOLDOWN_S:
            return
        self._key_requested_at = now
        try:
            self._send_locked(
                sock, {"action": Act.REQ_KEYFRAME.value, "t": time.time_ns()}, timeout=2.0
            )
        except OSError:
            pass

    def _control_ping_loop(self, sock: socket.socket) -> None:
        while self._running and self._active_sock is sock:
            if self._stop_evt.wait(self._ping_interval):
                return
            if self._active_sock is not sock:
                return
            ts_ns = time.time_ns()
            try:
                self._send_locked(
                    sock,
                    {"action": Act.PING.value, "t": ts_ns},
                    timeout=2.0,
                    ping_ts_ns=ts_ns,
                )
            except OSError:
                return
            self._maybe_send_feedback(sock)

    def _close_sock(self, sock: socket.socket | None) -> None:
        if sock is None:
            return
        try:
            sock.close()
        except OSError:
            pass

    def _ask_tofu_confirm(self, peer_fp: str) -> bool:
        """首次手工直连时向界面确认主机证书指纹（无交互界面时自动 TOFU 固定）。"""
        owner = self.owner
        if owner is None or not getattr(owner, "has_cert_confirm_ui", False):
            return True
        enqueue = getattr(owner, "enqueue_cert_confirm", None)
        if not callable(enqueue):
            return True
        if not self._active or time.monotonic() < self._prompt_blocked_until:
            return False
        deadline = time.monotonic() + 60.0
        while not owner.mainloop_ready.is_set():
            if not self._running or self._stop_evt.is_set() or time.monotonic() >= deadline:
                return False
            if self._stop_evt.wait(0.1):
                return False
        box: dict[str, Any] = {}
        done = threading.Event()
        enqueue(self, peer_fp, done, box)
        waited = 0.0
        while not done.is_set():
            if done.wait(0.5):
                break
            if not self._running or self._stop_evt.is_set() or waited >= 120.0:
                box["trusted"] = False
                done.set()
                return False
            waited += 0.5
        trusted = bool(box.get("trusted"))
        return trusted

    def _connect_tls(self, host: str, port: int, expected_fp: str) -> tuple[socket.socket, str]:
        """建立 TCP 连接并完成强制 TLS 1.3 握手与证书指纹校验，失败自动关闭套接字。"""
        raw_sock = socket.create_connection((host, port), timeout=10.0)
        try:
            tune_socket(raw_sock, rcvbuf=self._rcvbuf, keepalive=True, keepalive_idle=60)
            return wrap_client_socket(raw_sock, expected_fp=expected_fp, timeout=10.0)
        except BaseException:
            self._close_sock(raw_sock)
            raise

    def _open_and_handshake(self, host: str, port: int) -> socket.socket:
        """建立强制 TLS 1.3 连接、校验/固定主机证书指纹并完成 v3.0 握手，失败自动关闭套接字。"""
        sock, peer_fp = self._connect_tls(host, port, self.cert_fp)
        try:
            if not self.cert_fp:
                interactive = bool(
                    self.owner is not None and getattr(self.owner, "has_cert_confirm_ui", False)
                )
                if interactive:
                    # 弹窗确认前先关闭首次探测 TLS 连接，避免用户确认期间占用服务端未认证槽位。
                    self._close_sock(sock)
                    if not self._ask_tofu_confirm(peer_fp):
                        raise CertificatePinError(
                            "未信任主机证书，已拒绝连接",
                            reason="tofu_rejected",
                            expected_fp="",
                            peer_fp=peer_fp,
                        )
                    self.cert_fp = peer_fp
                    if self.owner is not None:
                        try:
                            self.owner.save_channels()
                        except Exception as exc:
                            get_logger().warning("频道[%s] 证书指纹持久化失败: %s", self.name, exc)
                    sock, _recheck_fp = self._connect_tls(host, port, self.cert_fp)
                else:
                    self.cert_fp = peer_fp
                    get_logger().info(
                        "频道[%s] 首次连接已通过 TOFU 固定主机证书指纹（%s…）",
                        self.name,
                        peer_fp[:16],
                    )
                    if self.owner is not None:
                        try:
                            self.owner.save_channels()
                        except Exception as exc:
                            get_logger().warning("频道[%s] 证书指纹持久化失败: %s", self.name, exc)
            try:
                client_handshake(sock, deadline=time.monotonic() + 10.0)
            except Exception as exc:
                raise ConnectionError(
                    "%s · TLS 已通但 CP03 握手未响应，请确认共享端已启动且隧道端口正确" % exc
                ) from exc
            return sock
        except BaseException:
            self._close_sock(sock)
            raise

    def _authenticate(self, sock: socket.socket, host: str, port: int) -> socket.socket | None:
        """纯 v3.0 挑战-应答认证流：PROBE 后先断开再离线弹窗，拿到凭据后重建连接走 CHAL/PROOF。"""
        log = get_logger()
        user = self.username
        password = self._password
        if (not user or not password) and self.auth:
            enc = self.auth.get("password_enc")
            if isinstance(enc, str) and enc:
                password = dpapi_decrypt(enc) or None

        auth_sock = sock
        if not user or not password:
            try:
                sock.settimeout(5.0)
                send_msg(sock, {"action": Act.PROBE.value, "proto": list(PROTOCOL_VERSION)})
                reply = recv_msg(sock, deadline=time.monotonic() + 5.0)
            except Exception as exc:
                self.auth_msg = "认证通信失败: %s" % exc
                return None
            if reply.get("ok"):
                self.auth_msg = ""
                self._auth_error_text = ""
                self._last_auth_mode = "login"
                self.allow_register = True
                self.register_reason = ""
                self._auth_pending = False
                self._prompt_blocked_until = 0.0
                log.info("频道[%s] 匿名接入成功（准入关闭）", self.name)
                return sock
            # 旧版 v3.0 共享端不返回 allow_register 字段，缺省视为允许注册以保持向后兼容。
            raw_allow_reg = reply.get("allow_register")
            self.allow_register = raw_allow_reg if isinstance(raw_allow_reg, bool) else True
            self.register_reason = (
                ""
                if self.allow_register
                else _clamp_ui_text(
                    reply.get("register_reason"),
                    _MAX_AUTH_MSG_LEN,
                    default="服务端已关闭自助注册，请联系共享端添加账户",
                )
            )
            msg_text = _clamp_ui_text(reply.get("msg"), _MAX_AUTH_MSG_LEN)
            if msg_text != "需要登录":
                self.auth_msg = msg_text or "服务端拒绝连接"
                return None

            # 释放探测连接后再弹出凭据对话框，避免用户输入期间占用服务端未认证槽位
            if self._auth_error_text:
                self.auth_msg = self._auth_error_text
            elif not (time.monotonic() < self._prompt_blocked_until and self.auth_msg):
                self.auth_msg = msg_text
            self._close_sock(sock)

            cred = self._ask_credentials()
            if cred is None:
                if self._cred_deferred:
                    self._cred_deferred = False
                    self._auth_pending = True
                    self.auth_msg = self._auth_error_text or self.auth_msg or "需要登录"
                    return None
                if self._cred_cooldown:
                    self._cred_cooldown = False
                    self._auth_pending = True
                    self.auth_msg = self.auth_msg or "用户取消登录"
                    return None
                if self._cred_evicted:
                    self._cred_evicted = False
                    self.auth_msg = "登录请求已被新请求替换，稍后重试"
                    self._retry_delay = 0.0
                    return None
                if self._cred_timeout:
                    self._cred_timeout = False
                    self.auth_msg = "登录等待超时，稍后重试"
                    self._retry_delay = 0.0
                    return None
                self._prompt_blocked_until = time.monotonic() + 30.0
                self._auth_pending = True
                self.auth_msg = "用户取消登录"
                return None
            if not self._running:
                return None
            mode, user, password = cred
            self.username = user
            self._last_auth_mode = mode
            try:
                auth_sock = self._open_and_handshake(host, port)
            except Exception as exc:
                self.auth_msg = "认证通信失败: %s" % exc
                log.warning("频道[%s] 重新连接认证失败: %s", self.name, exc)
                return None
        else:
            mode = "login"
            self._last_auth_mode = mode

        self._last_auth_user = user
        try:
            reply = self._auth_via_challenge(auth_sock, mode, user, password)
        except Exception as exc:
            self.auth_msg = "认证通信失败: %s" % exc
            log.warning("频道[%s] 认证通信失败: %s", self.name, exc)
            if auth_sock is not sock:
                self._close_sock(auth_sock)
            return None

        if reply.get("ok"):
            self._password = password
            enc_pwd = dpapi_encrypt(password)
            if enc_pwd:
                self.auth = {"username": user, "password_enc": enc_pwd}
                if self.owner is not None:
                    try:
                        self.owner.save_channels()
                    except Exception as exc:
                        log.warning("频道[%s] 凭据持久化失败: %s", self.name, exc)
            self.auth_msg = ""
            self._auth_error_text = ""
            self._last_auth_mode = "login"
            self._auth_pending = False
            self._prompt_blocked_until = 0.0
            log.info("频道[%s] 以用户 %s 登录成功", self.name, user)
            return auth_sock

        if auth_sock is not sock:
            self._close_sock(auth_sock)
        err = _clamp_ui_text(reply.get("msg"), _MAX_AUTH_MSG_LEN, default="认证失败")
        self._password = None
        self._auth_pending = True
        if mode == "register":
            self._auth_error_text = "注册失败：%s" % err
            self.auth_msg = self._auth_error_text
            self._retry_delay = 0.0
            return None
        if err in ("用户名或密码错误", "账号不存在"):
            self._auth_error_text = "%s（用户名区分大小写）" % err
            self.auth_msg = "认证失败：%s" % err
            self.username = ""
            self._retry_delay = 0.0
            if self.auth:
                self.auth = {}
                if self.owner is not None:
                    try:
                        self.owner.save_channels()
                    except Exception:
                        pass
            return None
        self._auth_error_text = err
        self.auth_msg = err
        return None

    def _auth_via_challenge(
        self,
        sock: socket.socket,
        mode: str,
        user: str,
        password: str,
    ) -> dict[str, Any]:
        sock.settimeout(10.0)
        send_msg(
            sock,
            {"action": Act.CHAL.value, "mode": mode, "user": user, "proto": list(PROTOCOL_VERSION)},
        )
        chal = recv_msg(sock, deadline=time.monotonic() + 10.0)
        if chal.get("action") != Act.CHAL:
            return chal
        try:
            raw_nonce = chal.get("nonce")
            if not isinstance(raw_nonce, str):
                raise ValueError
            nonce = b64d(raw_nonce)
            iterations = int(chal.get("iter") or 0)
        except (ValueError, TypeError, OverflowError):
            return {"ok": False, "msg": "挑战消息格式非法"}
        if iterations != PBKDF2_ITERATIONS:
            return {"ok": False, "msg": "服务端挑战迭代参数异常，已拒绝登录"}
        if len(nonce) < 16:
            return {"ok": False, "msg": "服务端挑战 nonce 过短，已拒绝登录"}
        salt = secrets.token_hex(KDF_SALT_HEX_LEN // 2) if mode == "register" else chal.get("salt")
        if not is_hex_str(salt, KDF_SALT_HEX_LEN):
            return {"ok": False, "msg": "挑战消息盐值格式非法"}
        dk = derive_dk(password, salt, iterations)
        proof = b64e(challenge_mac(dk, nonce, user))
        if mode == "register":
            body: dict[str, Any] = {
                "action": Act.REG_PROOF.value,
                "user": user,
                "salt": salt,
                "dk": dk.hex(),
                "proof": proof,
                "proto": list(PROTOCOL_VERSION),
            }
        else:
            body = {
                "action": Act.AUTH_PROOF.value,
                "user": user,
                "proof": proof,
                "proto": list(PROTOCOL_VERSION),
            }
        send_msg(sock, body)
        return recv_msg(sock, deadline=time.monotonic() + 10.0)

    def _ask_credentials(self) -> CredResult | None:
        self._cred_timeout = False
        self._cred_evicted = False
        self._cred_deferred = False
        self._cred_cooldown = False
        if not self._active:
            self._cred_deferred = True
            self._auth_pending = True
            self._notify_status()
            return None
        if time.monotonic() < self._prompt_blocked_until:
            self._cred_cooldown = True
            return None
        owner = self.owner
        if owner is None:
            return None
        deadline = time.monotonic() + 60.0
        while not owner.mainloop_ready.is_set():
            if not self._running or self._stop_evt.is_set() or time.monotonic() >= deadline:
                return None
            if self._stop_evt.wait(0.1):
                return None
        box: dict[str, Any] = {}
        done = threading.Event()
        owner.enqueue_cred_request(self, done, box)
        waited = 0.0
        while not done.is_set():
            if done.wait(0.5):
                break
            if not self._running or self._stop_evt.is_set() or waited >= 120.0:
                self._cred_timeout = True
                box["result"] = {"error": TimeoutError("登录等待超时")}
                done.set()
                return None
            waited += 0.5
        result = box.get("result")
        if isinstance(result, dict) and result.get("deferred"):
            self._cred_deferred = True
            self._auth_pending = True
            return None
        if isinstance(result, dict) and "error" in result:
            self._cred_evicted = True
            return None
        if isinstance(result, dict) and "value" in result:
            val = result["value"]
            if isinstance(val, tuple) and len(val) == 3:
                return str(val[0]), str(val[1]), str(val[2])
        return None

    def _decode_video_batch(self, sock: socket.socket, batch: list[VideoPacket]) -> None:
        if not self._decoder.available:
            if not self._video_unavailable_warned:
                self._video_unavailable_warned = True
                get_logger().error("频道[%s] 视频解码器不可用（缺 PyAV）", self.name)
            self.video_mode = False
            self._got_key = False
            return
        last_av_frame: Any = None
        last_ts = 0
        gen = self._gen
        for pkt in batch:
            if gen != self._gen:
                return
            if pkt.codec != self.cur_codec:
                with self._dec_lock:
                    self._decoder.set_codec(pkt.codec)
                self.cur_codec = pkt.codec
                self._got_key = False
                self._request_keyframe(sock)
            if self._resync and not (pkt.flags & VIDEO_FLAG_KEY):
                continue
            if pkt.flags & VIDEO_FLAG_KEY:
                self._got_key = True
                self.video_mode = True
                self._resync = False
            with self._dec_lock:
                t0 = time.perf_counter()
                frames = self._decoder.decode(pkt.nal, convert_to_bgr=False)
                self._note_decode_ms((time.perf_counter() - t0) * 1000.0)
                need_key = self._decoder.needs_keyframe
                if need_key:
                    self._decoder.clear_needs_keyframe()
            if need_key:
                self._got_key = False
                self._request_keyframe(sock)
                frames = []
            if frames and self._got_key:
                last_av_frame = frames[-1]
                last_ts = pkt.ts
            else:
                self._request_keyframe(sock)
        if last_av_frame is not None and gen == self._gen:
            t0 = time.perf_counter()
            last_frame = self._decoder.frame_to_bgr(last_av_frame)
            if last_frame is not None:
                self._note_decode_ms((time.perf_counter() - t0) * 1000.0)
                if gen == self._gen:
                    self._store_frame(last_frame, last_ts)
                    self._retry_delay = 0.0

    def _handle_ctrl(self, payload: bytes | memoryview) -> None:
        try:
            raw = bytes(payload) if isinstance(payload, memoryview) else payload
            msg = json.loads(raw.decode("utf-8"))
        except Exception:
            return
        if not isinstance(msg, dict):
            return
        action = msg.get("action")
        if action == Act.PONG:
            t = msg.get("t")
            if isinstance(t, int) and t > 0:
                with self._ping_lock:
                    t0 = self._ping_sent.pop(t, None)
                rtt = (
                    (time.monotonic() - t0) * 1000.0
                    if t0 is not None
                    else (time.time_ns() - t) / 1_000_000.0
                )
                if 0.0 < rtt < 60_000.0:
                    self.round_trip_ms = rtt
        elif action == Act.CAP:
            self.audio_capable = bool(msg.get("audio"))
            if msg.get("multiview"):
                self.multiview = True
                self._cap_event.set()
                if self.share_enabled and self._active_sock is not None:
                    self._start_share(self._active_sock)
        elif action == Act.ROOM_STATE:
            state = parse_room_state(msg)
            if state is not None:
                with self.lock:
                    prev_state = self.room_state
                    self.multiview = True
                    self.room_state = state
                    live_sharers = {m.id for m in state.members if m.sharing}
                    watching = self.watch_source
                self._cap_event.set()
                if watching != "local" and watching not in live_sharers:
                    stopped_raw = ""
                    for member in state.members:
                        if member.id == watching:
                            stopped_raw = member.name or member.addr or ""
                            break
                    if not stopped_raw and prev_state is not None:
                        for member in prev_state.members:
                            if member.id == watching:
                                stopped_raw = member.name or member.addr or ""
                                break
                    stopped_name = _clamp_ui_text(
                        stopped_raw, _MAX_INVITE_FROM_LEN, default=watching
                    )
                    self.switch_source("local")
                    fallback_owner = self.owner
                    if fallback_owner is not None:
                        fallback_msg = "队友「%s」已停止共享，已自动切回房主画面" % stopped_name

                        def _show_fallback() -> None:
                            fallback_owner.show_panel_status(fallback_msg, error=False)

                        fallback_owner.post_ui(_show_fallback)
                self._notify_room()
        elif action == Act.REQ_KEYFRAME:
            self.request_keyframe()
        elif action == Act.SHARE_INVITE:
            # 已开启本机共享时忽略重复邀请，并对单频道邀请做冷却节流防止弹窗风暴
            if self.share_enabled:
                return
            now = time.monotonic()
            if (
                self._last_share_invite_at is not None
                and (now - self._last_share_invite_at) < _SHARE_INVITE_COOLDOWN_S
            ):
                return
            self._last_share_invite_at = now
            requester = _clamp_ui_text(msg.get("from"), _MAX_INVITE_FROM_LEN) or _clamp_ui_text(
                msg.get("from_addr"), _MAX_INVITE_FROM_LEN, default="队友"
            )
            invite_owner = self.owner
            if invite_owner is not None:

                def _ask_invite() -> None:
                    invite_owner.ask_share_invite(self, requester)

                invite_owner.post_ui(_ask_invite)
        elif action == Act.SHARE_DEMAND:
            active = bool(msg.get("active", True))
            with self._share_lock:
                sess = self._share
            if sess is not None:
                sess.set_demand(active)
                self._notify_status()
        elif action == Act.WATCH_REJECT:
            rej = msg.get("source")
            # 旧版共享端不认识待机目标 "none" 时会回 WATCH_REJECT，静默忽略以避免误报错误横幅。
            if rej == "none":
                return
            with self.lock:
                watching = self.watch_source
            if isinstance(rej, str) and rej == watching and watching != "local":
                self.switch_source("local")
                reject_owner = self.owner
                if reject_owner is not None:

                    def _show_reject() -> None:
                        reject_owner.show_panel_status(
                            "无法观看该队友，频道[%s]已切回本地画面" % self.name,
                            error=True,
                        )

                    reject_owner.post_ui(_show_reject)
        elif action == Act.FB_ADJUST:
            fb = parse_feedback(msg)
            with self._share_lock:
                sess = self._share
            if fb is not None and sess is not None:
                sess.apply_feedback(fb)
        elif action == Act.KICK:
            notice = parse_kick_msg(msg)
            if notice is not None:
                default_reason = (
                    "你的账号已被房主移除"
                    if notice.code == KICK_CODE_ACCOUNT_REVOKED
                    else "你已被房主移出房间"
                )
                reason = _clamp_ui_text(notice.reason, _MAX_AUTH_MSG_LEN, default=default_reason)
                with self.lock:
                    self._kicked = True
                    self.kick_code = notice.code
                    self.kick_reason = reason
                    self.status = "kicked"
                    self.share_enabled = False
                get_logger().warning(
                    "频道[%s] 已被房主断开 (%s): %s", self.name, notice.code, reason
                )
                self._stop_share()
                self._invalidate_media()

    def _receiver_loop(self) -> None:
        log = get_logger()
        from cooppeek.protocol.framing import parse_video

        while self._running:
            with self.lock:
                self.status = "connecting"
                self.reconnect_at = 0.0
            self._invalidate_media()
            self._notify_status()
            sock: socket.socket | None = None
            try:
                host, port = parse_addr(self.addr)
                if self.owner is not None and not self.owner.mainloop_ready.is_set():
                    self.owner.mainloop_ready.wait(timeout=60.0)
                    if not self._running:
                        break
                log.info("频道[%s] 正在连接 %s:%d …", self.name, host, port)
                sock = self._open_and_handshake(host, port)

                if self._auth_error_text:
                    self.auth_msg = self._auth_error_text
                elif (
                    not (time.monotonic() < self._prompt_blocked_until and self.auth_msg)
                    and not self._auth_pending
                ):
                    self.auth_msg = ""
                authed_sock = self._authenticate(sock, host, port)
                if authed_sock is None:
                    self.status = "auth"
                    self._auth_pending = True
                    self.auth_msg = self.auth_msg or self._auth_error_text or "需要登录后观看"
                    self._clear_disconnect_state()
                    self._invalidate_media()
                    raise ConnectionError("认证未通过")
                sock = authed_sock

                sock.settimeout(_SENDER_TIMEOUT_S)
                self._active_sock = sock
                self._start_sender(sock)
                threading.Thread(
                    target=self._control_ping_loop,
                    args=(sock,),
                    name="channel-ping",
                    daemon=True,
                ).start()

                self.status = "receiving"
                self._clear_tls_blocked_state()
                self._clear_disconnect_state()
                self.video_mode = False
                self._got_key = False
                self._resync = False
                self._resync_at = 0.0
                self._gen += 1
                with self._dec_lock:
                    self._decoder.set_codec(self.cur_codec)
                    self._decoder.reset()
                self.multiview = False
                self.audio_capable = False
                self._cap_event.clear()
                try:
                    self._send_locked(
                        sock,
                        {
                            "action": Act.CAP_PROBE.value,
                            "audio": True,
                            "proto": list(PROTOCOL_VERSION),
                        },
                    )
                    if not self._active:
                        self._send_locked(sock, {"action": Act.WATCH.value, "source": "none"})
                    else:
                        if self.watch_source != "local":
                            self._send_locked(
                                sock, {"action": Act.WATCH.value, "source": self.watch_source}
                            )
                        self._send_locked(
                            sock, {"action": Act.REQ_KEYFRAME.value, "t": time.time_ns()}
                        )
                except OSError:
                    pass
                if self._share_sync_timer is not None:
                    self._share_sync_timer.cancel()
                self._share_sync_timer = threading.Timer(
                    2.0, self._share_sync_after_connect, args=(sock,)
                )
                self._share_sync_timer.daemon = True
                self._share_sync_timer.start()
                self._notify_status()

                last_rx = time.monotonic()
                last_media_rx = last_rx
                latest_jpeg: tuple[int, bytes] | None = None
                video_batch: list[VideoPacket] = []

                def _on_idle(now: float, _buf: RecvBuffer) -> str | None:
                    if self._resync and (now - self._resync_at) > _BACKLOG_RESYNC_GIVEUP_S:
                        raise ConnectionError("追新超时未等到关键帧，重连恢复")
                    if (now - last_media_rx) > 1.0:
                        self._note_no_media()
                    if (
                        self._active
                        and self.status == "receiving"
                        and (now - last_media_rx) > self._read_idle_s
                    ):
                        self._request_keyframe(sock)
                    if (now - last_rx) > self._read_idle_s:
                        raise ConnectionError("%.0f 秒未收到数据，连接停滞" % self._read_idle_s)
                    return None

                def _on_buf(event: str, _buf: RecvBuffer, now: float, n_msgs: int) -> None:
                    nonlocal last_rx
                    if event == "post" and n_msgs > 0:
                        last_rx = now

                def _on_tick(now: float, _buf: RecvBuffer) -> str | None:
                    if (now - last_rx) > self._read_idle_s:
                        raise ConnectionError("%.0f 秒未收到完整消息，连接停滞" % self._read_idle_s)
                    return None

                def _on_eof() -> str | None:
                    raise ConnectionError("连接关闭")

                def _on_chunk() -> None:
                    nonlocal latest_jpeg
                    latest_jpeg = None
                    video_batch.clear()

                def _on_message(
                    kind: int, payload: bytes | memoryview, _raw: bytes | None
                ) -> str | None:
                    nonlocal latest_jpeg
                    if kind == MSG_VIDEO:
                        if not self._active:
                            return None
                        try:
                            pkt = parse_video(payload)
                        except ValueError:
                            return None
                        self._note_video_seq(pkt.seq)
                        self._note_src_fps(pkt.ts)
                        video_batch.append(pkt)
                    elif kind == MSG_AUDIO:
                        self._handle_audio_packet(payload)
                    elif kind == MSG_FRAME:
                        if not self._active:
                            return None
                        if len(payload) >= 8:
                            (ts,) = struct.unpack_from(">Q", payload, 0)
                            latest_jpeg = (ts, bytes(memoryview(payload)[8:]))
                    else:
                        self._handle_ctrl(payload)
                        if self._kicked:
                            return "kicked"
                    return None

                def _on_batch(_buf: RecvBuffer) -> None:
                    nonlocal last_media_rx
                    if video_batch:
                        last_media_rx = time.monotonic()
                        if not self._active:
                            return
                        self._check_backlog(sock, video_batch)
                        self._decode_video_batch(sock, video_batch)
                    elif latest_jpeg is not None:
                        last_media_rx = time.monotonic()
                        if not self._active:
                            return
                        ts, data = latest_jpeg
                        self.video_mode = False
                        frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
                        if frame is not None:
                            self._store_frame(frame, ts)  # type: ignore[arg-type]
                            self._retry_delay = 0.0

                message_pump(
                    sock,
                    should_stop=lambda: not self._running or self._kicked,
                    on_idle=_on_idle,
                    on_eof=_on_eof,
                    on_buf=_on_buf,
                    on_tick=_on_tick,
                    on_chunk=_on_chunk,
                    on_message=_on_message,
                    on_batch=_on_batch,
                    max_drain_bytes=_MAX_DRAIN_BYTES,
                    max_drain_reads=_MAX_DRAIN_READS,
                )
            except CertificatePinError as exc:
                self._active_sock = None
                reason = getattr(exc, "reason", "") or "pin_mismatch"
                peer_fp = getattr(exc, "peer_fp", "") or ""
                err_text = _clamp_ui_text(exc, _MAX_AUTH_MSG_LEN, default="主机 TLS 证书校验失败")
                with self.lock:
                    self._tls_blocked = True
                    self.status = "tls_blocked"
                    self.tls_reason = reason
                    self.tls_error = err_text
                    self.observed_peer_fp = peer_fp
                self._auth_pending = False
                self.auth_msg = ""
                self._auth_error_text = ""
                self._clear_disconnect_state()
                log.warning("频道[%s] TLS 证书校验失败（已暂停连接）: %s", self.name, exc)
            except Exception as exc:
                self._active_sock = None
                if self._kicked or self._tls_blocked or self.status in ("auth", "tls_blocked"):
                    self._clear_disconnect_state()
                else:
                    code, reason = classify_disconnect_error(exc)
                    with self.lock:
                        self.disconnect_code = code
                        self.disconnect_reason = reason
                log.warning("频道[%s] 连接断开: %s", self.name, exc)
            finally:
                if self._kicked:
                    self.status = "kicked"
                elif self._tls_blocked:
                    self.status = "tls_blocked"
                elif self.status != "auth":
                    self.status = "disconnected"
                self._active_sock = None
                self.multiview = False
                self.audio_capable = False
                self.flush_audio()
                if self._share_sync_timer is not None:
                    self._share_sync_timer.cancel()
                    self._share_sync_timer = None
                with self._share_lock:
                    was_sharing = self.share_enabled or (
                        self._share is not None and self._share.alive
                    )
                    self.share_enabled = False
                with self.lock:
                    had_room = self.room_state is not None or self.watch_source != "local"
                    self.room_state = None
                    self.watch_source = "local"
                self._stop_sender(sock, join=False)
                self._stop_share()
                self._invalidate_media()
                if had_room:
                    self._notify_room()
                if was_sharing and self._running and not self._kicked:
                    stop_owner = self.owner
                    if stop_owner is not None:
                        stop_msg = "频道[%s] 连接断开，屏幕共享已自动停止" % self.name

                        def _notify_share_stopped() -> None:
                            stop_owner.show_panel_status(stop_msg, error=True)

                        stop_owner.post_ui(_notify_share_stopped)
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                self._stop_sender(sock, join=True)
            if not self._running:
                break
            if self._kicked:
                with self._sleep_cond:
                    if self._kicked:
                        self._recv_thread = None
                        break
            if self._tls_blocked:
                self._notify_status()
                if self._wait_tls_recovery():
                    break
                self._retry_delay = 0.0
                continue
            if self._retry_delay <= 0.0:
                self._retry_delay = self._backoff_base
            delay = self._retry_delay
            if self.status != "auth":
                with self.lock:
                    self.reconnect_at = time.monotonic() + delay
                self._notify_status()
            if self._wait_reconnect(delay):
                break
            with self.lock:
                self.reconnect_at = 0.0
            self._retry_delay = min(self._retry_delay * self._backoff_factor, self._backoff_max)
