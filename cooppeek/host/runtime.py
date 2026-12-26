# -*- coding: utf-8 -*-
"""共享端运行时状态机：客户端账本、单发送者房间广播、采集热更新与快照导出。"""

from __future__ import annotations

import socket
import ssl
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from cooppeek.core.config import cfg_section, normalize_region, safe_float, safe_int, save_config
from cooppeek.core.constants import CODEC_H264, MAX_PENDING_AUTH_PER_IP, ROOM_MEMBER_NAME_MAX
from cooppeek.core.logging import get_logger
from cooppeek.host.client import ClientInfo
from cooppeek.host.frp import FrpManager
from cooppeek.media.capture import MonitorRect
from cooppeek.media.codec import VideoEncoder, normalize_encoder_sel
from cooppeek.protocol.auth import AccountStore
from cooppeek.protocol.framing import pack_msg, send_with_timeout
from cooppeek.protocol.messages import (
    KICK_CODE_ACCOUNT_REVOKED,
    KICK_CODE_KICKED,
    Act,
    RoomMember,
    RoomStateBroadcaster,
    build_kick_msg,
)
from cooppeek.protocol.tls import build_server_ssl_context, ensure_host_certificate

#: 区分"参数未传"与"显式传 None（清空局部区域回全屏）"的哨兵。
UNSET: Any = object()


@dataclass(frozen=True)
class SelfcheckStartResult:
    """外网隧道连通性自检发起结果。"""

    started: bool
    reason: str
    message: str


#: 共享成员超过该时长无上行帧则标记为 stale（无信号）。
MEMBER_STALE_S = 10.0

#: 登录失败滑动窗口与退避锁定默认参数（兼顾 SakuraFrp 共享回环地址场景）。
AUTH_RATE_WINDOW_S = 60.0
AUTH_USER_MAX_FAILURES = 5
AUTH_IP_MAX_FAILURES = 15
AUTH_BASE_COOLDOWN_S = 15.0
AUTH_MAX_COOLDOWN_S = 60.0
AUTH_RATE_MAX_KEYS = 1024

#: 单 IP 自助注册滑动窗口默认参数（允许 SakuraFrp 共享回环下小队成员集中注册，同时阻断洪泛建号）。
REG_RATE_WINDOW_S = 60.0
REG_RATE_MAX_ATTEMPTS = 10
REG_RATE_MAX_KEYS = AUTH_RATE_MAX_KEYS


def format_client_addr(addr: tuple[str, int] | str) -> str:
    """将 socket 地址格式化为易读文本，剥离 IPv4-mapped IPv6 前缀。"""
    if isinstance(addr, tuple):
        host, port = str(addr[0]), addr[1]
        if host[:7].lower() == "::ffff:":
            host = host[7:]
        return "%s:%s" % (host, port)
    text = str(addr)
    return text[7:] if text[:7].lower() == "::ffff:" else text


def _client_ip(addr: Any) -> str | None:
    """提取并规范化对端 IP（剥离 IPv4-mapped IPv6 前缀），无地址时返回 None。"""
    if addr is None:
        return None
    if isinstance(addr, tuple) and addr:
        host = str(addr[0]).strip()
    elif isinstance(addr, str):
        host = addr.strip()
    else:
        return None
    if host[:7].lower() == "::ffff:":
        host = host[7:]
    return host or None


@dataclass
class _RateBucket:
    """单个 IP 或用户名的失败记录与退避冷却状态。"""

    failures: deque[float] = field(default_factory=deque)
    blocked_until: float = 0.0
    strikes: int = 0
    last_seen: float = 0.0


