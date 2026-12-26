# -*- coding: utf-8 -*-
"""共享端 TCP 服务、v3.0 挑战-应答认证、零拷贝中继路由、流水线与 ABR 节拍。"""

from __future__ import annotations

import ipaddress
import json
import secrets
import select
import socket
import ssl
import statistics
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any, TypeVar, overload

from cooppeek.core.config import cfg_section, register_policy, safe_float, safe_int, save_config
from cooppeek.core.constants import (
    AUTH_TIMEOUT_DEFAULT_S,
    AUTH_TIMEOUT_MIN_S,
    CONNECTION_MODES,
    FB_MAX_AGE_S,
    FB_STUCK_BACKLOG_MS,
    FB_STUCK_DROP_PCT,
    MAX_USERNAME_LEN,
    MSG_AUDIO,
    MSG_FRAME,
    MSG_VIDEO,
    PROTOCOL_VERSION,
    ROOM_MEMBER_NAME_MAX,
    VIDEO_FLAG_KEY,
)
from cooppeek.core.logging import get_logger
from cooppeek.core.win32 import parse_addr
from cooppeek.host.client import ClientInfo, client_sender_loop
from cooppeek.host.runtime import HostRuntime, SelfcheckStartResult
from cooppeek.media.audio import AudioCapturePipeline
from cooppeek.media.capture import FrameBGR, encode_bgr
from cooppeek.media.codec import VideoEncoder, normalize_encoder_sel
from cooppeek.media.pipeline import (
    CaptureSource,
    EncodedFrame,
    FrameEncoder,
    PipelineParams,
    StillGate,
)
from cooppeek.protocol.auth import b64d, b64e
from cooppeek.protocol.framing import (
    RecvBuffer,
    SeqCounter,
    client_handshake,
    message_pump,
    pack_frame,
    pack_video,
    peek_audio_header,
    peek_video_header,
    recv_msg,
    send_msg,
    server_handshake,
    tune_socket,
)
from cooppeek.protocol.messages import (
    Act,
    QualityFeedback,
    auth_result_body,
    feedback_is_decode_bound,
    feedback_is_stuck,
    feedback_to_dict,
    parse_feedback,
    proto_compatible,
)
from cooppeek.protocol.tls import (
    CertificatePinError,
    wrap_client_socket,
    wrap_server_socket,
)

_LOOPBACK_ALIASES = frozenset({"127.0.0.1", "localhost", "::1"})
_AUTH_MSG_TIMEOUT_S = 15.0
_AUTH_RATE_LIMIT_MSG = "登录尝试过于频繁，请稍后再试"
_REG_RATE_LIMIT_MSG = "注册尝试过于频繁，请稍后再试"
_PEER_KEY_COOLDOWN_S = 1.0
_LOCAL_KEY_COOLDOWN_S = 0.5
_SHARE_REQ_COOLDOWN_S = 10.0
_ABR_EGRESS_WINDOW_S = 3.0
_PING_TS_MAX = (1 << 63) - 1


def _sanitize_ping_ts(raw: Any) -> int:
    """校验 PING 时间戳为有界正整数（排除 bool/str/容器等），非法值统一回退为 0。"""
    if type(raw) is int and 0 <= raw <= _PING_TS_MAX:
        return raw
    return 0


def _sanitize_watch_source(raw: Any) -> str | None:
    """校验并限制 WATCH source 字段，避免在 WATCH_REJECT 中回显超长或非字符串负载。"""
    if raw is None or raw == "":
        return "local"
    if isinstance(raw, str) and len(raw) <= ROOM_MEMBER_NAME_MAX:
        return raw
    return None


