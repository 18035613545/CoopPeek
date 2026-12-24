# -*- coding: utf-8 -*-
"""共享端运行时状态机：客户端账本、单发送者房间广播、采集热更新与快照导出。"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable
from typing import Any

from cooppeek.core.config import cfg_section, normalize_region, safe_float, safe_int, save_config
from cooppeek.core.constants import CODEC_H264, MAX_PENDING_AUTH_PER_IP, ROOM_MEMBER_NAME_MAX
from cooppeek.core.logging import get_logger
from cooppeek.host.client import ClientInfo
from cooppeek.host.frp import FrpManager
from cooppeek.media.capture import MonitorRect
from cooppeek.media.codec import VideoEncoder
from cooppeek.protocol.auth import AccountStore
from cooppeek.protocol.messages import RoomMember, build_room_state

#: 区分"参数未传"与"显式传 None（清空局部区域回全屏）"的哨兵。
UNSET: Any = object()

#: 共享成员超过该时长无上行帧则标记为 stale（无信号）。
MEMBER_STALE_S = 10.0


def format_client_addr(addr: tuple[str, int] | str) -> str:
    """将 socket 地址格式化为易读文本，剥离 IPv4-mapped IPv6 前缀。"""
    if isinstance(addr, tuple):
        host, port = str(addr[0]), addr[1]
        if host.startswith("::ffff:"):
            host = host[7:]
        return "%s:%s" % (host, port)
    text = str(addr)
    return text[7:] if text.startswith("::ffff:") else text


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
    if host.startswith("::ffff:"):
        host = host[7:]
    return host or None


class HostRuntime:
    """共享端核心状态容器，供无头服务与 PySide6 控制台共同操作。"""

    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        accounts: AccountStore | None = None,
        capture_factory: Callable[[str, int, MonitorRect | None], Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.clients: dict[socket.socket, ClientInfo] = {}
        self.clients_lock = threading.Lock()
        self.capture_factory = capture_factory

        host = cfg_section(cfg, "host")
        net_cfg = cfg_section(host, "net")
        codec_cfg = cfg_section(host, "codec")
        capture_cfg = cfg_section(host, "capture")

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

        self._roster_lock = threading.Lock()
        self._roster_sending = False
        self._roster_dirty = False

        base_kbps = safe_int(codec_cfg.get("bitrate_kbps", 2500), 2500, 64)
        self.up_max_kbps = safe_int(net_cfg.get("upstream_max_kbps", 0), 0, 0) or max(600, 2 * base_kbps)
        self.up_max_fps = safe_int(net_cfg.get("upstream_max_fps", 0), 0, 0) or max(
            8, 2 * safe_int(host.get("fps", 30), 30, 1, 240)
        )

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
            "encode_ms": 0.0,
            "bitrate": 0,
            "out_w": 0,
            "out_h": 0,
            "monitor": safe_int(capture_cfg.get("monitor", 1), 1, 0),
            "region": normalize_region(capture_cfg.get("region")),
            "backend": "dxgi" if capture_cfg.get("backend") == "dxgi" else "mss",
        }
        self.slot_lock = threading.Lock()
        self.raw_evt = threading.Event()
        self.enc_evt = threading.Event()
        self.local_demand_evt = threading.Event()
        self._local_demand_active = False
        self.force_key = False

        self.video_encoder: VideoEncoder | None = None
        self.codec_lock = threading.Lock()
        self.target_bitrate = base_kbps * 1000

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
        }
        self.stats_lock = threading.Lock()
        self._net_status: dict[str, Any] = {"state": "unknown", "detail": "未运行自检", "ts": 0.0}

        self.accounts = accounts if accounts is not None else AccountStore()
        self.frp = FrpManager(cfg)
        self._next_share_id = 0
        self._next_viewer_id = 0
        self._server: socket.socket | None = None
        self._servers: list[socket.socket] = []
        self._server_thread: threading.Thread | None = None
        self._selfcheck_thread: threading.Thread | None = None
        self.startup_error: str | None = None
        self.bound_addr = ""
        self.listen_dual_loopback = False

    def start_server(self) -> None:
        from cooppeek.host.server import run_server

        if self._server_thread is not None and self._server_thread.is_alive():
            return
        self._server_thread = threading.Thread(
            target=run_server, args=(self,), name="host-server", daemon=True,
        )
        self._server_thread.start()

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
        self.broadcast_room_state()
        get_logger().info("共享成员 %s 上线：%s（%s）", info.addr, share_id, info.username or "-")
        return share_id

    def sync_local_demand(self) -> bool:
        """同步本地媒体流订阅需求：无 local 观众时暂停流水线，0→1 上升沿立即请求关键帧并唤醒。"""
        with self.clients_lock:
            active = any(info.watch_source == "local" for info in self.clients.values())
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

    def unregister_sharer(self, info: ClientInfo) -> bool:
        with self.clients_lock:
            if info.share_id is None:
                return False
            share_id = info.share_id
            info.share_id = None
            # 共享者下线后，立刻把订阅他的观众切回房主画面并要求关键帧，避免空等
            for other in self.clients.values():
                if other.watch_source == share_id:
                    other.watch_source = "local"
                    other.need_key = True
        with self._peer_key_lock:
            self._peer_key_at.pop(share_id, None)
        with self._peer_fb_lock:
            self._peer_fb_at.pop(share_id, None)
        self._demand_state.pop(share_id, None)
        self.sync_local_demand()
        self.broadcast_room_state()
        return True

    def drop_client(self, sock: socket.socket, info: ClientInfo, reason: str = "断开") -> bool:
        """幂等移除客户端并释放连接资源。"""
        with self.clients_lock:
            removed = self.clients.pop(sock, None)
            remaining = len(self.clients)
        if removed is None:
            return False
        if removed.share_id is not None:
            if not self.unregister_sharer(removed):
                self.sync_local_demand()
                self.broadcast_room_state()
        else:
            self.sync_local_demand()
            self.broadcast_room_state()
        removed.stop_sender()
        try:
            sock.close()
        except OSError:
            pass
        get_logger().info(
            "客户端 %s %s已移除（累计发送 %.1f MB，剩余 %d 个客户端）",
            removed.addr, reason, removed.total_sent_mb(), remaining,
        )
        return True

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
                failed: list[tuple[socket.socket, ClientInfo]] = []
                with self.clients_lock:
                    snapshot = list(self.clients.items())
                    members = self.build_members_locked()
                rname = self.room_name()
                for sock, info in snapshot:
                    try:
                        msg = build_room_state(rname, info.member_id, members)
                        info.send_ctrl(sock, msg)
                    except OSError as exc:
                        get_logger().debug("向 %s 推送房间状态失败: %s", info.addr, exc)
                        failed.append((sock, info))
                for sock, info in failed:
                    self.drop_client(sock, info, "控制消息写入失败")
                with self._roster_lock:
                    if not self._roster_dirty:
                        self._roster_sending = False
                        return
                    self._roster_dirty = False
        except BaseException:
            with self._roster_lock:
                self._roster_sending = False
            raise

    def update_capture(
        self,
        monitor: Any = UNSET,
        region: Any = UNSET,
        backend: Any = UNSET,
    ) -> bool:
        """在线热更新采集源参数并持久化；返回配置是否成功落盘。"""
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
        return saved

    def set_net_status(self, state: str, detail: str) -> None:
        with self.stats_lock:
            self._net_status = {"state": state, "detail": detail, "ts": time.time()}

    def ensure_tunnel_selfcheck(self, port: int | None = None) -> None:
        from cooppeek.host.server import listen_target, start_tunnel_selfcheck

        target_port = listen_target(self.cfg)[1] if port is None else int(port)
        try:
            start_tunnel_selfcheck(self, target_port)
        except Exception as exc:
            get_logger().debug("启动隧道自检失败: %s", exc)

    def get_snapshot(self) -> dict[str, Any]:
        """线程安全地导出供 Host 控制台渲染的状态快照（统计计算在锁外完成）。"""
        with self.clients_lock:
            infos = list(self.clients.values())
        now_mono = time.monotonic()
        client_rows: list[dict[str, Any]] = []
        for info in infos:
            fb, fb_at = info.latest_feedback()
            client_rows.append({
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
            })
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
            }
        return {
            "port": safe_int(host_cfg.get("port", 5700), 5700, 1, 65535, clamp=False),
            "room_name": self.room_name(),
            "public_addr": str(cfg_section(host_cfg, "frp").get("public_addr", "") or ""),
            "auth_enabled": bool(cfg_section(host_cfg, "auth").get("enabled", True)),
            "clients": client_rows,
            "perf": perf,
            "capture": capture,
            "frp_running": self.frp.is_running(),
            "server_up": self._server is not None,
            "bound_addr": self.bound_addr or "0.0.0.0",
            "startup_error": self.startup_error,
            "net_status": net_status,
        }

    def shutdown(self) -> None:
        self.stop_event.set()
        self.local_demand_evt.set()
        self.raw_evt.set()
        self.enc_evt.set()
        listeners = list(self._servers)
        if self._server is not None and self._server not in listeners:
            listeners.append(self._server)
        for srv in listeners:
            try:
                srv.close()
            except OSError:
                pass
        self._servers = []
        self._server = None
        with self.clients_lock:
            pairs = list(self.clients.items())
        for sock, info in pairs:
            info.stop_sender()
            try:
                sock.close()
            except OSError:
                pass
        self.frp.stop()
        if self._server_thread is not None:
            self._server_thread.join(timeout=3.0)