class AuthRateLimiter:
    """线程安全的内存登录频率限制与渐进式退避锁定器。

    按规范化客户端 IP 与目标用户名分别维护滑动窗口失败计数：
    - 用户名桶阈值较严格（默认 60 秒内 5 次失败触发 15s→30s→60s 退避锁定），
      防止针对单一账户的在线暴力猜解，且经 SakuraFrp 本地回环转发时不会误伤其他正常用户；
    - IP 桶阈值略宽（默认 60 秒内 15 次失败），防止单来源对大量随机用户名喷洒试探；
    - 两个映射均设键数上限并按过期 + LRU 淘汰，确保随机用户名洪泛不会耗尽内存。
    """

    def __init__(
        self,
        *,
        window_s: float = AUTH_RATE_WINDOW_S,
        user_max_failures: int = AUTH_USER_MAX_FAILURES,
        ip_max_failures: int = AUTH_IP_MAX_FAILURES,
        base_cooldown_s: float = AUTH_BASE_COOLDOWN_S,
        max_cooldown_s: float = AUTH_MAX_COOLDOWN_S,
        max_keys: int = AUTH_RATE_MAX_KEYS,
    ) -> None:
        self.window_s = max(1.0, float(window_s))
        self.user_max_failures = max(1, int(user_max_failures))
        self.ip_max_failures = max(1, int(ip_max_failures))
        self.base_cooldown_s = max(0.1, float(base_cooldown_s))
        self.max_cooldown_s = max(self.base_cooldown_s, float(max_cooldown_s))
        self.max_keys = max(1, int(max_keys))
        self._lock = threading.Lock()
        self._user_buckets: dict[str, _RateBucket] = {}
        self._ip_buckets: dict[str, _RateBucket] = {}

    def _now(self, now: float | None) -> float:
        return time.monotonic() if now is None else float(now)

    def _prune_bucket(self, bucket: _RateBucket, now: float) -> bool:
        """裁剪窗口外失败时间戳；若无活跃失败且冷却已过则返回 True 表示可回收。"""
        cutoff = now - self.window_s
        while bucket.failures and bucket.failures[0] <= cutoff:
            bucket.failures.popleft()
        return bucket.blocked_until <= now and not bucket.failures

    def _prune_map(self, table: dict[str, _RateBucket], now: float) -> None:
        stale = [key for key, bucket in table.items() if self._prune_bucket(bucket, now)]
        for key in stale:
            table.pop(key, None)

    def _touch_bucket(
        self,
        table: dict[str, _RateBucket],
        key: str,
        now: float,
    ) -> _RateBucket:
        bucket = table.pop(key, None)
        if bucket is None:
            if len(table) >= self.max_keys:
                self._prune_map(table, now)
                while len(table) >= self.max_keys:
                    oldest_key = next(iter(table))
                    table.pop(oldest_key, None)
            bucket = _RateBucket(last_seen=now)
        else:
            if self._prune_bucket(bucket, now):
                bucket = _RateBucket(last_seen=now)
            else:
                bucket.last_seen = now
        table[key] = bucket
        return bucket

    def _record_in_table(
        self,
        table: dict[str, _RateBucket],
        key: str,
        max_failures: int,
        now: float,
    ) -> bool:
        bucket = self._touch_bucket(table, key, now)
        bucket.failures.append(now)
        if len(bucket.failures) >= max_failures:
            bucket.strikes = min(bucket.strikes + 1, 16)
            cooldown = min(self.max_cooldown_s, self.base_cooldown_s * (2 ** (bucket.strikes - 1)))
            bucket.blocked_until = max(bucket.blocked_until, now + cooldown)
            return True
        return bucket.blocked_until > now

    def _retry_after_in_table(
        self,
        table: dict[str, _RateBucket],
        key: str,
        now: float,
    ) -> float:
        bucket = table.get(key)
        if bucket is None:
            return 0.0
        if self._prune_bucket(bucket, now):
            table.pop(key, None)
            return 0.0
        if bucket.blocked_until > now:
            return bucket.blocked_until - now
        return 0.0

    def retry_after(self, addr: Any, user: str = "", *, now: float | None = None) -> float:
        """返回当前剩余冷却秒数（0.0 表示允许尝试）。"""
        cur = self._now(now)
        ip = _client_ip(addr)
        uname = user.strip() if isinstance(user, str) else ""
        with self._lock:
            wait = 0.0
            if uname:
                wait = max(wait, self._retry_after_in_table(self._user_buckets, uname, cur))
            if ip is not None:
                wait = max(wait, self._retry_after_in_table(self._ip_buckets, ip, cur))
            return wait

    def is_blocked(self, addr: Any, user: str = "", *, now: float | None = None) -> bool:
        """判断当前 IP 或目标用户名是否处于冷却/锁定状态。"""
        return self.retry_after(addr, user, now=now) > 0.0

    def record_failure(self, addr: Any, user: str = "", *, now: float | None = None) -> bool:
        """记录一次失败的登录校验，返回是否已触发或处于冷却锁定。"""
        cur = self._now(now)
        ip = _client_ip(addr)
        uname = user.strip() if isinstance(user, str) else ""
        with self._lock:
            blocked = False
            if uname:
                if self._record_in_table(self._user_buckets, uname, self.user_max_failures, cur):
                    blocked = True
            if ip is not None:
                if self._record_in_table(self._ip_buckets, ip, self.ip_max_failures, cur):
                    blocked = True
            return blocked

    def record_success(self, addr: Any, user: str = "", *, now: float | None = None) -> None:
        """登录成功后清空该用户名的失败计数，并从未锁定的 IP 桶扣减对应误输记录。"""
        cur = self._now(now)
        ip = _client_ip(addr)
        uname = user.strip() if isinstance(user, str) else ""
        with self._lock:
            cleared = 0
            if uname:
                user_bucket = self._user_buckets.pop(uname, None)
                if user_bucket is not None:
                    self._prune_bucket(user_bucket, cur)
                    cleared = len(user_bucket.failures)
            if ip is not None and cleared > 0:
                ip_bucket = self._ip_buckets.get(ip)
                if ip_bucket is not None:
                    if self._prune_bucket(ip_bucket, cur):
                        self._ip_buckets.pop(ip, None)
                    elif ip_bucket.blocked_until <= cur:
                        for _ in range(min(cleared, len(ip_bucket.failures))):
                            ip_bucket.failures.pop()
                        if not ip_bucket.failures:
                            self._ip_buckets.pop(ip, None)


class RegistrationRateLimiter:
    """线程安全的单 IP 注册滑动窗口限流器。

    同时计入成功与失败的 REG_PROOF 完成次数，防止 open 注册模式下单个来源快速灌满账户表；
    默认阈值兼顾 SakuraFrp 共享回环地址下多队友同时建号的场景，并设 IP 键数上限防内存膨胀。
    """

    def __init__(
        self,
        *,
        window_s: float = REG_RATE_WINDOW_S,
        max_attempts: int = REG_RATE_MAX_ATTEMPTS,
        max_keys: int = REG_RATE_MAX_KEYS,
    ) -> None:
        self.window_s = max(1.0, float(window_s))
        self.max_attempts = max(1, int(max_attempts))
        self.max_keys = max(1, int(max_keys))
        self._lock = threading.Lock()
        self._ip_attempts: dict[str, deque[float]] = {}

    def _now(self, now: float | None) -> float:
        return time.monotonic() if now is None else float(now)

    def _prune_deque(self, attempts: deque[float], now: float) -> bool:
        cutoff = now - self.window_s
        while attempts and attempts[0] <= cutoff:
            attempts.popleft()
        return not attempts

    def _prune_map(self, now: float) -> None:
        stale = [
            key for key, attempts in self._ip_attempts.items() if self._prune_deque(attempts, now)
        ]
        for key in stale:
            self._ip_attempts.pop(key, None)

    def retry_after(self, addr: Any, *, now: float | None = None) -> float:
        """返回该 IP 下次允许注册前的剩余等待秒数（0.0 表示当前允许）。"""
        cur = self._now(now)
        ip = _client_ip(addr)
        if ip is None:
            return 0.0
        with self._lock:
            attempts = self._ip_attempts.get(ip)
            if attempts is None:
                return 0.0
            if self._prune_deque(attempts, cur):
                self._ip_attempts.pop(ip, None)
                return 0.0
            if len(attempts) >= self.max_attempts:
                return max(0.0, (attempts[0] + self.window_s) - cur)
            return 0.0

    def is_blocked(self, addr: Any, *, now: float | None = None) -> bool:
        """只读检查该 IP 在当前窗口内是否已达到注册上限。"""
        return self.retry_after(addr, now=now) > 0.0

    def try_acquire(self, addr: Any, *, now: float | None = None) -> bool:
        """原子检查并记入一次注册尝试；超限时返回 False 且不继续追加计数。"""
        cur = self._now(now)
        ip = _client_ip(addr)
        if ip is None:
            return True
        with self._lock:
            attempts = self._ip_attempts.pop(ip, None)
            if attempts is None:
                if len(self._ip_attempts) >= self.max_keys:
                    self._prune_map(cur)
                    while len(self._ip_attempts) >= self.max_keys:
                        oldest_key = next(iter(self._ip_attempts))
                        self._ip_attempts.pop(oldest_key, None)
                attempts = deque()
            elif self._prune_deque(attempts, cur):
                attempts = deque()
            if len(attempts) >= self.max_attempts:
                self._ip_attempts[ip] = attempts
                return False
            attempts.append(cur)
            self._ip_attempts[ip] = attempts
            return True