def _sanitize_username(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = "".join(ch for ch in raw.strip() if ch.isprintable())[:MAX_USERNAME_LEN]
    return cleaned or None


def _reply_ctrl(
    sock: socket.socket,
    info: ClientInfo,
    obj: dict[str, Any],
    addr: Any,
) -> bool:
    try:
        info.send_ctrl(sock, obj)
        return True
    except OSError as exc:
        get_logger().debug("向 %s 发送控制消息失败: %s", addr, exc)
        return False


def _send_ctrl_safe(runtime: HostRuntime, sock: socket.socket | None, obj: dict[str, Any]) -> bool:
    if sock is None:
        return False
    with runtime.clients_lock:
        target = runtime.clients.get(sock)
    if target is None:
        return False
    try:
        target.send_ctrl(sock, obj)
        return True
    except OSError as exc:
        get_logger().debug("跨连接发送控制消息失败: %s", exc)
        runtime.drop_client(sock, "控制消息写入失败")
        return False


def _find_member_sock(
    runtime: HostRuntime, member_id: str
) -> tuple[socket.socket | None, ClientInfo | None]:
    with runtime.clients_lock:
        for sock, info in runtime.clients.items():
            if info.share_id == member_id or info.viewer_id == member_id:
                return sock, info
    return None, None


def _sharer_sock(runtime: HostRuntime, share_id: str) -> socket.socket | None:
    sock, _info = runtime.get_sharer(share_id)
    return sock


def _live_share_ids(runtime: HostRuntime) -> set[str]:
    with runtime.clients_lock:
        return {info.share_id for info in runtime.clients.values() if info.share_id}


def _subscriber_count(runtime: HostRuntime, source: str = "local") -> int:
    with runtime.clients_lock:
        return sum(1 for info in runtime.clients.values() if info.watch_source == source)


def _request_local_keyframe(runtime: HostRuntime) -> bool:
    now = time.monotonic()
    with runtime._local_key_lock:
        if now - runtime._local_key_at < _LOCAL_KEY_COOLDOWN_S:
            return False
        runtime._local_key_at = now
    with runtime.slot_lock:
        runtime.force_key = True
    runtime.raw_evt.set()
    return True


def _request_peer_keyframe(runtime: HostRuntime, share_id: str) -> bool:
    now = time.monotonic()
    with runtime._peer_key_lock:
        if now - runtime._peer_key_at.get(share_id, 0.0) < _PEER_KEY_COOLDOWN_S:
            return False
        runtime._peer_key_at[share_id] = now
    sharer_sock, sharer_info = runtime.get_sharer(share_id)
    if sharer_sock is None or sharer_info is None:
        return False
    if sharer_info.sender_active:
        sharer_info.request_keyframe()
        return True
    return _send_ctrl_safe(runtime, sharer_sock, {"action": Act.REQ_KEYFRAME.value})


def _do_handshake(
    sock: socket.socket,
    addr: Any,
    net_cfg: dict[str, Any],
    ssl_ctx: ssl.SSLContext,
) -> ssl.SSLSocket | None:
    tls_sock: ssl.SSLSocket | None = None
    try:
        sndbuf = safe_int(net_cfg.get("sndbuf_kb", 1024), 1024, 0) * 1024
        rcvbuf = safe_int(net_cfg.get("rcvbuf_kb", 2048), 2048, 0) * 1024
        keepalive = bool(net_cfg.get("keepalive", True))
        idle = safe_int(net_cfg.get("keepalive_idle_s", 60), 60, 1, 3600)
        tune_socket(sock, sndbuf=sndbuf, rcvbuf=rcvbuf, keepalive=keepalive, keepalive_idle=idle)
        # 强制先完成 TLS 1.3 握手，再执行 CP03 握手与挑战应答认证，绝不回退明文 TCP。
        tls_sock = wrap_server_socket(sock, ssl_ctx, timeout=10.0)
        server_handshake(tls_sock, deadline=time.monotonic() + 10.0)
        return tls_sock
    except (OSError, TimeoutError) as exc:
        get_logger().warning("客户端 %s TLS/CP03 握手失败: %s", addr, exc)
        target = tls_sock if tls_sock is not None else sock
        try:
            target.close()
        except OSError:
            pass
        return None


def _register_allowed(runtime: HostRuntime, auth_cfg: dict[str, Any]) -> tuple[bool, str]:
    policy = register_policy(auth_cfg)
    if policy == "open":
        return True, ""
    if policy == "bootstrap":
        if runtime.accounts.bootstrap_used():
            return False, "自助注册已关闭（已有初始账户，请联系共享端添加）"
        return True, ""
    return False, "服务端已关闭自助注册，请联系共享端添加账户"


def _send_auth_result(
    sock: socket.socket,
    ok: bool,
    text: str,
    *,
    extra: dict[str, Any] | None = None,
) -> bool:
    """发送 AUTH_RESULT 响应；套接字写入失败时吞掉 OSError 并返回 False。"""
    try:
        send_msg(sock, auth_result_body(ok, text, extra=extra))
        return True
    except OSError:
        return False


def _auth_required_phase(
    sock: socket.socket,
    addr: Any,
    runtime: HostRuntime,
    auth_cfg: dict[str, Any],
) -> tuple[bool, str | None]:
    """纯 v3.0 挑战-应答认证：只走 PROBE → CHAL → AUTH_PROOF/REG_PROOF，口令永不上网。"""
    log = get_logger()
    timeout_s = max(
        float(AUTH_TIMEOUT_MIN_S),
        safe_float(
            auth_cfg.get("auth_timeout", AUTH_TIMEOUT_DEFAULT_S),
            float(AUTH_TIMEOUT_DEFAULT_S),
            float(AUTH_TIMEOUT_MIN_S),
            3600.0,
        ),
    )
    deadline = time.monotonic() + timeout_s
    pending_nonce: bytes | None = None
    pending_user = ""
    pending_mode = ""

    for _ in range(8):
        # 每条认证消息均受单步时限约束，防止发一条 PROBE 后长期空占未认证槽位
        cur_deadline = min(deadline, time.monotonic() + _AUTH_MSG_TIMEOUT_S)
        try:
            msg = recv_msg(sock, deadline=cur_deadline)
        except (OSError, TimeoutError, ValueError) as exc:
            log.warning("客户端 %s 认证读取失败: %s", addr, exc)
            return False, None

        compat, _minor_diff = proto_compatible(msg)
        if not compat:
            _send_auth_result(sock, False, "协议版本不兼容，请升级到 CoopPeek v3.0")
            return False, None

        action = msg.get("action")
        if action == Act.PROBE:
            allow_reg, reg_reason = _register_allowed(runtime, auth_cfg)
            if not _send_auth_result(
                sock,
                False,
                "需要登录",
                extra={"allow_register": allow_reg, "register_reason": reg_reason},
            ):
                return False, None
            continue

        if action == Act.CHAL:
            mode = str(msg.get("mode") or "login").strip().lower()
            raw_user = msg.get("user")
            user = raw_user.strip() if isinstance(raw_user, str) else ""
            if mode not in ("login", "register") or not user or len(user) > MAX_USERNAME_LEN:
                if not _send_auth_result(sock, False, "用户名或认证模式无效"):
                    return False, None
                continue
            if mode == "register":
                allowed, why = _register_allowed(runtime, auth_cfg)
                if not allowed:
                    if not _send_auth_result(sock, False, why):
                        return False, None
                    continue
            if runtime.auth_limiter.is_blocked(addr, user):
                rate_msg = _REG_RATE_LIMIT_MSG if mode == "register" else _AUTH_RATE_LIMIT_MSG
                log.warning(
                    "客户端 %s %s用户 %s 触发频率限制，拒绝下发挑战",
                    addr,
                    "注册" if mode == "register" else "登录",
                    user,
                )
                _send_auth_result(sock, False, rate_msg)
                return False, None
            if mode == "register" and runtime.reg_limiter.is_blocked(addr):
                log.warning("客户端 %s 注册频率超限，拒绝下发注册挑战", addr)
                _send_auth_result(sock, False, _REG_RATE_LIMIT_MSG)
                return False, None
            salt, iterations = runtime.accounts.challenge_for(user)
            nonce = secrets.token_bytes(32)
            pending_nonce = nonce
            pending_user = user
            pending_mode = mode
            chal_body: dict[str, Any] = {
                "action": Act.CHAL.value,
                "nonce": b64e(nonce),
                "iter": iterations,
                "proto": list(PROTOCOL_VERSION),
            }
            if mode == "login":
                chal_body["salt"] = salt
            try:
                send_msg(sock, chal_body)
            except OSError:
                return False, None
            continue

        if action == Act.AUTH_PROOF:
            if pending_nonce is None or pending_mode != "login":
                if not _send_auth_result(sock, False, "请先请求登录挑战"):
                    return False, None
                continue
            raw_user = msg.get("user")
            user = raw_user.strip() if isinstance(raw_user, str) else ""
            raw_proof = msg.get("proof")
            nonce, pending_nonce = pending_nonce, None
            if user != pending_user or not isinstance(raw_proof, str):
                if not _send_auth_result(sock, False, "认证响应格式非法"):
                    return False, None
                continue
            try:
                proof = b64d(raw_proof)
            except Exception:
                if not _send_auth_result(sock, False, "认证签名编码非法"):
                    return False, None
                continue
            if runtime.auth_limiter.is_blocked(addr, user):
                log.warning("客户端 %s 登录用户 %s 触发频率限制，拒绝校验凭据", addr, user)
                _send_auth_result(sock, False, _AUTH_RATE_LIMIT_MSG)
                return False, None
            ok, text = runtime.accounts.verify_login_proof(user, nonce, proof)
            if ok:
                runtime.auth_limiter.record_success(addr, user)
            else:
                runtime.auth_limiter.record_failure(addr, user)
            if not _send_auth_result(sock, ok, text):
                return False, None
            if ok:
                return True, user
            continue

        if action == Act.REG_PROOF:
            if pending_nonce is None or pending_mode != "register":
                if not _send_auth_result(sock, False, "请先请求注册挑战"):
                    return False, None
                continue
            allowed, why = _register_allowed(runtime, auth_cfg)
            if not allowed:
                _send_auth_result(sock, False, why)
                return False, None
            raw_user = msg.get("user")
            user = raw_user.strip() if isinstance(raw_user, str) else ""
            salt_hex = msg.get("salt")
            dk_hex = msg.get("dk")
            raw_proof = msg.get("proof")
            nonce, pending_nonce = pending_nonce, None
            target_user = user or pending_user
            if runtime.auth_limiter.is_blocked(addr, target_user):
                log.warning("客户端 %s 注册用户 %s 触发频率限制，拒绝提交注册", addr, target_user)
                _send_auth_result(sock, False, _REG_RATE_LIMIT_MSG)
                return False, None
            if not runtime.reg_limiter.try_acquire(addr):
                log.warning("客户端 %s 单 IP 注册频率超限，拒绝提交注册", addr)
                _send_auth_result(sock, False, _REG_RATE_LIMIT_MSG)
                return False, None
            if (
                user != pending_user
                or not isinstance(salt_hex, str)
                or not isinstance(dk_hex, str)
                or not isinstance(raw_proof, str)
            ):
                runtime.auth_limiter.record_failure(addr, pending_user)
                if not _send_auth_result(sock, False, "注册凭据格式非法"):
                    return False, None
                continue
            try:
                from cooppeek.protocol.auth import challenge_mac, is_hex_str

                if not is_hex_str(dk_hex, 64):
                    raise ValueError("dk 非 64 位十六进制")
                proof = b64d(raw_proof)
                expected = challenge_mac(bytes.fromhex(dk_hex), nonce, user)
                import hmac

                matched = hmac.compare_digest(expected, proof)
            except Exception:
                runtime.auth_limiter.record_failure(addr, user)
                if not _send_auth_result(sock, False, "注册凭据校验异常"):
                    return False, None
                continue
            if not matched:
                runtime.auth_limiter.record_failure(addr, user)
                if not _send_auth_result(sock, False, "注册挑战校验失败"):
                    return False, None
                continue
            policy = register_policy(auth_cfg)
            ok, text = runtime.accounts.register_derived(
                user,
                salt_hex,
                dk_hex,
                bootstrap=(policy == "bootstrap"),
            )
            if not ok:
                runtime.auth_limiter.record_failure(addr, user)
            if not _send_auth_result(sock, ok, text):
                return False, None
            if ok:
                return True, user
            continue

        if not _send_auth_result(sock, False, "未通过认证，不支持的操作"):
            return False, None
    return False, None


def _auth_optional_phase(sock: socket.socket, addr: Any) -> tuple[bool, str | None]:
    """准入关闭时的可选探测：收到 PROBE 立即回 ok=True 并携带 proto。"""
    try:
        pending_fn = getattr(sock, "pending", None)
        has_pending = bool(callable(pending_fn) and pending_fn() > 0)
        if not has_pending:
            ready, _, _ = select.select([sock], [], [], 2.0)
            if not ready:
                return True, None
        msg = recv_msg(sock, deadline=time.monotonic() + 5.0)
        compat, _ = proto_compatible(msg)
        if not compat:
            send_msg(sock, auth_result_body(False, "协议版本不兼容，请升级到 CoopPeek v3.0"))
            return False, None
        raw_user = msg.get("user")
        username = _sanitize_username(raw_user) if isinstance(raw_user, str) else None
        send_msg(sock, auth_result_body(True, "账户准入已关闭，无需登录"))
        return True, username
    except (OSError, TimeoutError, ValueError) as exc:
        get_logger().warning("客户端 %s 可选认证阶段异常: %s", addr, exc)
        return False, None


def _do_auth(
    sock: socket.socket,
    addr: Any,
    runtime: HostRuntime,
    host_cfg: dict[str, Any],
) -> tuple[bool, str | None]:
    auth_cfg = cfg_section(host_cfg, "auth")
    if not isinstance(host_cfg.get("auth"), dict):
        get_logger().warning("配置 host.auth 非对象，按开启准入（fail-closed）处理")
    if auth_cfg.get("enabled", True):
        return _auth_required_phase(sock, addr, runtime, auth_cfg)
    return _auth_optional_phase(sock, addr)


def route_frame(
    runtime: HostRuntime,
    source: str,
    frame: bytes,
    *,
    is_key: bool = False,
    is_jpeg: bool = False,
    send_timeout: float = 2.0,
) -> int:
    """将完整帧消息零拷贝投递给订阅 source 的存活客户端，返回投递客户端数。"""
    if not frame:
        return 0
    with runtime.clients_lock:
        targets: list[tuple[socket.socket, ClientInfo]] = []
        for sock, info in runtime.clients.items():
            if info.watch_source != source:
                continue
            if not is_jpeg and info.need_key and not is_key:
                continue
            if not is_jpeg and is_key:
                info.need_key = False
            targets.append((sock, info))
    dropped_infos: list[ClientInfo] = []
    for sock, info in targets:
        if info.sender_active:
            dropped = info.enqueue_frame(frame)
            if dropped and not is_jpeg and not is_key:
                dropped_infos.append(info)
        else:
            try:
                info.send_raw_sync(sock, frame, send_timeout=send_timeout)
                info.record_sent(len(frame))
            except OSError:
                runtime.drop_client(sock, "发送失败")
    if dropped_infos:
        with runtime.clients_lock:
            for info in dropped_infos:
                info.need_key = True
        if source == "local":
            _request_local_keyframe(runtime)
        elif source.startswith("peer:"):
            _request_peer_keyframe(runtime, source)
    return len(targets)


def route_audio(
    runtime: HostRuntime,
    source: str,
    packet: bytes,
    *,
    send_timeout: float = 2.0,
) -> int:
    """将完整 MSG_AUDIO 线包零拷贝投递给订阅 source 且支持音频的存活客户端，返回投递客户端数。"""
    if not packet:
        return 0
    with runtime.clients_lock:
        targets: list[tuple[socket.socket, ClientInfo]] = [
            (sock, info)
            for sock, info in runtime.clients.items()
            if info.watch_source == source and info.audio_capable
        ]
    for sock, info in targets:
        if info.sender_active:
            info.enqueue_audio(packet)
        else:
            try:
                info.send_raw_sync(sock, packet, send_timeout=send_timeout)
                info.record_sent(len(packet))
            except OSError:
                runtime.drop_client(sock, "发送失败")
    return len(targets)


def _forward_upstream_audio(
    runtime: HostRuntime,
    info: ClientInfo,
    payload: bytes | memoryview,
    raw: bytes | None,
) -> None:
    share_id = info.share_id
    if not share_id:
        return
    nbytes = len(raw) if raw is not None else len(payload)
    if not info.allow_upstream_audio(nbytes, runtime.up_audio_max_kbps, runtime.up_audio_max_pps):
        now = time.monotonic()
        if now - info._up_audio_warned_at >= 10.0:
            info._up_audio_warned_at = now
            get_logger().warning(
                "共享成员 %s 上行音频超限，已丢弃 %d 包", info.addr, info._up_audio_dropped
            )
        return
    try:
        peek_audio_header(payload)
    except ValueError:
        return
    wire = raw if raw is not None else bytes(payload)
    route_audio(runtime, share_id, wire)


def _forward_upstream_frame(
    runtime: HostRuntime,
    info: ClientInfo,
    kind: int,
    payload: bytes | memoryview,
    raw: bytes | None,
) -> None:
    nbytes = len(raw) if raw is not None else len(payload)
    if not info.allow_upstream(nbytes, runtime.up_max_kbps, runtime.up_max_fps):
        now = time.monotonic()
        if now - info._up_warned_at >= 10.0:
            info._up_warned_at = now
            get_logger().warning("共享成员 %s 上行超限，已丢弃 %d 帧", info.addr, info._up_dropped)
        return
    is_jpeg = kind == MSG_FRAME
    is_key = False
    if not is_jpeg:
        try:
            _ts, _codec, flags, _seq = peek_video_header(payload)
        except ValueError:
            return
        is_key = bool(flags & VIDEO_FLAG_KEY)
    elif len(payload) < 8:
        return
    share_id = info.share_id or runtime.register_sharer(info)
    info.last_up_at = time.monotonic()
    wire = raw if raw is not None else bytes(payload)
    route_frame(runtime, share_id, wire, is_key=is_key, is_jpeg=is_jpeg)


def _median_or_none(vals: list[float]) -> float | None:
    if not vals:
        return None
    return float(statistics.median(vals))


def _aggregate_feedback(
    samples: list[QualityFeedback],
    *,
    stuck_quorum: bool,
    decode_bound_quorum: bool,
    decode_bound_fbs: list[QualityFeedback],
) -> QualityFeedback:
    """按中位数汇总多观众体验反馈，避免单个异常或伪造样本绑架全房间 ABR 决策。"""
    backlog = _median_or_none([fb.backlog_ms for fb in samples if fb.backlog_ms is not None])
    drop = _median_or_none([fb.drop_pct for fb in samples if fb.drop_pct is not None])
    lat = _median_or_none([fb.lat_ms for fb in samples if fb.lat_ms is not None])
    rtt = _median_or_none([fb.rtt_ms for fb in samples if fb.rtt_ms is not None])
    if (
        stuck_quorum
        and (backlog or 0.0) < FB_STUCK_BACKLOG_MS
        and (drop or 0.0) < FB_STUCK_DROP_PCT
    ):
        # 多数派同时包含“仅高积压”与“仅高丢帧”两类卡顿时，分别取中位数可能双双落到阈值以下，回退取峰值保真。
        max_backlog = max(
            (fb.backlog_ms for fb in samples if fb.backlog_ms is not None), default=None
        )
        max_drop = max((fb.drop_pct for fb in samples if fb.drop_pct is not None), default=None)
        if max_backlog is not None and max_backlog >= FB_STUCK_BACKLOG_MS:
            backlog = max_backlog
        elif max_drop is not None and max_drop >= FB_STUCK_DROP_PCT:
            drop = max_drop
    if decode_bound_quorum and decode_bound_fbs:
        fps = _median_or_none([fb.fps for fb in decode_bound_fbs if fb.fps is not None])
        src_fps = _median_or_none([fb.src_fps for fb in decode_bound_fbs if fb.src_fps is not None])
        decode_ms = _median_or_none(
            [fb.decode_ms for fb in decode_bound_fbs if fb.decode_ms is not None]
        )
        agg = QualityFeedback(
            fps=fps,
            src_fps=src_fps,
            lat_ms=lat,
            rtt_ms=rtt,
            backlog_ms=backlog,
            drop_pct=drop,
            decode_ms=decode_ms,
        )
        if not feedback_is_decode_bound(agg, fps=agg.src_fps):
            # 异构帧率组合导致中位数乘积低于阈值时，取解码负载居中的代表样本。
            ordered = sorted(
                decode_bound_fbs,
                key=lambda item: (item.decode_ms or 0.0) * (item.src_fps or item.fps or 0.0),
            )
            rep = ordered[len(ordered) // 2]
            return QualityFeedback(
                fps=rep.fps,
                src_fps=rep.src_fps,
                lat_ms=lat,
                rtt_ms=rtt,
                backlog_ms=backlog,
                drop_pct=drop,
                decode_ms=rep.decode_ms,
            )
        return agg
    fps = _median_or_none([fb.fps for fb in samples if fb.fps is not None])
    src_fps = _median_or_none([fb.src_fps for fb in samples if fb.src_fps is not None])
    return QualityFeedback(
        fps=fps,
        src_fps=src_fps,
        lat_ms=lat,
        rtt_ms=rtt,
        backlog_ms=backlog,
        drop_pct=drop,
        decode_ms=0.0,
    )


def _forward_feedback_to_peer(
    runtime: HostRuntime,
    source: str,
    fb: QualityFeedback,
    addr: Any,
    cooldown: float = 2.0,
    *,
    sender: ClientInfo | None = None,
    now_mono: float | None = None,
) -> bool:
    if not feedback_is_stuck(fb) or not source.startswith("peer:"):
        return False
    now = time.monotonic() if now_mono is None else now_mono
    with runtime.clients_lock:
        subscribers = [c for c in runtime.clients.values() if c.watch_source == source]
    if not subscribers:
        return False
    stuck_fbs: list[QualityFeedback] = []
    affected = 0
    for sub in subscribers:
        sub_fb, sub_at = sub.latest_feedback()
        fresh_stuck = (
            sub_fb is not None
            and sub_at > 0.0
            and (now - sub_at) <= FB_MAX_AGE_S
            and feedback_is_stuck(sub_fb)
        )
        if fresh_stuck and sub_fb is not None:
            stuck_fbs.append(sub_fb)
        if fresh_stuck or sub.has_recent_drop(now):
            affected += 1
    # 多数派订阅者报告卡顿或出现服务端出站丢帧时才转达共享者降码率，防单个异常/伪造观众拖垮全员。
    if affected * 2 <= len(subscribers):
        return False
    if sender is not None and not sender.allow_peer_fb_forward(now, min_interval=cooldown):
        return False
    with runtime._peer_fb_lock:
        if now - runtime._peer_fb_at.get(source, 0.0) < cooldown:
            return False
        runtime._peer_fb_at[source] = now
    agg_fb = (
        _aggregate_feedback(
            stuck_fbs,
            stuck_quorum=True,
            decode_bound_quorum=False,
            decode_bound_fbs=[],
        )
        if stuck_fbs
        else fb
    )
    payload: dict[str, Any] = {"action": Act.FB_ADJUST.value}
    payload.update(feedback_to_dict(agg_fb))
    sent = _send_ctrl_safe(runtime, _sharer_sock(runtime, source), payload)
    if sent:
        get_logger().info(
            "客户端 %s 反馈队友流 %s 卡顿（多数派 %d/%d，积压 %.0f ms / 丢帧 %.1f%%），已转达调档",
            addr,
            source,
            affected,
            len(subscribers),
            agg_fb.backlog_ms or 0.0,
            agg_fb.drop_pct or 0.0,
        )
    return sent


def _ctrl_share_request(
    info: ClientInfo,
    runtime: HostRuntime,
    msg: dict[str, Any],
    addr: Any,
) -> bool:
    """转发"请队友开启共享"请求：允许指定房间内任意其他在线成员（viewer:<n> 或 peer:<n>）。"""
    target = msg.get("target")
    if not isinstance(target, str) or not (
        target.startswith("viewer:") or target.startswith("peer:")
    ):
        return False
    if target == info.member_id or target == info.share_id or target == info.viewer_id:
        return False
    target_sock, target_info = _find_member_sock(runtime, target)
    if target_sock is None or target_info is None:
        return False
    now = time.monotonic()
    key = (info.member_id or str(addr), target)
    with runtime._req_lock:
        if now - runtime._req_at.get(key, 0.0) < _SHARE_REQ_COOLDOWN_S:
            return False
        runtime._req_at[key] = now
    requester = (info.username or "").strip() or str(addr)
    return _send_ctrl_safe(
        runtime,
        target_sock,
        {"action": Act.SHARE_INVITE.value, "from": requester, "from_addr": str(addr)},
    )


def _dispatch_ctrl(
    sock: socket.socket,
    info: ClientInfo,
    runtime: HostRuntime,
    msg: Any,
    addr: Any,
    auth_cfg: dict[str, Any],
) -> str | None:
    if not isinstance(msg, dict):
        return None
    action = msg.get("action")
    if action == Act.PING:
        if not info.allow_ping():
            return None
        pong_ts = _sanitize_ping_ts(msg.get("t", 0))
        if not _reply_ctrl(sock, info, {"action": Act.PONG.value, "t": pong_ts}, addr):
            return "控制消息写入失败"
        return None
    if action == Act.CAP_PROBE:
        if msg.get("audio") is True:
            info.audio_capable = True
        if not _reply_ctrl(
            sock,
            info,
            {
                "action": Act.CAP.value,
                "multiview": True,
                "audio": True,
                "proto": list(PROTOCOL_VERSION),
            },
            addr,
        ):
            return "控制消息写入失败"
        return None
    if action == Act.CAP:
        if "audio" in msg:
            info.audio_capable = msg.get("audio") is True
        return None
    if action == Act.WATCH:
        src = _sanitize_watch_source(msg.get("source"))
        with runtime.clients_lock:
            cur_source = info.watch_source
            src_is_valid_target = src in ("local", "none") or (
                src is not None
                and src != info.share_id
                and any(c.share_id == src for c in runtime.clients.values())
            )
        is_standby_transition = src == "none" or (cur_source == "none" and src_is_valid_target)
        allowed = (
            info.allow_standby_watch() if is_standby_transition else info.allow_ctrl_broadcast()
        )
        if not allowed:
            if not info.allow_watch_reject():
                return None
            if not _reply_ctrl(
                sock,
                info,
                {
                    "action": Act.WATCH_REJECT.value,
                    "source": src,
                    "reason": "throttled",
                },
                addr,
            ):
                return "控制消息写入失败"
            return None
        if src is None:
            if not _reply_ctrl(
                sock,
                info,
                {"action": Act.WATCH_REJECT.value, "source": None, "reason": "invalid"},
                addr,
            ):
                return "控制消息写入失败"
            return None
        if src not in ("local", "none") and src == info.share_id:
            if not _reply_ctrl(
                sock,
                info,
                {"action": Act.WATCH_REJECT.value, "source": src, "reason": "self"},
                addr,
            ):
                return "控制消息写入失败"
            return None
        accepted = False
        switched = False
        with runtime.clients_lock:
            if src in ("local", "none") or any(c.share_id == src for c in runtime.clients.values()):
                switched = info.watch_source != src
                info.watch_source = src
                info.need_key = src != "none"
                accepted = True
        if accepted:
            if switched:
                info.clear_feedback()
                info.clear_audio_queue()
                if src == "none":
                    info.consume_frame()
            runtime.sync_local_demand()
            # 先同步队友按需共享状态再请求关键帧，避免处于暂停态的共享端先收到 REQ_KEYFRAME 仅重发旧帧。
            runtime.sync_peer_demand()
            if src == "local":
                _request_local_keyframe(runtime)
            elif src != "none":
                _request_peer_keyframe(runtime, src)
            return None
        if not _reply_ctrl(
            sock,
            info,
            {"action": Act.WATCH_REJECT.value, "source": src, "reason": "invalid"},
            addr,
        ):
            return "控制消息写入失败"
        return None
    if action == Act.UNSHARE:
        if not info.allow_ctrl_broadcast():
            info.pending_unshare = True
            return None
        info.pending_unshare = False
        if info.share_id is not None:
            runtime.unregister_sharer(info)
        return None
    if action == Act.REQ_KEYFRAME:
        if info.watch_source == "none":
            return None
        if info.watch_source.startswith("peer:"):
            _request_peer_keyframe(runtime, info.watch_source)
        else:
            _request_local_keyframe(runtime)
        return None
    if action == Act.FEEDBACK:
        if info.watch_source == "none":
            return None
        if not info.allow_feedback():
            return None
        fb = parse_feedback(msg)
        if fb is not None:
            info.note_feedback(fb)
            if info.watch_source.startswith("peer:"):
                _forward_feedback_to_peer(runtime, info.watch_source, fb, addr, sender=info)
        return None
    if action == Act.SHARE_REQUEST:
        _ctrl_share_request(info, runtime, msg, addr)
        return None
    if action == Act.PROBE:
        compat, _ = proto_compatible(msg)
        if not compat:
            _reply_ctrl(sock, info, auth_result_body(False, "协议版本不兼容"), addr)
            return "协议版本不兼容"
        if auth_cfg.get("enabled", True):
            if not _reply_ctrl(sock, info, auth_result_body(False, "需要登录"), addr):
                return "控制消息写入失败"
        else:
            if not _reply_ctrl(
                sock, info, auth_result_body(True, "账户准入已关闭，无需登录"), addr
            ):
                return "控制消息写入失败"
    return None


def _client_recv_loop(
    sock: socket.socket,
    info: ClientInfo,
    runtime: HostRuntime,
    addr: Any,
    net_cfg: dict[str, Any],
    auth_cfg: dict[str, Any],
) -> str:
    idle_s = safe_float(net_cfg.get("keepalive_idle_s", 60), 60.0, 1.0, 3600.0)
    msg_timeout = safe_float(runtime.msg_timeout, 15.0, 1.0, 600.0)
    partial_since: float | None = None

    def _on_idle(now: float, _buf: RecvBuffer) -> str | None:
        if (now - info.last_rx_at) > idle_s:
            return "空闲超时（半开连接）"
        if partial_since is not None and (now - partial_since) > msg_timeout:
            return "单条消息超时（%.0f 秒内未收完整）" % msg_timeout
        if info.pending_unshare and info.allow_ctrl_broadcast(now):
            info.pending_unshare = False
            runtime.unregister_sharer(info)
        return None

    def _on_buf(event: str, buf: RecvBuffer, now: float, n_msgs: int) -> None:
        nonlocal partial_since
        if event == "pre_empty":
            partial_since = now
        elif n_msgs > 0:
            partial_since = now if len(buf) > 0 else None
            info.note_rx(now)

    def _on_message(kind: int, payload: bytes | memoryview, raw: bytes | None) -> str | None:
        if kind in (MSG_VIDEO, MSG_FRAME):
            _forward_upstream_frame(runtime, info, kind, payload, raw)
            return None
        if kind == MSG_AUDIO:
            _forward_upstream_audio(runtime, info, payload, raw)
            return None
        try:
            data = bytes(payload) if isinstance(payload, memoryview) else payload
            msg = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return "协议错误（控制消息 JSON 损坏）"
        return _dispatch_ctrl(sock, info, runtime, msg, addr, auth_cfg)

    try:
        reason = message_pump(
            sock,
            should_stop=runtime.stop_event.is_set,
            on_idle=_on_idle,
            on_tick=_on_idle,
            on_recv_error=lambda _exc: "接收错误",
            on_eof=lambda: "断开",
            on_message=_on_message,
            on_buf=_on_buf,
            raw_kinds=(MSG_VIDEO, MSG_FRAME, MSG_AUDIO),
        )
        return reason if reason is not None else "断开"
    except Exception as exc:
        get_logger().debug("客户端 %s 接收异常: %s", addr, exc)
        return "异常: %s" % exc


def handle_client(
    sock: socket.socket,
    addr: Any,
    runtime: HostRuntime,
    *,
    _conn_acquired: bool = False,
    _pending_acquired: bool = False,
) -> None:
    """单个客户端连接完整生命周期（含总连接数与未认证连接双重配额）。"""
    log = get_logger()
    if not _conn_acquired and not runtime.acquire_conn():
        log.warning("连接数已达上限 %d，拒绝来自 %s 的新连接", runtime.max_clients, addr)
        if _pending_acquired:
            runtime.release_pending(addr)
        try:
            sock.close()
        except OSError:
            pass
        return
    try:
        _handle_client_inner(sock, addr, runtime, _pending_acquired=_pending_acquired)
    finally:
        runtime.release_conn()


def _handle_client_inner(
    sock: socket.socket,
    addr: Any,
    runtime: HostRuntime,
    *,
    _pending_acquired: bool = False,
) -> None:
    log = get_logger()
    if not _pending_acquired and not runtime.acquire_pending(addr):
        log.warning(
            "未认证连接数已达上限（全局 %d / 单 IP %d），拒绝 %s",
            runtime.max_pending_auth,
            runtime.max_pending_auth_per_ip,
            addr,
        )
        try:
            sock.close()
        except OSError:
            pass
        return
    tls_sock: ssl.SSLSocket | None = None
    try:
        host_cfg = cfg_section(runtime.cfg, "host")
        net_cfg = cfg_section(host_cfg, "net")
        try:
            ssl_ctx, _fp = runtime.ensure_tls()
        except Exception as exc:
            log.error("主机 TLS 上下文初始化失败，拒绝客户端 %s: %s", addr, exc)
            try:
                sock.close()
            except OSError:
                pass
            return
        tls_sock = _do_handshake(sock, addr, net_cfg, ssl_ctx)
        if tls_sock is None:
            return
        ok, username = _do_auth(tls_sock, addr, runtime, host_cfg)
    finally:
        runtime.release_pending(addr)
    if not ok or tls_sock is None:
        if tls_sock is not None:
            try:
                tls_sock.close()
            except OSError:
                pass
        return

    sock = tls_sock
    try:
        sock.settimeout(None)
    except OSError:
        pass
    info = ClientInfo(addr, _sanitize_username(username))
    info.note_rx()
    info.sender_active = True
    reason = "断开"
    try:
        with runtime.clients_lock:
            runtime._next_viewer_id += 1
            info.viewer_id = "viewer:%d" % runtime._next_viewer_id
            runtime.clients[sock] = info
            count = len(runtime.clients)
        runtime.sync_local_demand()
        sender_th = threading.Thread(
            target=client_sender_loop,
            args=(sock, info, runtime),
            name="client-sender-%s" % (addr[0] if isinstance(addr, tuple) else addr),
            daemon=True,
        )
        info.attach_sender_thread(sender_th)
        sender_th.start()
        runtime.broadcast_room_state()
        log.info("客户端接入: %s（%s，当前 %d 个客户端）", addr, username or "匿名", count)
        auth_cfg = cfg_section(host_cfg, "auth")
        reason = _client_recv_loop(sock, info, runtime, addr, net_cfg, auth_cfg)
    except Exception as exc:
        reason = "异常: %s" % exc
        log.warning("客户端 %s 处理异常: %s", addr, exc)
    finally:
        runtime.drop_client(sock, reason)


def is_loopback_host(host: str) -> bool:
    """判断主机名或 IP 字面量是否为本机回环地址（127.0.0.0/8、localhost、::1）。"""
    clean = host.strip()
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    lower = clean.lower()
    if not lower or lower == "localhost" or lower.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(lower.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return bool(ip.ipv4_mapped.is_loopback)
    return bool(ip.is_loopback)


def is_loopback_addr(addr: str) -> bool:
    """判断 host:port 邀请地址是否指向本机回环或未指定地址（0.0.0.0 / :: 同样不可连接）。"""
    try:
        host, _ = parse_addr(addr)
    except ValueError:
        return False
    if is_loopback_host(host):
        return True
    clean = host.strip()
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    try:
        ip = ipaddress.ip_address(clean.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return bool(ip.ipv4_mapped.is_unspecified)
    return bool(ip.is_unspecified)


def is_private_lan_addr(addr: str) -> bool:
    """判断 host:port 地址是否为非回环的私有/局域网 IP 地址。"""
    try:
        host, _ = parse_addr(addr)
    except ValueError:
        return False
    clean = host.strip()
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    try:
        ip = ipaddress.ip_address(clean.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_unspecified:
        return False
    return bool(ip.is_private or ip.is_link_local)


def _is_usable_lan_ipv4(text: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return not (ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast)


def detect_lan_ipv4_list() -> list[str]:
    """探测本机可用于局域网连接的非回环 IPv4 地址列表（优先默认路由与私网地址）；无外发数据包。"""
    found: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        if candidate not in seen and _is_usable_lan_ipv4(candidate):
            seen.add(candidate)
            found.append(candidate)

    for probe_ip in ("192.0.2.1", "8.8.8.8"):
        sock: socket.socket | None = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect((probe_ip, 80))
            _add(str(sock.getsockname()[0]))
        except OSError:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        infos = []
    private_extra: list[str] = []
    other_extra: list[str] = []
    for info in infos:
        addr = str(info[4][0])
        if addr in seen or not _is_usable_lan_ipv4(addr):
            continue
        if ipaddress.IPv4Address(addr).is_private:
            private_extra.append(addr)
        else:
            other_extra.append(addr)
    for addr in private_extra:
        _add(addr)
    if not found:
        for addr in other_extra:
            _add(addr)
    return found


def detect_lan_ipv4() -> str | None:
    """探测本机可用于局域网连接的非回环 IPv4 地址；无外发数据包。"""
    ips = detect_lan_ipv4_list()
    return ips[0] if ips else None


def normalize_connection_mode(cfg: dict[str, Any]) -> str:
    """解析连接模式（local / lan / frp）；旧配置无该字段时按监听与 FRP 参数推断。"""
    host_cfg = cfg_section(cfg, "host")
    raw_mode = host_cfg.get("connection_mode")
    if isinstance(raw_mode, str):
        clean = raw_mode.strip().lower()
        if clean in CONNECTION_MODES:
            return clean
    raw_host = host_cfg.get("listen_host")
    listen_host = raw_host.strip() if isinstance(raw_host, str) else ""
    if listen_host in ("0.0.0.0", "::"):
        return "lan"
    frp_cfg = cfg_section(host_cfg, "frp")
    pub = str(frp_cfg.get("public_addr", "") or "").strip()
    if bool(frp_cfg.get("auto_start", False)):
        return "frp"
    if pub and not is_loopback_addr(pub) and not is_private_lan_addr(pub):
        return "frp"
    return "local"


def listen_target(cfg: dict[str, Any]) -> tuple[str, int, bool]:
    """解析 (listen_host, port, bind_all)，非法/空白 listen_host 按 fail-closed 落到 127.0.0.1。"""
    host_cfg = cfg_section(cfg, "host")
    raw_host = host_cfg.get("listen_host")
    listen_host = raw_host.strip() if isinstance(raw_host, str) else ""
    if not listen_host:
        get_logger().warning("host.listen_host 为空或非字符串，收紧为 127.0.0.1")
        listen_host = "127.0.0.1"
    port = safe_int(host_cfg.get("port", 5700), 5700, 1, 65535, clamp=False)
    return listen_host, port, listen_host in ("0.0.0.0", "::")


def _apply_listen_reuse_opt(server: socket.socket) -> None:
    if sys.platform == "win32":
        opt = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if opt is not None:
            server.setsockopt(socket.SOL_SOCKET, opt, 1)
    else:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def _make_listener(
    family: int,
    addr: tuple[str, int],
    backlog: int,
    dual_v6only: int | None = None,
) -> socket.socket:
    server = socket.socket(family, socket.SOCK_STREAM)
    try:
        if dual_v6only is not None:
            try:
                server.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, dual_v6only)
            except OSError:
                pass
        _apply_listen_reuse_opt(server)
        server.bind(addr)
        server.listen(backlog)
    except OSError:
        try:
            server.close()
        except OSError:
            pass
        raise
    return server


def _close_listeners(servers: list[socket.socket]) -> None:
    for srv in servers:
        try:
            srv.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            srv.close()
        except OSError:
            pass


def _bind_target_sockets(
    listen_host: str,
    port: int,
    backlog: int,
) -> tuple[list[socket.socket], str]:
    """按目标地址与端口创建监听套接字，返回 (servers, bound_addr)。"""
    log = get_logger()
    bind_all = listen_host in ("0.0.0.0", "::")
    bound_addr = "0.0.0.0" if bind_all else listen_host
    servers: list[socket.socket] = []
    try:
        if bind_all:
            try:
                servers = [_make_listener(socket.AF_INET6, ("::", port), backlog, dual_v6only=0)]
            except OSError:
                servers = [_make_listener(socket.AF_INET, ("0.0.0.0", port), backlog)]
        elif listen_host.lower() in _LOOPBACK_ALIASES:
            primary = _make_listener(socket.AF_INET, ("127.0.0.1", port), backlog)
            servers = [primary]
            try:
                servers.append(
                    _make_listener(socket.AF_INET6, ("::1", port), backlog, dual_v6only=1)
                )
            except OSError as exc:
                log.warning("IPv6 回环 [::1]:%d 监听失败（%s）", port, exc)
            bound_addr = "127.0.0.1"
        else:
            family = socket.AF_INET6 if ":" in listen_host else socket.AF_INET
            servers = [_make_listener(family, (listen_host, port), backlog)]
    except OSError:
        _close_listeners(servers)
        raise
    return servers, bound_addr


def bind_listener(runtime: HostRuntime) -> list[socket.socket] | None:
    """绑定监听套接字（支持双栈全网卡与 IPv4+IPv6 双栈回环），失败写 startup_error。"""
    log = get_logger()
    try:
        runtime.ensure_tls()
    except Exception as exc:
        with runtime._listener_lock:
            runtime._server = None
            runtime._servers = []
            runtime.startup_error = "TLS 证书初始化失败（%s）" % exc
            runtime._listener_gen += 1
            runtime._rebind_event.set()
        log.error("服务启动失败：%s", runtime.startup_error)
        return None
    listen_host, port, bind_all = listen_target(runtime.cfg)
    bound_addr = "0.0.0.0" if bind_all else listen_host
    backlog = max(16, min(128, runtime.max_clients * 2))
    try:
        servers, bound_addr = _bind_target_sockets(listen_host, port, backlog)
    except OSError as exc:
        with runtime._listener_lock:
            runtime._server = None
            runtime._servers = []
            runtime.startup_error = "无法监听 %s:%d（%s）；端口可能已被占用" % (
                bound_addr,
                port,
                exc,
            )
            runtime._listener_gen += 1
            runtime._rebind_event.set()
        log.error("服务启动失败：%s", runtime.startup_error)
        return None
    with runtime._listener_lock:
        runtime._server = servers[0]
        runtime._servers = servers
        runtime.startup_error = None
        runtime.bound_addr = bound_addr
        runtime._listener_gen += 1
        runtime._rebind_event.set()
    return servers


def rebind_listener(
    runtime: HostRuntime,
    listen_host: str,
    port: int,
    *,
    connection_mode: str | None = None,
) -> tuple[bool, str]:
    """在线重绑监听套接字并持久化配置；关闭旧监听后再绑定，失败时尝试恢复旧监听且不断开已认证客户端。"""
    log = get_logger()
    target_host = (
        listen_host.strip() if isinstance(listen_host, str) and listen_host.strip() else "127.0.0.1"
    )
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        return False, "监听端口必须在 1~65535 范围内"
    valid_mode = (
        connection_mode.strip().lower()
        if isinstance(connection_mode, str) and connection_mode.strip().lower() in CONNECTION_MODES
        else None
    )

    backlog = max(16, min(128, runtime.max_clients * 2))
    target_display = "0.0.0.0" if target_host in ("0.0.0.0", "::") else target_host

    with runtime._listener_lock:
        prev_host, prev_port, _ = listen_target(runtime.cfg)
        had_listeners = bool(runtime._servers)
        if (
            had_listeners
            and runtime.startup_error is None
            and prev_host == target_host
            and prev_port == port
        ):
            host_cfg = cfg_section(runtime.cfg, "host")
            host_cfg["listen_host"] = target_host
            host_cfg["port"] = port
            if valid_mode is not None:
                host_cfg["connection_mode"] = valid_mode
            runtime.cfg["host"] = host_cfg
            save_config(runtime.cfg, "host")
            return True, "当前已监听 %s:%d" % (runtime.bound_addr or target_display, port)

        old_servers = list(runtime._servers)
        if runtime._server is not None and runtime._server not in old_servers:
            old_servers.append(runtime._server)
        runtime._servers = []
        runtime._server = None
        runtime._listener_gen += 1
        runtime._rebind_event.clear()

        # Windows SO_EXCLUSIVEADDRUSE 下必须先彻底关闭旧监听套接字，再绑定同端口新地址。
        _close_listeners(old_servers)

        try:
            new_servers, bound_addr = _bind_target_sockets(target_host, port, backlog)
        except OSError as exc:
            bind_err = "无法监听 %s:%d（%s）；端口可能已被占用" % (target_display, port, exc)
            log.error("在线重绑失败：%s", bind_err)
            if had_listeners:
                try:
                    restored, prev_bound = _bind_target_sockets(prev_host, prev_port, backlog)
                except OSError as restore_exc:
                    runtime.startup_error = bind_err
                    runtime._listener_gen += 1
                    runtime._rebind_event.set()
                    log.error("恢复原监听 %s:%d 同样失败：%s", prev_host, prev_port, restore_exc)
                    return False, bind_err
                runtime._servers = restored
                runtime._server = restored[0]
                runtime.bound_addr = prev_bound
                runtime.startup_error = None
                runtime._listener_gen += 1
                runtime._rebind_event.set()
                return False, "%s；已恢复原监听 %s:%d" % (bind_err, prev_bound, prev_port)
            runtime.startup_error = bind_err
            runtime._listener_gen += 1
            runtime._rebind_event.set()
            return False, bind_err

        host_cfg = cfg_section(runtime.cfg, "host")
        host_cfg["listen_host"] = target_host
        host_cfg["port"] = port
        if valid_mode is not None:
            host_cfg["connection_mode"] = valid_mode
        runtime.cfg["host"] = host_cfg
        saved = save_config(runtime.cfg, "host")
        runtime._servers = new_servers
        runtime._server = new_servers[0]
        runtime.bound_addr = bound_addr
        runtime.startup_error = None
        runtime._listener_gen += 1
        runtime._rebind_event.set()

    log.info("监听已热切换至 %s:%d", bound_addr, port)
    if not saved:
        log.warning("监听配置未能落盘：本次运行内已生效，重启后可能恢复旧值")
        return True, "已热切换监听至 %s:%d（配置未落盘）" % (bound_addr, port)
    return True, "已热切换监听至 %s:%d" % (bound_addr, port)


def _accept_loop(
    servers: list[socket.socket],
    runtime: HostRuntime,
    spawn: Callable[[socket.socket, Any, HostRuntime], None] | None = None,
) -> None:
    log = get_logger()

    def _default_spawn(s: socket.socket, a: Any, rt: HostRuntime) -> None:
        threading.Thread(
            target=handle_client,
            args=(s, a, rt),
            kwargs={"_conn_acquired": True, "_pending_acquired": True},
            name="client-handler",
            daemon=True,
        ).start()

    launcher = spawn or _default_spawn
    with runtime._listener_lock:
        gen = runtime._listener_gen
        active = list(runtime._servers) if runtime._servers else list(servers)
    fails = 0
    while not runtime.stop_event.is_set():
        with runtime._listener_lock:
            if runtime._listener_gen != gen:
                gen = runtime._listener_gen
                active = list(runtime._servers)
                fails = 0
        if not active:
            runtime._rebind_event.wait(0.05)
            continue
        try:
            ready, _, _ = select.select(active, [], [], 0.2)
        except (OSError, ValueError) as exc:
            with runtime._listener_lock:
                if runtime._listener_gen != gen:
                    gen = runtime._listener_gen
                    active = list(runtime._servers)
                    fails = 0
                    continue
            alive = [s for s in active if _sock_alive(s)]
            if len(alive) == len(active):
                fails += 1
                if fails == 1 or fails % 20 == 0:
                    log.warning("accept 失败（连续 %d 次）: %s", fails, exc)
                time.sleep(0.05)
                continue
            active = alive
            continue
        if not ready:
            continue
        fails = 0
        for srv in ready:
            try:
                sock, addr = srv.accept()
            except OSError as exc:
                if runtime.stop_event.is_set():
                    return
                with runtime._listener_lock:
                    if runtime._listener_gen != gen:
                        gen = runtime._listener_gen
                        active = list(runtime._servers)
                        fails = 0
                        break
                if not _sock_alive(srv):
                    active = [s for s in active if s is not srv]
                    continue
                fails += 1
                if fails == 1 or fails % 20 == 0:
                    log.warning("accept 失败（连续 %d 次）: %s", fails, exc)
                time.sleep(0.05)
                continue
            # 在创建处理线程前同步扣减总连接与未认证配额，防止超限连接耗尽 OS 线程资源
            if not runtime.acquire_conn():
                log.warning("连接数已达上限 %d，拒绝来自 %s 的新连接", runtime.max_clients, addr)
                try:
                    sock.close()
                except OSError:
                    pass
                continue
            if not runtime.acquire_pending(addr):
                runtime.release_conn()
                log.warning(
                    "未认证连接数已达上限（全局 %d / 单 IP %d），拒绝 %s",
                    runtime.max_pending_auth,
                    runtime.max_pending_auth_per_ip,
                    addr,
                )
                try:
                    sock.close()
                except OSError:
                    pass
                continue
            try:
                launcher(sock, addr, runtime)
            except Exception as exc:
                runtime.release_pending(addr)
                runtime.release_conn()
                try:
                    sock.close()
                except OSError:
                    pass
                log.warning("启动客户端处理线程失败（%s）: %s", addr, exc)
                runtime.stop_event.wait(0.05)


def _sock_alive(sock: socket.socket) -> bool:
    try:
        return sock.fileno() >= 0
    except Exception:
        return False


def start_tunnel_selfcheck(
    runtime: HostRuntime, port: int, delay: float = 3.0
) -> SelfcheckStartResult:
    """异步验证公网隧道回连握手（CP03/OK03），支持唤醒与最新公网地址重读。"""
    if runtime.stop_event.is_set():
        return SelfcheckStartResult(False, "stopped", "共享服务已停止，无法发起连通性自检")
    if not runtime.frp.is_running():
        return SelfcheckStartResult(
            False, "frp_not_running", "内网穿透隧道（frpc）未运行，请先启动隧道后再自检"
        )
    raw_pub = str(
        cfg_section(cfg_section(runtime.cfg, "host"), "frp").get("public_addr", "") or ""
    ).strip()
    if not raw_pub:
        return SelfcheckStartResult(
            False, "empty_public_addr", "公网地址为空，请先填写公网地址后再自检"
        )
    try:
        parse_addr(raw_pub)
    except ValueError:
        return SelfcheckStartResult(
            False,
            "invalid_public_addr",
            "公网地址格式无效（%s），应为 主机:端口" % raw_pub,
        )

    def _wait_next(timeout_s: float) -> bool:
        """等待下一轮探测；若收到停止信号返回 True，若被手动唤醒或超时返回 False。"""
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            if runtime.stop_event.is_set():
                return True
            if runtime._selfcheck_wake.is_set():
                runtime._selfcheck_wake.clear()
                return False
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return False
            if runtime._selfcheck_wake.wait(min(rem, 0.25)):
                runtime._selfcheck_wake.clear()
                return runtime.stop_event.is_set()

    def _probe() -> None:
        log = get_logger()
        next_delay = max(0.0, float(delay))
        try:
            while not runtime.stop_event.is_set():
                if _wait_next(next_delay):
                    return
                next_delay = 600.0
                if not runtime.frp.is_running():
                    log.info("公网隧道自检停止：frpc 已不在运行")
                    return
                cur_pub = str(
                    cfg_section(cfg_section(runtime.cfg, "host"), "frp").get("public_addr", "")
                    or ""
                ).strip()
                if not cur_pub:
                    runtime.set_net_status("fail", "公网地址为空，无法完成外网连通性自检")
                    continue
                try:
                    pub_host, pub_port = parse_addr(cur_pub)
                except ValueError:
                    runtime.set_net_status(
                        "fail", "公网地址格式无效（%s），应为 主机:端口" % cur_pub
                    )
                    continue
                cur_local_port = int(runtime._selfcheck_port)
                try:
                    raw_sock = socket.create_connection((pub_host, pub_port), timeout=8.0)
                except OSError as exc:
                    log.warning("公网隧道自检失败：无法连接 %s:%d（%s）", pub_host, pub_port, exc)
                    runtime.set_net_status(
                        "fail", "无法连接 %s:%d（隧道未就绪？）" % (pub_host, pub_port)
                    )
                    continue
                sock: socket.socket = raw_sock
                try:
                    expected_fp = runtime.get_cert_fingerprint()
                    sock, _peer_fp = wrap_client_socket(
                        raw_sock,
                        expected_fp=expected_fp,
                        timeout=8.0,
                    )
                    client_handshake(sock, deadline=time.monotonic() + 8.0)
                    log.info("公网隧道自检通过：%s:%d TLS 回连握手成功", pub_host, pub_port)
                    runtime.set_net_status("ok", "%s:%d TLS 回连握手成功" % (pub_host, pub_port))
                except CertificatePinError as exc:
                    log.warning("公网隧道自检证书不匹配（%s:%d）：%s", pub_host, pub_port, exc)
                    runtime.set_net_status("fail", "返回非本服务证书（端口映射指向了其他服务？）")
                except (OSError, TimeoutError) as exc:
                    log.warning(
                        "公网隧道自检失败（%s:%d -> 本地 %d）：%s",
                        pub_host,
                        pub_port,
                        cur_local_port,
                        exc,
                    )
                    runtime.set_net_status(
                        "fail", "TLS 握手失败（隧道本地端口未指向 %d）" % cur_local_port
                    )
                finally:
                    try:
                        sock.close()
                    except OSError:
                        pass
        except Exception:
            log.exception("公网隧道自检线程异常退出")

    with runtime._selfcheck_lock:
        runtime._selfcheck_port = int(port)
        prev = runtime._selfcheck_thread
        if prev is not None and prev.is_alive():
            runtime._selfcheck_wake.set()
            return SelfcheckStartResult(
                True, "woken", "已唤醒外网连通性自检，正在探测 %s…" % raw_pub
            )
        runtime._selfcheck_wake.clear()
        th = threading.Thread(target=_probe, name="frp-selfcheck", daemon=True)
        runtime._selfcheck_thread = th
        th.start()
        return SelfcheckStartResult(True, "started", "已发起外网连通性自检（%s）…" % raw_pub)


_WindowItem = TypeVar("_WindowItem")


def _identity_ts(item: float) -> float:
    return item


@overload
def _fps_from_window(window: deque[float], now: float, ts_fn: None = None) -> float: ...


@overload
def _fps_from_window(
    window: deque[_WindowItem],
    now: float,
    ts_fn: Callable[[_WindowItem], float],
) -> float: ...


def _fps_from_window(
    window: deque[Any],
    now: float,
    ts_fn: Callable[[Any], float] | None = None,
) -> float:
    get_ts: Callable[[Any], float] = _identity_ts if ts_fn is None else ts_fn
    while window and (now - get_ts(window[0])) > 1.0:
        window.popleft()
    if len(window) >= 2:
        span = get_ts(window[-1]) - get_ts(window[0])
        return (len(window) - 1) / span if span > 0.0 else float(len(window))
    return 1.0 if window else 0.0


def _capture_loop(runtime: HostRuntime, params: PipelineParams) -> None:
    log = get_logger()
    fps_window: deque[float] = deque()
    with runtime.slot_lock:
        backend = runtime.slot["backend"]
        monitor = runtime.slot["monitor"]
        region = runtime.slot["region"]
        window_hwnd = runtime.slot.get("window_hwnd")
    src: CaptureSource = (
        runtime.capture_factory(backend, monitor, region)
        if runtime.capture_factory is not None
        else CaptureSource(
            backend,
            monitor,
            region,
            window_hwnd=window_hwnd,
            none_rebuild_s=5.0,
            none_rebuild_requires_dead=True,
            none_warn_s=30.0,
        )
    )
    if not src.working():
        log.error("采集后端初始化失败（dxgi/mss 均不可用）")

    def _on_still_edge(in_still: bool) -> None:
        if in_still:
            log.info("画面静止，暂停发送（%d fps 探测）", int(1.0 / params.still_probe_interval))
        else:
            log.info("画面变化，恢复发送")
        with runtime.stats_lock:
            runtime.stats["still"] = in_still

    gate = StillGate(
        params.point_thr, params.ratio_thr, params.still_quiet_s, on_edge=_on_still_edge
    )
    paused = False
    try:
        while not runtime.stop_event.is_set():
            if not runtime.local_demand_evt.is_set():
                if not paused:
                    paused = True
                    fps_window.clear()
                    # 暂停期间重置静止门控，避免恢复后沿用旧参考帧误判静止而漏发首帧
                    gate = StillGate(
                        params.point_thr,
                        params.ratio_thr,
                        params.still_quiet_s,
                        on_edge=_on_still_edge,
                    )
                    with runtime.stats_lock:
                        runtime.stats["capture_fps"] = 0.0
                        runtime.stats["still"] = False
                runtime.local_demand_evt.wait(0.2)
                continue
            if paused:
                paused = False
            with runtime.slot_lock:
                backend = runtime.slot["backend"]
                monitor = runtime.slot["monitor"]
                region = runtime.slot["region"]
                window_hwnd = runtime.slot.get("window_hwnd")
                fps_now = safe_int(runtime.slot["fps"], params.base_fps, 1, 240, warn=False)
            if window_hwnd is not None:
                if not src.set_params(backend, monitor, region, window_hwnd=window_hwnd):
                    continue
            else:
                try:
                    ok_params = src.set_params(backend, monitor, region, window_hwnd=None)
                except TypeError:
                    ok_params = src.set_params(backend, monitor, region)
                if not ok_params:
                    continue
            frame_interval = 1.0 / fps_now
            frame_start = time.perf_counter()
            ts_us = time.time_ns() // 1000
            bgr = src.grab()
            win_state = getattr(src, "window_state", "ok")
            win_msg = getattr(src, "window_status_message", "")
            with runtime.stats_lock:
                runtime.stats["capture_window_state"] = win_state
                runtime.stats["capture_status"] = win_msg
            if bgr is None:
                continue
            if params.still_enabled and not gate.check(bgr):
                wait = (
                    params.still_probe_interval
                    if gate.in_still
                    else max(0.0, frame_interval - (time.perf_counter() - frame_start))
                )
                if wait > 0:
                    runtime.stop_event.wait(wait)
                continue
            now = time.perf_counter()
            with runtime.slot_lock:
                runtime.slot["raw"] = bgr
                runtime.slot["raw_ts"] = ts_us
            runtime.raw_evt.set()
            fps_window.append(now)
            with runtime.stats_lock:
                runtime.stats["capture_fps"] = _fps_from_window(fps_window, now)
            wait = frame_interval - (time.perf_counter() - frame_start)
            if wait > 0:
                runtime.stop_event.wait(wait)
    finally:
        src.close()


def _store_encoded(runtime: HostRuntime, ef: EncodedFrame, raw_ts: int) -> None:
    with runtime.slot_lock:
        if ef.is_video:
            runtime.slot["video"] = ef.data
            runtime.slot["video_ts"] = ef.ts
            runtime.slot["is_key"] = ef.is_key
            runtime.slot["video_codec"] = ef.codec_id
            runtime.slot["bitrate"] = ef.bitrate
        else:
            runtime.slot["jpeg"] = ef.data
            runtime.slot["ts"] = raw_ts
            runtime.slot["bitrate"] = 0
        runtime.slot["encode_ms"] = ef.ms
        runtime.slot["out_w"] = ef.w
        runtime.slot["out_h"] = ef.h
    runtime.enc_evt.set()


def _encode_static_keyframe(
    runtime: HostRuntime,
    fe: FrameEncoder,
    last_frame: FrameBGR | None,
    cooldown_until: float,
) -> float:
    log = get_logger()
    with runtime.slot_lock:
        need_key = runtime.force_key
        runtime.force_key = False
    if not need_key:
        return cooldown_until
    if last_frame is None:
        with runtime.slot_lock:
            runtime.force_key = True
        return cooldown_until
    res, err = fe.force_idr(last_frame)
    if err is not None:
        now_k = time.perf_counter()
        if now_k >= cooldown_until:
            log.warning("静止期关键帧编码失败: %s（10 秒内不再重复告警）", err)
            cooldown_until = now_k + 10.0
        with runtime.slot_lock:
            runtime.force_key = True
        return cooldown_until
    if res is None:
        # 编码器不可用：走自包含 JPEG 回退出帧，避免静止期新观众永久黑屏。
        with runtime.slot_lock:
            quality = safe_int(runtime.slot["quality"], 75, 1, 100, warn=False)
        try:
            jpeg, ms = encode_bgr(last_frame, 1.0, quality, 0)
        except Exception as exc:
            now_j = time.perf_counter()
            if now_j >= cooldown_until:
                log.warning("静止期 JPEG 回退编码失败: %s", exc)
                cooldown_until = now_j + 10.0
            with runtime.slot_lock:
                runtime.force_key = True
            return cooldown_until
        now_ts = time.time_ns() // 1000
        _store_encoded(
            runtime,
            EncodedFrame(
                data=jpeg,
                is_key=False,
                is_video=False,
                ts=now_ts,
                ms=ms,
                frame=last_frame,
                w=last_frame.shape[1],
                h=last_frame.shape[0],
            ),
            now_ts,
        )
        return cooldown_until
    nal, is_key, encode_ms, out_ts = res
    if not is_key or fe.encoder is None:
        with runtime.slot_lock:
            runtime.force_key = True
        return cooldown_until
    _store_encoded(
        runtime,
        EncodedFrame(
            data=nal,
            is_key=True,
            is_video=True,
            ts=out_ts,
            ms=encode_ms,
            frame=last_frame,
            w=last_frame.shape[1],
            h=last_frame.shape[0],
            codec_id=fe.encoder.codec_id,
            bitrate=fe.encoder.bitrate,
        ),
        out_ts,
    )
    with runtime.stats_lock:
        runtime.stats["encode_ms"] = encode_ms
    return cooldown_until


def _encode_loop(runtime: HostRuntime, params: PipelineParams) -> None:
    log = get_logger()
    last_raw_ts = -1
    last_frame: FrameBGR | None = None
    enc_window: deque[float] = deque()
    cooldown_until = 0.0

    def _on_build(enc: VideoEncoder, w: int, h: int, bitrate: int) -> None:
        with runtime.codec_lock:
            runtime.video_encoder = enc
        with runtime.stats_lock:
            runtime.stats["codec_name"] = enc.name
            runtime.stats["keyint"] = params.keyint
        log.info(
            "启用视频编码器: %s（%dx%d，%d Kbps，keyint %d）",
            enc.name,
            w,
            h,
            bitrate // 1000,
            params.keyint,
        )

    def _on_drop() -> None:
        with runtime.codec_lock:
            runtime.video_encoder = None
        with runtime.stats_lock:
            runtime.stats["codec_name"] = ""

    def _on_error(err: Exception) -> None:
        nonlocal cooldown_until
        now = time.perf_counter()
        if now >= cooldown_until:
            log.warning("编码错误: %s（10 秒内不再重复告警）", err)
            cooldown_until = now + 10.0

    fe = FrameEncoder(
        fps=params.base_fps,
        bitrate=runtime.target_bitrate,
        keyint=params.keyint,
        encoder_sel=params.encoder_sel,
        preset=params.codec_preset,
        target_width=params.target_width,
        quality=params.base_quality,
        on_build=_on_build,
        on_drop=_on_drop,
        on_error=_on_error,
    )
    paused = False
    try:
        while not runtime.stop_event.is_set():
            if not runtime.local_demand_evt.is_set():
                if not paused:
                    paused = True
                    enc_window.clear()
                    with runtime.stats_lock:
                        runtime.stats["encode_fps"] = 0.0
                runtime.local_demand_evt.wait(0.2)
                continue
            if paused:
                paused = False
            with runtime.slot_lock:
                raw: FrameBGR | None = runtime.slot["raw"]
                raw_ts = int(runtime.slot["raw_ts"])
                scale = float(runtime.slot["scale"])
                quality = int(runtime.slot["quality"])
                fps_now = safe_int(runtime.slot["fps"], params.base_fps, 1, 240, warn=False)
                target_width = safe_int(
                    runtime.slot.get("target_width", params.target_width),
                    params.target_width,
                    0,
                    warn=False,
                )
                encoder_sel = normalize_encoder_sel(
                    runtime.slot.get("encoder_sel", params.encoder_sel)
                )
            if raw is None or raw_ts == last_raw_ts:
                if runtime.force_key:
                    cooldown_until = _encode_static_keyframe(
                        runtime, fe, last_frame, cooldown_until
                    )
                runtime.raw_evt.wait(0.05)
                runtime.raw_evt.clear()
                continue
            with runtime.slot_lock:
                force_key = runtime.force_key
                runtime.force_key = False
            with runtime.codec_lock:
                target_b = runtime.target_bitrate
            ef = fe.encode(
                raw,
                raw_ts,
                force_key=force_key,
                scale=scale,
                quality=quality,
                fps=fps_now,
                bitrate=target_b,
                target_width=target_width,
                encoder_sel=encoder_sel,
            )
            if ef is None:
                if force_key:
                    with runtime.slot_lock:
                        runtime.force_key = True
                runtime.raw_evt.wait(0.05)
                runtime.raw_evt.clear()
                continue
            last_frame = ef.frame
            last_raw_ts = raw_ts
            _store_encoded(runtime, ef, raw_ts)
            now = time.perf_counter()
            enc_window.append(now)
            with runtime.stats_lock:
                runtime.stats["encode_fps"] = _fps_from_window(enc_window, now)
                runtime.stats["encode_ms"] = ef.ms
                if ef.is_video:
                    runtime.stats["keyframe_total"] = ef.keyframes
                else:
                    runtime.stats["codec_name"] = "jpeg"
    finally:
        fe.close()
        with runtime.codec_lock:
            runtime.video_encoder = None


def _send_loop(runtime: HostRuntime) -> None:
    last_video_ts = -1
    last_jpeg_ts = -1
    local_seq = SeqCounter()
    send_window: deque[tuple[float, float]] = deque()
    paused = False
    while not runtime.stop_event.is_set():
        if not runtime.local_demand_evt.is_set():
            if not paused:
                paused = True
                send_window.clear()
                with runtime.stats_lock:
                    runtime.stats["send_fps"] = 0.0
                    runtime.stats["avg_send_ms"] = 0.0
            runtime.local_demand_evt.wait(0.2)
            continue
        if paused:
            paused = False
        delivered = 0
        with runtime.slot_lock:
            video = runtime.slot["video"]
            video_ts = int(runtime.slot["video_ts"])
            is_key = bool(runtime.slot["is_key"])
            video_codec = int(runtime.slot["video_codec"])
            jpeg = runtime.slot["jpeg"]
            ts = int(runtime.slot["ts"])
        if video is not None and video_ts != last_video_ts:
            send_start = time.perf_counter()
            try:
                pkt = pack_video(
                    video, video_ts, keyframe=is_key, codec=video_codec, seq=local_seq.next()
                )
                delivered = route_frame(runtime, "local", pkt, is_key=is_key, send_timeout=2.0)
                last_video_ts = video_ts
            except Exception as exc:
                get_logger().warning("视频广播错误: %s", exc)
        elif jpeg is not None and ts != last_jpeg_ts:
            send_start = time.perf_counter()
            try:
                delivered = route_frame(
                    runtime,
                    "local",
                    pack_frame(jpeg, ts),
                    is_jpeg=True,
                    send_timeout=2.0,
                )
                last_jpeg_ts = ts
            except Exception as exc:
                get_logger().warning("JPEG 广播错误: %s", exc)
        else:
            runtime.enc_evt.wait(0.05)
            runtime.enc_evt.clear()
            continue
        if not delivered:
            with runtime.stats_lock:
                runtime.stats["send_fps"] = 0.0
                runtime.stats["avg_send_ms"] = 0.0
            continue
        send_ms = (time.perf_counter() - send_start) * 1000.0
        now = time.perf_counter()
        send_window.append((now, send_ms))
        send_fps = _fps_from_window(send_window, now, lambda item: item[0])
        avg_ms = sum(ms for _, ms in send_window) / len(send_window) if send_window else 0.0
        with runtime.stats_lock:
            runtime.stats["send_fps"] = send_fps
            runtime.stats["avg_send_ms"] = avg_ms


def _set_encoder_bitrate(runtime: HostRuntime, bps: int, cooldown: float = 0.0) -> bool:
    if cooldown > 0.0:
        now_mono = time.monotonic()
        with runtime.stats_lock:
            last_abr = float(runtime.stats.get("last_abr_at", 0.0))
        if (now_mono - last_abr) < cooldown:
            return False
    with runtime.codec_lock:
        enc = runtime.video_encoder
        runtime.target_bitrate = bps
    if enc is None or not enc.available:
        return False
    try:
        changed = enc.set_bitrate(bps)
    except Exception as exc:
        get_logger().warning("ABR 码率调整失败: %s", exc)
        return False
    if changed:
        has_local_sub = _subscriber_count(runtime, "local") > 0
        with runtime.slot_lock:
            runtime.slot["bitrate"] = bps
            if has_local_sub:
                runtime.force_key = True
        if has_local_sub:
            runtime.raw_evt.set()
        with runtime.stats_lock:
            runtime.stats["abr_changes"] = int(runtime.stats["abr_changes"]) + 1
            runtime.stats["last_abr_at"] = time.monotonic()
        get_logger().info("ABR 码率调整: %d Kbps", bps // 1000)
    return changed


def _drop_encoder_bitrate(
    runtime: HostRuntime,
    cur_bitrate: int,
    min_bitrate: int,
    egress_bps: float,
) -> bool:
    """拥塞降档时按当前码率与出口带宽估算目标码率，并下发给编码器。"""
    target = int(cur_bitrate * 0.7)
    if egress_bps > 0:
        target = min(target, int(egress_bps * 0.9))
    new_b = max(min_bitrate, target)
    if new_b < cur_bitrate:
        return _set_encoder_bitrate(runtime, new_b)
    return False


def _worst_local_feedback(
    runtime: HostRuntime,
    now_mono: float | None = None,
) -> tuple[QualityFeedback | None, int]:
    """按严格多数派仲裁本地观看端的体验反馈，避免单个伪造或慢观众拉低全员画质。"""
    now = time.monotonic() if now_mono is None else now_mono
    with runtime.clients_lock:
        local_infos = [c for c in runtime.clients.values() if c.watch_source == "local"]
    total_local = len(local_infos)
    if total_local <= 0:
        return None, 0
    fresh_fbs: list[QualityFeedback] = []
    stuck_fbs: list[QualityFeedback] = []
    healthy_fbs: list[QualityFeedback] = []
    decode_bound_fbs: list[QualityFeedback] = []
    for info in local_infos:
        fb, at = info.latest_feedback()
        if fb is None or at <= 0.0 or (now - at) > FB_MAX_AGE_S:
            continue
        fresh_fbs.append(fb)
        if feedback_is_stuck(fb):
            stuck_fbs.append(fb)
        else:
            healthy_fbs.append(fb)
        if feedback_is_decode_bound(fb, fps=fb.src_fps):
            decode_bound_fbs.append(fb)
    count = len(fresh_fbs)
    if count == 0:
        return None, 0
    # 单观众时 1*2 > 1 仍允许正常降档；多观众时需超过半数报告卡顿才视为全房间拥塞。
    if len(stuck_fbs) * 2 > total_local:
        decode_quorum = len(decode_bound_fbs) * 2 > total_local
        return (
            _aggregate_feedback(
                stuck_fbs,
                stuck_quorum=True,
                decode_bound_quorum=decode_quorum,
                decode_bound_fbs=decode_bound_fbs,
            ),
            count,
        )
    if healthy_fbs:
        return (
            _aggregate_feedback(
                healthy_fbs,
                stuck_quorum=False,
                decode_bound_quorum=False,
                decode_bound_fbs=[],
            ),
            count,
        )
    return None, count


def _perf_tick(runtime: HostRuntime, params: PipelineParams) -> None:
    now_mono = time.monotonic()
    with runtime.stats_lock:
        stats = dict(runtime.stats)
    with runtime.slot_lock:
        quality = int(runtime.slot["quality"])
        scale = float(runtime.slot["scale"])
        fps_now = safe_int(runtime.slot["fps"], params.base_fps, 1, 240, warn=False)
        frame_ts = max(int(runtime.slot["video_ts"]), int(runtime.slot["ts"]))
        cur_bitrate = int(runtime.slot["bitrate"])
        video_mode = cur_bitrate > 0
    subscribers = _subscriber_count(runtime, "local")
    with runtime.clients_lock:
        infos = list(runtime.clients.values())
    client_ms: list[float] = []
    recent_drop = False
    egress_bps = 0.0
    for info in infos:
        if info.watch_source != "local":
            continue
        ms = info.recent_send_ms(now_mono)
        if ms > 0.0:
            client_ms.append(ms)
        if info.has_recent_drop(now_mono):
            recent_drop = True
        egress_bps += info.rate_kbps(now_mono, window=_ABR_EGRESS_WINDOW_S) * 8192.0
    avg_client_ms = sum(client_ms) / len(client_ms) if client_ms else 0.0
    effective_ms = max(float(stats["avg_send_ms"]), avg_client_ms)
    with runtime.stats_lock:
        runtime.stats["avg_send_ms"] = effective_ms
        runtime.stats["egress_bps"] = int(egress_bps)

    host_cfg = cfg_section(runtime.cfg, "host")
    perf_cfg = cfg_section(host_cfg, "perf")
    if (
        not bool(perf_cfg.get("adaptive", True))
        or bool(stats.get("still", False))
        or subscribers <= 0
    ):
        return
    base_fps = safe_int(host_cfg.get("fps", 30), 30, 1, 240, warn=False)
    base_quality = safe_int(host_cfg.get("jpeg_quality", 80), 80, 1, 100, warn=False)
    base_scale = safe_float(host_cfg.get("scale", 1.0), 1.0, 0.05, 4.0, warn=False)
    budget_ms = 1000.0 / max(fps_now, 1) * 0.8
    lag_us = (time.time_ns() // 1000 - frame_ts) if frame_ts > 0 else 0
    fb_worst, _ = _worst_local_feedback(runtime, now_mono)
    fb_stuck = feedback_is_stuck(fb_worst)
    congested = (
        effective_ms > budget_ms or recent_drop or (frame_ts > 0 and lag_us > 800_000) or fb_stuck
    )

    if congested:
        prefer_scale = fb_stuck and feedback_is_decode_bound(
            fb_worst,
            fps=fb_worst.src_fps if fb_worst else None,
        )
        if video_mode and prefer_scale:
            if scale > params.scale_min:
                scale = max(params.scale_min, round(scale * 0.8, 3))
            elif fps_now > params.fps_min:
                fps_now = max(params.fps_min, fps_now // 2)
            elif cur_bitrate > params.min_bitrate:
                _drop_encoder_bitrate(runtime, cur_bitrate, params.min_bitrate, egress_bps)
        elif video_mode and cur_bitrate > params.min_bitrate:
            _drop_encoder_bitrate(runtime, cur_bitrate, params.min_bitrate, egress_bps)
        elif not video_mode and quality > params.quality_min:
            quality = max(params.quality_min, quality - 10)
        elif scale > params.scale_min:
            scale = max(params.scale_min, round(scale * 0.8, 3))
        elif fps_now > params.fps_min:
            fps_now = max(params.fps_min, fps_now // 2)
        with runtime.slot_lock:
            runtime.slot["quality"] = quality
            runtime.slot["scale"] = scale
            runtime.slot["fps"] = fps_now
    elif (
        float(stats["send_fps"]) >= 5.0
        and not recent_drop
        and not fb_stuck
        and effective_ms < budget_ms * 0.5
    ):
        with runtime.codec_lock:
            max_bitrate = int(runtime.max_bitrate)
        if fps_now < base_fps:
            fps_now = min(base_fps, fps_now * 2)
        elif scale < base_scale:
            scale = min(base_scale, round(scale / 0.8, 3))
        elif video_mode and cur_bitrate < max_bitrate:
            new_b = min(max_bitrate, int(cur_bitrate * 1.3))
            _set_encoder_bitrate(runtime, new_b, cooldown=2.0)
            return
        elif not video_mode and quality < base_quality:
            quality = min(base_quality, quality + 10)
        else:
            return
        with runtime.slot_lock:
            runtime.slot["quality"] = quality
            runtime.slot["scale"] = scale
            runtime.slot["fps"] = fps_now


def _perf_loop(runtime: HostRuntime, params: PipelineParams) -> None:
    while not runtime.stop_event.wait(1.0):
        try:
            _perf_tick(runtime, params)
        except Exception:
            get_logger().exception("性能节拍异常，跳过本轮评估")


def _demand_tick(runtime: HostRuntime) -> None:
    runtime.sync_local_demand()
    runtime.sync_peer_demand()


def _room_state_tick(runtime: HostRuntime) -> None:
    with runtime.clients_lock:
        members = runtime.build_members_locked()
    key = tuple((m.id, m.name, m.sharing, m.watching, m.stale) for m in members)
    with runtime._room_state_lock:
        changed = key != runtime._room_state_key
        runtime._room_state_key = key
    if changed:
        runtime.broadcast_room_state()
    _demand_tick(runtime)


def _audio_subscriber_count(runtime: HostRuntime, source: str = "local") -> int:
    with runtime.clients_lock:
        return sum(
            1
            for info in runtime.clients.values()
            if info.watch_source == source and info.audio_capable
        )


def _audio_loop(runtime: HostRuntime) -> None:
    """共享端系统音频环回采集与 Opus 广播线程；硬件不可用时软降级且不影响视频推流。"""
    pipe: AudioCapturePipeline | None = None
    warned_unavail = False
    try:
        while not runtime.stop_event.is_set():
            if not runtime.audio_enabled:
                if pipe is not None:
                    pipe.close()
                    pipe = None
                warned_unavail = False
                runtime.audio_enabled_evt.wait(0.2)
                continue
            if (
                not runtime.local_demand_evt.is_set()
                or _audio_subscriber_count(runtime, "local") <= 0
            ):
                if pipe is not None:
                    pipe.close()
                    pipe = None
                runtime.stop_event.wait(0.1)
                continue
            if pipe is None:
                pipe = AudioCapturePipeline(
                    bitrate=runtime.audio_bitrate_bps,
                    capture_factory=runtime.audio_capture_factory,
                )
                if not pipe.available:
                    if not warned_unavail:
                        warned_unavail = True
                        get_logger().warning("共享端系统音频采集不可用，继续纯画面共享")
                    pipe.close()
                    pipe = None
                    runtime.stop_event.wait(2.0)
                    continue
                warned_unavail = False
            packets = pipe.poll_packets(timeout_s=0.02)
            for pkt in packets:
                if runtime.stop_event.is_set() or not runtime.audio_enabled:
                    break
                route_audio(runtime, "local", pkt, send_timeout=2.0)
            if not pipe.available:
                pipe.close()
                pipe = None
                runtime.stop_event.wait(1.0)
    finally:
        if pipe is not None:
            pipe.close()


def _room_state_loop(runtime: HostRuntime) -> None:
    while not runtime.stop_event.wait(1.0):
        try:
            _room_state_tick(runtime)
        except Exception:
            get_logger().exception("房间状态节拍异常，跳过本轮")


def run_server(runtime: HostRuntime) -> None:
    """绑定监听并运行完整共享端服务，直到 runtime.stop_event 置位。"""
    log = get_logger()
    params = PipelineParams.from_config(runtime.cfg)
    with runtime._listener_lock:
        existing = list(runtime._servers)
    servers = existing if existing else bind_listener(runtime)
    if not servers:
        return
    _listen_host, port, _bind_all = listen_target(runtime.cfg)
    log.info(
        "服务已启动，监听 %s:%d（fps=%d 质量=%d）",
        runtime.bound_addr,
        port,
        params.base_fps,
        params.base_quality,
    )
    start_tunnel_selfcheck(runtime, port)

    runtime.sync_local_demand()
    threads = [
        threading.Thread(
            target=_accept_loop, args=(servers, runtime), name="host-accept", daemon=True
        ),
        threading.Thread(
            target=_capture_loop, args=(runtime, params), name="host-capture", daemon=True
        ),
        threading.Thread(
            target=_encode_loop, args=(runtime, params), name="host-encode", daemon=True
        ),
        threading.Thread(target=_send_loop, args=(runtime,), name="host-send", daemon=True),
        threading.Thread(target=_audio_loop, args=(runtime,), name="host-audio", daemon=True),
        threading.Thread(target=_perf_loop, args=(runtime, params), name="host-perf", daemon=True),
        threading.Thread(target=_room_state_loop, args=(runtime,), name="host-room", daemon=True),
    ]
    for th in threads:
        th.start()

    try:
        while not runtime.stop_event.is_set():
            runtime.stop_event.wait(0.5)
    except KeyboardInterrupt:
        runtime.stop_event.set()
    finally:
        runtime.audio_enabled_evt.set()
        runtime.local_demand_evt.set()
        runtime.raw_evt.set()
        runtime.enc_evt.set()
        with runtime._listener_lock:
            to_close = list(runtime._servers)
            for srv in servers:
                if srv not in to_close:
                    to_close.append(srv)
            runtime._servers = []
            runtime._server = None
            runtime._listener_gen += 1
            runtime._rebind_event.set()
        _close_listeners(to_close)
        deadline = time.monotonic() + 2.0
        for th in threads:
            rem = deadline - time.monotonic()
            if rem > 0:
                th.join(timeout=rem)
        log.info("服务已停止")