class HostRuntime:
    """共享端核心状态容器，供无头服务与 PySide6 控制台共同操作。"""

    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        accounts: AccountStore | None = None,
        capture_factory: Callable[[str, int, MonitorRect | None], Any] | None = None,
        audio_capture_factory: Callable[[], Any] | None = None,
        cert_dir: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.clients: dict[socket.socket, ClientInfo] = {}
        self._sharers_by_id: dict[str, tuple[socket.socket, ClientInfo]] = {}
        self.clients_lock = threading.Lock()
        self.capture_factory = capture_factory
        self.audio_capture_factory = audio_capture_factory

        host = cfg_section(cfg, "host")
        net_cfg = cfg_section(host, "net")
        codec_cfg = cfg_section(host, "codec")
        capture_cfg = cfg_section(host, "capture")
        audio_cfg = cfg_section(host, "audio")

        self.max_clients = safe_int(net_cfg.get("max_clients", 32), 32, 1, 4096)
        self.msg_timeout = safe_float(net_cfg.get("msg_timeout_s", 15.0), 15.0, 1.0, 600.0)
        self.max_pending_auth = max(4, self.max_clients // 4)
        self.max_pending_auth_per_ip = min(MAX_PENDING_AUTH_PER_IP, self.max_pending_auth)
        self._conn_lock = threading.Lock()
        self._conn_count = 0
        self._pending_count = 0
        self._pending_by_ip: dict[str, int] = {}

        self._peer_key_lock = threading.Lock()
        self._peer_key_at: dict[str, float] = {}
        self._peer_fb_lock = threading.Lock()
        self._peer_fb_at: dict[str, float] = {}
        self._req_lock = threading.Lock()
        self._req_at: dict[tuple[str, str], float] = {}
        self._local_key_at = 0.0
        self._local_key_lock = threading.Lock()

        self._room_state_key: tuple[Any, ...] | None = None
        self._room_state_lock = threading.Lock()
        self._demand_state: dict[str, bool] = {}
        self._demand_lock = threading.Lock()

        self._roster_lock = threading.Lock()
        self._roster_sending = False
        self._roster_dirty = False

        base_kbps = safe_int(codec_cfg.get("bitrate_kbps", 2500), 2500, 64)
        self.up_max_kbps = safe_int(net_cfg.get("upstream_max_kbps", 0), 0, 0) or max(
            600, 2 * base_kbps
        )
        self.up_max_fps = safe_int(net_cfg.get("upstream_max_fps", 0), 0, 0) or max(
            8, 2 * safe_int(host.get("fps", 30), 30, 1, 240)
        )
        self.up_audio_max_kbps = 160.0
        self.up_audio_max_pps = 75.0
        self.audio_enabled = bool(audio_cfg.get("enabled", False))
        self.audio_bitrate_bps = safe_int(audio_cfg.get("bitrate_kbps", 64), 64, 16, 128) * 1000
        self.audio_enabled_evt = threading.Event()
        if self.audio_enabled:
            self.audio_enabled_evt.set()

        self.slot: dict[str, Any] = {
            "raw": None,
            "raw_ts": 0,
            "jpeg": None,
            "ts": 0,
            "video": None,
            "video_ts": 0,
            "is_key": False,
            "video_codec": CODEC_H264,
            "quality": safe_int(host.get("jpeg_quality", 80), 80, 1, 100),
            "scale": safe_float(host.get("scale", 1.0), 1.0, 0.05, 4.0),
            "fps": safe_int(host.get("fps", 30), 30, 1, 240),
            "target_width": safe_int(codec_cfg.get("target_width", 1280) or 0, 1280, 0),
            "encoder_sel": normalize_encoder_sel(codec_cfg.get("encoder", "auto")),
            "encode_ms": 0.0,
            "bitrate": 0,
            "out_w": 0,
            "out_h": 0,
            "monitor": safe_int(capture_cfg.get("monitor", 1), 1, 0),
            "region": normalize_region(capture_cfg.get("region")),
            "backend": "dxgi" if capture_cfg.get("backend") == "dxgi" else "mss",
            "window_hwnd": safe_int(capture_cfg.get("window_hwnd", 0), 0, 0, warn=False) or None,
            "window_title": str(capture_cfg.get("window_title", "") or ""),
        }
        self.slot_lock = threading.Lock()
        self.raw_evt = threading.Event()
        self.enc_evt = threading.Event()
        self.local_demand_evt = threading.Event()
        self._local_demand_active = False
        self._local_paused = False
        self.force_key = False

        self.video_encoder: VideoEncoder | None = None
        self.codec_lock = threading.Lock()
        self.target_bitrate = base_kbps * 1000
        max_kbps = safe_int(codec_cfg.get("max_bitrate_kbps", 6000), 6000, 64)
        self.max_bitrate = max(base_kbps, max_kbps) * 1000
        self.startup_encoder = normalize_encoder_sel(codec_cfg.get("encoder", "auto"))

        self.stats: dict[str, Any] = {
            "capture_fps": 0.0,
            "encode_fps": 0.0,
            "send_fps": 0.0,
            "encode_ms": 0.0,
            "avg_send_ms": 0.0,
            "codec_name": "",
            "keyint": 0,
            "keyframe_total": 0,
            "abr_changes": 0,
            "last_abr_at": 0.0,
            "still": False,
            "egress_bps": 0,
            "capture_window_state": "ok",
            "capture_status": "",
        }
        self.stats_lock = threading.Lock()
        self._net_status: dict[str, Any] = {"state": "unknown", "detail": "未运行自检", "ts": 0.0}

        self.accounts = accounts if accounts is not None else AccountStore()
        self.auth_limiter = AuthRateLimiter()
        self.reg_limiter = RegistrationRateLimiter()
        self.frp = FrpManager(cfg)
        self._next_share_id = 0
        self._next_viewer_id = 0
        self._server: socket.socket | None = None
        self._servers: list[socket.socket] = []
        self._listener_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._listener_gen = 0
        self._rebind_event = threading.Event()
        self._server_thread: threading.Thread | None = None
        self._server_stopped = False
        self._selfcheck_thread: threading.Thread | None = None
        self._selfcheck_lock = threading.Lock()
        self._selfcheck_wake = threading.Event()
        self._selfcheck_port = safe_int(host.get("port", 5700), 5700, 1, 65535)
        self.startup_error: str | None = None
        self.bound_addr = ""
        self._cert_dir = cert_dir
        self._tls_lock = threading.Lock()
        self._ssl_ctx: ssl.SSLContext | None = None
        self._cert_fp = ""

    def ensure_tls(self) -> tuple[ssl.SSLContext, str]:
        """懒加载并缓存主机 TLS 1.3 服务端上下文与 DER SHA-256 指纹。"""
        with self._tls_lock:
            if self._ssl_ctx is not None and self._cert_fp:
                return self._ssl_ctx, self._cert_fp
            cert_path, key_path, fp = ensure_host_certificate(self._cert_dir)
            ctx = build_server_ssl_context(cert_path, key_path)
            self._ssl_ctx = ctx
            self._cert_fp = fp
            return ctx, fp

    def get_cert_fingerprint(self) -> str:
        """返回本机 TLS 证书的 64 位小写十六进制 SHA-256 指纹（必要时自动生成持久化证书）。"""
        _ctx, fp = self.ensure_tls()
        return fp

    def _start_server_locked(self) -> None:
        from cooppeek.host.server import run_server

        if self._server_thread is not None and self._server_thread.is_alive():
            return
        self.stop_event.clear()
        self._selfcheck_wake.clear()
        self._rebind_event.clear()
        self.raw_evt.clear()
        self.enc_evt.clear()
        if self.audio_enabled:
            self.audio_enabled_evt.set()
        else:
            self.audio_enabled_evt.clear()
        self._server_stopped = False
        self.startup_error = None
        self._server_thread = threading.Thread(
            target=run_server,
            args=(self,),
            name="host-server",
            daemon=True,
        )
        self._server_thread.start()

    def start_server(self) -> None:
        with self._lifecycle_lock:
            self._start_server_locked()

    def _reload_runtime_config_locked(self) -> None:
        """在服务停止后从 self.cfg 重载运行参数与编码器偏好，不重建 HostRuntime 实例。"""
        host = cfg_section(self.cfg, "host")
        net_cfg = cfg_section(host, "net")
        codec_cfg = cfg_section(host, "codec")
        capture_cfg = cfg_section(host, "capture")
        audio_cfg = cfg_section(host, "audio")

        self.max_clients = safe_int(net_cfg.get("max_clients", 32), 32, 1, 4096)
        self.msg_timeout = safe_float(net_cfg.get("msg_timeout_s", 15.0), 15.0, 1.0, 600.0)
        self.max_pending_auth = max(4, self.max_clients // 4)
        self.max_pending_auth_per_ip = min(MAX_PENDING_AUTH_PER_IP, self.max_pending_auth)

        base_kbps = safe_int(codec_cfg.get("bitrate_kbps", 2500), 2500, 64)
        self.up_max_kbps = safe_int(net_cfg.get("upstream_max_kbps", 0), 0, 0) or max(
            600, 2 * base_kbps
        )
        self.up_max_fps = safe_int(net_cfg.get("upstream_max_fps", 0), 0, 0) or max(
            8, 2 * safe_int(host.get("fps", 30), 30, 1, 240)
        )
        self.audio_enabled = bool(audio_cfg.get("enabled", False))
        self.audio_bitrate_bps = safe_int(audio_cfg.get("bitrate_kbps", 64), 64, 16, 128) * 1000
        if self.audio_enabled:
            self.audio_enabled_evt.set()
        else:
            self.audio_enabled_evt.clear()

        encoder_sel = normalize_encoder_sel(codec_cfg.get("encoder", "auto"))
        with self.slot_lock:
            self.slot["raw"] = None
            self.slot["raw_ts"] = 0
            self.slot["jpeg"] = None
            self.slot["ts"] = 0
            self.slot["video"] = None
            self.slot["video_ts"] = 0
            self.slot["is_key"] = False
            self.slot["quality"] = safe_int(host.get("jpeg_quality", 80), 80, 1, 100)
            self.slot["scale"] = safe_float(host.get("scale", 1.0), 1.0, 0.05, 4.0)
            self.slot["fps"] = safe_int(host.get("fps", 30), 30, 1, 240)
            self.slot["target_width"] = safe_int(codec_cfg.get("target_width", 1280) or 0, 1280, 0)
            self.slot["encoder_sel"] = encoder_sel
            self.slot["monitor"] = safe_int(capture_cfg.get("monitor", 1), 1, 0)
            self.slot["region"] = normalize_region(capture_cfg.get("region"))
            self.slot["backend"] = "dxgi" if capture_cfg.get("backend") == "dxgi" else "mss"
            self.slot["window_hwnd"] = (
                safe_int(capture_cfg.get("window_hwnd", 0), 0, 0, warn=False) or None
            )
            self.slot["window_title"] = str(capture_cfg.get("window_title", "") or "")
            self.force_key = True

        with self.codec_lock:
            old_enc = self.video_encoder
            self.video_encoder = None
            self.target_bitrate = base_kbps * 1000
            max_kbps = safe_int(codec_cfg.get("max_bitrate_kbps", 6000), 6000, 64)
            self.max_bitrate = max(base_kbps, max_kbps) * 1000
        if old_enc is not None:
            try:
                old_enc.close()
            except Exception:
                pass
        self.startup_encoder = encoder_sel
        self.startup_error = None
        with self._room_state_lock:
            self._room_state_key = None
        with self._demand_lock:
            self._demand_state.clear()

    def _stop_server_locked(
        self,
        *,
        drop_clients: bool = True,
        stop_frp: bool = False,
        timeout: float = 3.0,
    ) -> bool:
        self._server_stopped = True
        self.stop_event.set()
        self._selfcheck_wake.set()
        self.audio_enabled_evt.set()
        self.local_demand_evt.set()
        self.raw_evt.set()
        self.enc_evt.set()
        self._rebind_event.set()

        with self._listener_lock:
            listeners = list(self._servers)
            if self._server is not None and self._server not in listeners:
                listeners.append(self._server)
            self._servers = []
            self._server = None
            self._listener_gen += 1
        for srv in listeners:
            try:
                srv.close()
            except OSError:
                pass

        if drop_clients:
            with self.clients_lock:
                pairs = list(self.clients.items())
                self.clients.clear()
                self._sharers_by_id.clear()
                self._local_demand_active = False
            with self._demand_lock:
                self._demand_state.clear()
            with self._room_state_lock:
                self._room_state_key = None
            for sock, info in pairs:
                info.signal_stop_sender()
                try:
                    sock.close()
                except OSError:
                    pass
            for _sock, info in pairs:
                info.join_sender(timeout=2.0)

        with self.codec_lock:
            old_enc = self.video_encoder
            self.video_encoder = None
        if old_enc is not None:
            try:
                old_enc.close()
            except Exception:
                pass

        if stop_frp:
            self.frp.stop()

        cur_thread = threading.current_thread()
        stopped_ok = True
        srv_th = self._server_thread
        if srv_th is not None and srv_th is not cur_thread:
            srv_th.join(timeout=max(0.1, float(timeout)))
            if srv_th.is_alive():
                stopped_ok = False
            else:
                self._server_thread = None
        elif srv_th is None:
            self._server_thread = None

        sc_th = self._selfcheck_thread
        if sc_th is not None and sc_th is not cur_thread:
            sc_th.join(timeout=1.0)
            if not sc_th.is_alive():
                with self._selfcheck_lock:
                    if self._selfcheck_thread is sc_th:
                        self._selfcheck_thread = None

        with self.stats_lock:
            self.stats["capture_fps"] = 0.0
            self.stats["encode_fps"] = 0.0
            self.stats["send_fps"] = 0.0
            self.stats["egress_bps"] = 0
        return stopped_ok

    def stop_server(
        self,
        *,
        drop_clients: bool = True,
        stop_frp: bool = False,
        timeout: float = 3.0,
    ) -> bool:
        """线程安全地停止监听与工作线程（默认保留 frpc 隧道状态，支持后续进程内重启）。"""
        with self._lifecycle_lock:
            return self._stop_server_locked(
                drop_clients=drop_clients,
                stop_frp=stop_frp,
                timeout=timeout,
            )

    def restart_server(self, *, timeout: float = 3.0) -> tuple[bool, str]:
        """线程安全地在进程内停止服务、重载配置与编码器偏好并重新启动监听。"""
        from cooppeek.host.server import listen_target

        with self._lifecycle_lock:
            stopped = self._stop_server_locked(
                drop_clients=True,
                stop_frp=False,
                timeout=timeout,
            )
            if not stopped:
                return False, "旧服务线程未能及时退出，请稍后重试"
            self._reload_runtime_config_locked()
            self._start_server_locked()
            srv_th = self._server_thread

        deadline = time.monotonic() + min(2.0, max(0.2, float(timeout)))
        while time.monotonic() < deadline:
            if self.startup_error:
                return False, str(self.startup_error)
            if self._server is not None:
                _host, port, _all = listen_target(self.cfg)
                return True, "服务已重启，监听 %s:%d" % (self.bound_addr or "127.0.0.1", port)
            if srv_th is not None and not srv_th.is_alive():
                break
            time.sleep(0.02)
        if self.startup_error:
            return False, str(self.startup_error)
        if self._server is not None:
            _host, port, _all = listen_target(self.cfg)
            return True, "服务已重启，监听 %s:%d" % (self.bound_addr or "127.0.0.1", port)
        return False, "服务重启超时，请检查监听端口或日志"

    def rebind_listener(
        self,
        listen_host: str,
        port: int,
        *,
        connection_mode: str | None = None,
    ) -> tuple[bool, str]:
        """在线切换监听地址与端口并落盘，不重启进程且失败时不主动踢掉已认证客户端。"""
        from cooppeek.host.server import rebind_listener as _rebind_listener

        ok, msg = _rebind_listener(self, listen_host, port, connection_mode=connection_mode)
        if (
            ok
            and not self.stop_event.is_set()
            and self._server_thread is not None
            and not self._server_thread.is_alive()
        ):
            self.start_server()
        return ok, msg

    def acquire_conn(self) -> bool:
        with self._conn_lock:
            if self._conn_count >= self.max_clients:
                return False
            self._conn_count += 1
            return True

    def release_conn(self) -> None:
        with self._conn_lock:
            if self._conn_count > 0:
                self._conn_count -= 1

    def conn_count(self) -> int:
        with self._conn_lock:
            return self._conn_count

    def acquire_pending(self, addr: Any = None) -> bool:
        """扣减全局与单 IP 未认证连接配额，防止单个来源占满全部认证槽位。"""
        ip = _client_ip(addr)
        with self._conn_lock:
            if self._pending_count >= self.max_pending_auth:
                return False
            if ip is not None:
                per_ip = self._pending_by_ip.get(ip, 0)
                if per_ip >= self.max_pending_auth_per_ip:
                    return False
                self._pending_by_ip[ip] = per_ip + 1
            self._pending_count += 1
            return True

    def release_pending(self, addr: Any = None) -> None:
        ip = _client_ip(addr)
        with self._conn_lock:
            if self._pending_count > 0:
                self._pending_count -= 1
            if ip is not None:
                per_ip = self._pending_by_ip.get(ip, 0)
                if per_ip <= 1:
                    self._pending_by_ip.pop(ip, None)
                else:
                    self._pending_by_ip[ip] = per_ip - 1

    def room_name(self) -> str:
        raw = cfg_section(self.cfg, "host").get("room_name", "")
        return raw.strip()[:ROOM_MEMBER_NAME_MAX] if isinstance(raw, str) else ""

    def build_members_locked(self, now: float | None = None) -> list[RoomMember]:
        """调用方须持有 clients_lock：构造当前全部在册房间成员视图。"""
        cur = time.monotonic() if now is None else now
        members: list[RoomMember] = []
        for info in self.clients.values():
            addr_txt = format_client_addr(info.addr)
            display = (info.username or "").strip() or addr_txt
            sharing = bool(info.share_id)
            stale = bool(
                sharing and info.last_up_at > 0.0 and (cur - info.last_up_at) > MEMBER_STALE_S
            )
            members.append(
                RoomMember(
                    id=info.member_id,
                    name=display,
                    addr=addr_txt,
                    sharing=sharing,
                    watching=info.watch_source or "local",
                    stale=stale,
                )
            )
        return members

    def register_sharer(self, info: ClientInfo) -> str:
        with self.clients_lock:
            if info.share_id is not None:
                return info.share_id
            self._next_share_id += 1
            info.share_id = "peer:%d" % self._next_share_id
            info.last_up_at = time.monotonic()
            share_id = info.share_id
            for sock, client in self.clients.items():
                if client is info:
                    self._sharers_by_id[share_id] = (sock, info)
                    break
        self.broadcast_room_state()
        get_logger().info("共享成员 %s 上线：%s（%s）", info.addr, share_id, info.username or "-")
        return share_id

    def get_sharer(self, share_id: str) -> tuple[socket.socket | None, ClientInfo | None]:
        """按 share_id 进行 O(1) 查找活跃共享者（兼容测试直接赋值 info.share_id 的回退扫描）。"""
        with self.clients_lock:
            entry = self._sharers_by_id.get(share_id)
            if entry is not None:
                sock, info = entry
                if self.clients.get(sock) is info and info.share_id == share_id:
                    return sock, info
                self._sharers_by_id.pop(share_id, None)
            for sock, info in self.clients.items():
                if info.share_id == share_id:
                    self._sharers_by_id[share_id] = (sock, info)
                    return sock, info
        return None, None

    def is_local_paused(self) -> bool:
        """返回房主是否已手动暂停本地画面采集与推流。"""
        with self.clients_lock:
            return self._local_paused

    def set_local_paused(self, paused: bool) -> bool:
        """切换房主手动暂停状态并同步本地流水线需求，不断开队友连接或影响队友中继。"""
        want = bool(paused)
        with self.clients_lock:
            changed = self._local_paused != want
            self._local_paused = want
        if changed:
            get_logger().info("房主已%s本地画面共享", "暂停" if want else "恢复")
        self.sync_local_demand()
        return want

    def sync_local_demand(self) -> bool:
        """同步本地媒体流订阅需求：房主暂停或无 local 观众时暂停流水线，0→1 上升沿立即请求关键帧并唤醒。"""
        with self.clients_lock:
            active = (not self._local_paused) and any(
                info.watch_source == "local" for info in self.clients.values()
            )
            if not active:
                self._local_demand_active = False
                if not self.stop_event.is_set():
                    self.local_demand_evt.clear()
                return False
            rising = not self._local_demand_active or not self.local_demand_evt.is_set()
            self._local_demand_active = True
        if rising:
            with self.slot_lock:
                self.force_key = True
        with self.clients_lock:
            if not self._local_demand_active:
                return False
            self.local_demand_evt.set()
        if rising:
            self.raw_evt.set()
            self.enc_evt.set()
        return True

    def sync_peer_demand(self) -> int:
        """同步全部活跃共享成员的按需共享状态：仅在订阅需求变化时下发 SHARE_DEMAND，且不持锁发送。"""
        to_notify: list[tuple[socket.socket, ClientInfo, str, bool]] = []
        with self.clients_lock:
            sharers: list[tuple[socket.socket, ClientInfo, str]] = [
                (sock, info, info.share_id)
                for sock, info in self.clients.items()
                if info.share_id and not info.send_stop.is_set()
            ]
            counts: dict[str, int] = {}
            for info in self.clients.values():
                if info.watch_source:
                    counts[info.watch_source] = counts.get(info.watch_source, 0) + 1
            with self._demand_lock:
                for sock, info, share_id in sharers:
                    active = counts.get(share_id, 0) > 0
                    if self._demand_state.get(share_id) == active:
                        continue
                    self._demand_state[share_id] = active
                    to_notify.append((sock, info, share_id, active))

        sent = 0
        failed: list[socket.socket] = []
        log = get_logger()
        for sock, info, share_id, active in to_notify:
            try:
                info.send_ctrl(sock, {"action": Act.SHARE_DEMAND.value, "active": active})
            except OSError as exc:
                log.debug("向共享成员 %s 下发按需共享状态失败: %s", share_id, exc)
                failed.append(sock)
                continue
            sent += 1
            log.info("成员 %s 当前%s订阅者，已下发按需共享状态", share_id, "有" if active else "无")
        for sock in failed:
            self.drop_client(sock, "控制消息写入失败")
        return sent

    def unregister_sharer(self, info: ClientInfo, *, _broadcast: bool = True) -> bool:
        with self.clients_lock:
            if info.share_id is None:
                return False
            share_id = info.share_id
            info.share_id = None
            self._sharers_by_id.pop(share_id, None)
            # 共享者下线后，立刻把订阅他的观众切回房主画面并要求关键帧，避免空等
            for other in self.clients.values():
                if other.watch_source == share_id:
                    other.watch_source = "local"
                    other.need_key = True
                    other.clear_feedback()
        with self._peer_key_lock:
            self._peer_key_at.pop(share_id, None)
        with self._peer_fb_lock:
            self._peer_fb_at.pop(share_id, None)
        with self._demand_lock:
            self._demand_state.pop(share_id, None)
        if _broadcast:
            self.sync_local_demand()
            self.sync_peer_demand()
            self.broadcast_room_state()
        return True

    def drop_client(
        self, sock: socket.socket, reason: str = "断开", *, _broadcast: bool = True
    ) -> bool:
        """幂等移除客户端并释放连接资源。"""
        with self.clients_lock:
            removed = self.clients.pop(sock, None)
            if removed is not None and removed.share_id is not None:
                self._sharers_by_id.pop(removed.share_id, None)
            remaining = len(self.clients)
        if removed is None:
            return False
        if removed.share_id is not None:
            if not self.unregister_sharer(removed, _broadcast=_broadcast) and _broadcast:
                self.sync_local_demand()
                self.sync_peer_demand()
                self.broadcast_room_state()
        elif _broadcast:
            self.sync_local_demand()
            self.sync_peer_demand()
            self.broadcast_room_state()
        removed.signal_stop_sender()
        try:
            sock.close()
        except OSError:
            pass
        removed.join_sender(timeout=2.0)
        get_logger().info(
            "客户端 %s %s已移除（累计发送 %.1f MB，剩余 %d 个客户端）",
            removed.addr,
            reason,
            removed.total_sent_mb(),
            remaining,
        )
        return True

    def _send_kick_and_drop(
        self,
        targets: list[tuple[socket.socket, ClientInfo]],
        *,
        code: str,
        reason: str,
        drop_reason: str,
        send_timeout: float = 0.5,
    ) -> int:
        """在锁外向目标连接发送 Act.KICK，等待短暂刷出后幂等断开全部目标连接。"""
        if not targets:
            return 0
        raw = pack_msg(build_kick_msg(code=code, reason=reason))
        timeout = max(0.05, float(send_timeout))
        queued: list[ClientInfo] = []
        sync_targets: list[tuple[socket.socket, ClientInfo]] = []
        for sock, info in targets:
            if info.enqueue_kick(raw):
                queued.append(info)
            else:
                sync_targets.append((sock, info))
        deadline = time.monotonic() + timeout
        for sock, info in sync_targets:
            rem = max(0.05, deadline - time.monotonic())
            try:
                send_with_timeout(sock, info._write_lock, raw, rem)
            except OSError as exc:
                get_logger().debug("向 %s 同步发送踢出通知失败: %s", info.addr, exc)
        for info in queued:
            rem = max(0.0, deadline - time.monotonic())
            info.wait_kick_flushed(timeout=rem)
        batch = len(targets) > 1
        dropped = 0
        for sock, _info in targets:
            if self.drop_client(sock, drop_reason, _broadcast=not batch):
                dropped += 1
        if batch and dropped > 0:
            self.sync_local_demand()
            self.sync_peer_demand()
            self.broadcast_room_state()
        return dropped

    def kick_client(
        self,
        member_id: str,
        reason: str = "你已被房主移出房间",
        *,
        code: str = KICK_CODE_KICKED,
        send_timeout: float = 0.5,
    ) -> bool:
        """线程安全地按 member_id 踢出单个在线观看者：先发 Act.KICK 再幂等断开。"""
        target_id = member_id.strip() if isinstance(member_id, str) else ""
        if not target_id:
            return False
        target: tuple[socket.socket, ClientInfo] | None = None
        with self.clients_lock:
            for sock, info in self.clients.items():
                if target_id in (info.member_id, info.share_id, info.viewer_id):
                    target = (sock, info)
                    break
        if target is None:
            return False
        return (
            self._send_kick_and_drop(
                [target],
                code=code,
                reason=reason,
                drop_reason="被房主移出",
                send_timeout=send_timeout,
            )
            > 0
        )

    def kick_all(
        self,
        reason: str = "房主已清空房间",
        *,
        code: str = KICK_CODE_KICKED,
        send_timeout: float = 0.5,
    ) -> int:
        """线程安全地踢出全部在线观看者并保持监听服务继续运行。"""
        with self.clients_lock:
            targets = list(self.clients.items())
        return self._send_kick_and_drop(
            targets,
            code=code,
            reason=reason,
            drop_reason="房主全员清退",
            send_timeout=send_timeout,
        )

    def drop_user_sessions(
        self,
        username: str,
        reason: str = "你的账号已被房主移除",
        *,
        code: str = KICK_CODE_ACCOUNT_REVOKED,
        send_timeout: float = 0.5,
    ) -> int:
        """线程安全地撤销指定用户名的全部活跃会话：先发账号撤销通知再断开连接。"""
        target_user = username.strip() if isinstance(username, str) else ""
        if not target_user:
            return 0
        with self.clients_lock:
            targets = [
                (sock, info)
                for sock, info in self.clients.items()
                if (info.username or "").strip() == target_user
            ]
        return self._send_kick_and_drop(
            targets,
            code=code,
            reason=reason,
            drop_reason="账号已撤销",
            send_timeout=send_timeout,
        )

    def broadcast_room_state(self) -> None:
        """单发送者 + 脏标记合并广播房间成员视图，保证最新快照最后到达且不持锁发送。"""
        with self._roster_lock:
            if self._roster_sending:
                self._roster_dirty = True
                return
            self._roster_sending = True
            self._roster_dirty = False
        try:
            while True:
                failed: list[socket.socket] = []
                with self.clients_lock:
                    snapshot = list(self.clients.items())
                    members = self.build_members_locked() if snapshot else []
                active = [(sock, info) for sock, info in snapshot if not info.send_stop.is_set()]
                if active:
                    rname = self.room_name()
                    broadcaster = RoomStateBroadcaster(rname, members)
                    for sock, info in active:
                        frame = broadcaster.pack_for(info.member_id)
                        if info.sender_active:
                            info.enqueue_room_state(frame)
                            continue
                        try:
                            info.send_raw_sync(sock, frame)
                        except OSError as exc:
                            get_logger().debug("向 %s 推送房间状态失败: %s", info.addr, exc)
                            failed.append(sock)
                for sock in failed:
                    self.drop_client(sock, "控制消息写入失败")
                with self._roster_lock:
                    if not self._roster_dirty:
                        self._roster_sending = False
                        return
                    self._roster_dirty = False
        except BaseException:
            with self._roster_lock:
                self._roster_sending = False
            raise

    def set_audio_enabled(self, enabled: bool, *, persist: bool = True) -> bool:
        """在线切换共享端系统音频采集开关并按需持久化。"""
        want = bool(enabled)
        self.audio_enabled = want
        if want:
            self.audio_enabled_evt.set()
        else:
            self.audio_enabled_evt.clear()
        host = cfg_section(self.cfg, "host")
        if self.cfg.get("host") is not host:
            self.cfg["host"] = host
        audio_cfg = cfg_section(host, "audio")
        if host.get("audio") is not audio_cfg:
            host["audio"] = audio_cfg
        audio_cfg["enabled"] = want
        if not persist:
            return True
        return save_config(self.cfg, "host")

    def update_capture(
        self,
        monitor: Any = UNSET,
        region: Any = UNSET,
        backend: Any = UNSET,
        *,
        window_hwnd: Any = UNSET,
        window_title: Any = UNSET,
        persist: bool = True,
    ) -> bool:
        """在线热更新采集源参数并按需持久化；返回配置是否成功落盘（persist=False 时返回 True）。"""
        host = cfg_section(self.cfg, "host")
        if self.cfg.get("host") is not host:
            self.cfg["host"] = host
        capture = cfg_section(host, "capture")
        if host.get("capture") is not capture:
            host["capture"] = capture
        if monitor is not UNSET:
            monitor = safe_int(monitor, 1, 0)
            capture["monitor"] = monitor
        if region is not UNSET:
            region = normalize_region(region)
            capture["region"] = region
        if backend is not UNSET:
            backend = "dxgi" if backend == "dxgi" else "mss"
            capture["backend"] = backend
        norm_hwnd: int | None = None
        if window_hwnd is not UNSET:
            parsed = safe_int(window_hwnd, 0, 0, warn=False) if window_hwnd is not None else 0
            norm_hwnd = parsed if parsed > 0 else None
            capture["window_hwnd"] = parsed
        if window_title is not UNSET:
            window_title = str(window_title or "")
            capture["window_title"] = window_title
        eff_hwnd = capture.get("window_hwnd")
        if isinstance(eff_hwnd, int) and eff_hwnd > 0:
            capture["mode"] = "window"
        elif capture.get("region") is not None:
            capture["mode"] = "region"
        else:
            capture["mode"] = "monitor"
        saved = True
        if persist:
            saved = save_config(self.cfg, "host")
            if not saved:
                get_logger().warning("采集源配置未能落盘：本次运行内已生效，重启后可能恢复旧值")
        with self.slot_lock:
            if monitor is not UNSET:
                self.slot["monitor"] = monitor
            if region is not UNSET:
                self.slot["region"] = region
            if backend is not UNSET:
                self.slot["backend"] = backend
            if window_hwnd is not UNSET:
                self.slot["window_hwnd"] = norm_hwnd
            if window_title is not UNSET:
                self.slot["window_title"] = window_title
        return saved

    def update_video(
        self,
        *,
        fps: Any = UNSET,
        scale: Any = UNSET,
        target_width: Any = UNSET,
        encoder: Any = UNSET,
        bitrate_kbps: Any = UNSET,
        adaptive: Any = UNSET,
        persist: bool = True,
        apply_bitrate: bool = True,
    ) -> bool:
        """线程安全地更新画质与编码配置，热应用帧率/缩放/分辨率/编码器/码率并刷新 ABR 上限。"""
        host = cfg_section(self.cfg, "host")
        if self.cfg.get("host") is not host:
            self.cfg["host"] = host
        codec = cfg_section(host, "codec")
        if host.get("codec") is not codec:
            host["codec"] = codec
        perf = cfg_section(host, "perf")
        if host.get("perf") is not perf:
            host["perf"] = perf

        new_fps: int | None = None
        new_scale: float | None = None
        new_target_width: int | None = None
        new_encoder: str | None = None
        new_bitrate_bps: int | None = None

        if fps is not UNSET:
            new_fps = safe_int(fps, 30, 1, 240)
            host["fps"] = new_fps
        if scale is not UNSET:
            new_scale = round(safe_float(scale, 1.0, 0.05, 4.0), 2)
            host["scale"] = new_scale
        if target_width is not UNSET:
            raw_tw = 0 if target_width is None else target_width
            new_target_width = safe_int(raw_tw, 1280, 0)
            codec["target_width"] = new_target_width
        if encoder is not UNSET:
            new_encoder = normalize_encoder_sel(encoder)
            codec["encoder"] = new_encoder
        if bitrate_kbps is not UNSET:
            kbps = safe_int(bitrate_kbps, 2500, 64)
            codec["bitrate_kbps"] = kbps
            new_bitrate_bps = kbps * 1000
        if adaptive is not UNSET:
            perf["adaptive"] = bool(adaptive)

        saved = True
        if persist:
            saved = save_config(self.cfg, "host")
            if not saved:
                get_logger().warning("画质配置未能落盘：本次运行内已生效，重启后可能恢复旧值")

        encoder_changed = False
        if (
            new_fps is not None
            or new_scale is not None
            or new_target_width is not None
            or new_encoder is not None
        ):
            with self.slot_lock:
                if new_fps is not None:
                    self.slot["fps"] = new_fps
                if new_scale is not None:
                    self.slot["scale"] = new_scale
                if new_target_width is not None:
                    self.slot["target_width"] = new_target_width
                if new_encoder is not None:
                    prev_encoder = normalize_encoder_sel(self.slot.get("encoder_sel", "auto"))
                    self.slot["encoder_sel"] = new_encoder
                    if new_encoder != prev_encoder:
                        encoder_changed = True
                        self.force_key = True
        if encoder_changed:
            self.raw_evt.set()
            if new_encoder == "jpeg":
                with self.codec_lock:
                    self.video_encoder = None
                with self.stats_lock:
                    self.stats["codec_name"] = "jpeg"

        if new_bitrate_bps is not None:
            with self.codec_lock:
                self.target_bitrate = new_bitrate_bps
                self.max_bitrate = new_bitrate_bps
            if apply_bitrate and new_encoder != "jpeg":
                from cooppeek.host.server import _set_encoder_bitrate

                _set_encoder_bitrate(self, new_bitrate_bps)

        return saved

    def apply_target_bitrate(self) -> bool:
        """将当前目标码率下发至运行中的编码器（可在后台线程调用以避免阻塞 UI）。"""
        from cooppeek.host.server import _set_encoder_bitrate

        with self.codec_lock:
            target_bps = int(self.target_bitrate)
        return _set_encoder_bitrate(self, target_bps)

    def set_net_status(self, state: str, detail: str) -> None:
        with self.stats_lock:
            self._net_status = {"state": state, "detail": detail, "ts": time.time()}

    def ensure_tunnel_selfcheck(
        self,
        port: int | None = None,
        *,
        delay: float = 0.0,
    ) -> SelfcheckStartResult:
        from cooppeek.host.server import listen_target, start_tunnel_selfcheck

        target_port = listen_target(self.cfg)[1] if port is None else int(port)
        try:
            return start_tunnel_selfcheck(self, target_port, delay=delay)
        except Exception as exc:
            get_logger().debug("启动隧道自检失败: %s", exc)
            return SelfcheckStartResult(False, "error", "启动隧道自检失败：%s" % exc)

    def get_snapshot(self) -> dict[str, Any]:
        """线程安全地导出供 Host 控制台渲染的状态快照（统计计算在锁外完成）。"""
        with self.clients_lock:
            infos = list(self.clients.values())
            local_paused = self._local_paused
        now_mono = time.monotonic()
        client_rows: list[dict[str, Any]] = []
        for info in infos:
            fb, fb_at = info.latest_feedback()
            client_rows.append(
                {
                    "member_id": info.member_id,
                    "addr": format_client_addr(info.addr),
                    "username": info.username or "",
                    "uptime_s": now_mono - info.connected_at,
                    "rate_kbps": info.rate_kbps(now_mono),
                    "total_mb": info.total_sent_mb(),
                    "dropped_frames": info.dropped_frames,
                    "sharing": bool(info.share_id),
                    "watch_source": info.watch_source,
                    "fb": fb,
                    "fb_age_s": (now_mono - fb_at) if fb_at > 0.0 else None,
                }
            )
        with self.stats_lock:
            perf = dict(self.stats)
            net_status = dict(self._net_status)
        host_cfg = cfg_section(self.cfg, "host")
        with self.slot_lock:
            perf["quality"] = self.slot["quality"]
            perf["scale"] = self.slot["scale"]
            perf["fps_now"] = self.slot["fps"]
            perf["bitrate_kbps"] = int(self.slot["bitrate"]) // 1000
            perf["out_w"] = self.slot["out_w"]
            perf["out_h"] = self.slot["out_h"]
            capture = {
                "monitor": self.slot["monitor"],
                "region": self.slot["region"],
                "backend": self.slot["backend"],
                "window_hwnd": self.slot.get("window_hwnd"),
                "window_title": self.slot.get("window_title", ""),
            }
        from cooppeek.host.server import normalize_connection_mode

        raw_listen = host_cfg.get("listen_host")
        listen_host = (
            raw_listen.strip()
            if isinstance(raw_listen, str) and raw_listen.strip()
            else "127.0.0.1"
        )
        return {
            "connection_mode": normalize_connection_mode(self.cfg),
            "listen_host": listen_host,
            "port": safe_int(host_cfg.get("port", 5700), 5700, 1, 65535, clamp=False),
            "room_name": self.room_name(),
            "public_addr": str(cfg_section(host_cfg, "frp").get("public_addr", "") or ""),
            "auth_enabled": bool(cfg_section(host_cfg, "auth").get("enabled", True)),
            "clients": client_rows,
            "perf": perf,
            "capture": capture,
            "frp_running": self.frp.is_running(),
            "server_up": self._server is not None,
            "server_stopped": bool(self._server_stopped),
            "bound_addr": self.bound_addr or "0.0.0.0",
            "startup_error": self.startup_error,
            "net_status": net_status,
            "cert_fingerprint": self._cert_fp,
            "local_paused": local_paused,
        }

    def shutdown(self) -> None:
        with self._lifecycle_lock:
            self._stop_server_locked(drop_clients=True, stop_frp=True, timeout=3.0)
