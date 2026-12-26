# -*- coding: utf-8 -*-
"""固定 v3 线布局，并将接收与超时记账从业务分发中分离。"""

import json
import select
import socket
import ssl
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, nullcontext
from typing import Any, NamedTuple

from cooppeek.core.constants import (
    CODEC_H264,
    CODEC_HEVC,
    CODEC_OPUS,
    MAGIC_CLIENT,
    MAGIC_SERVER,
    MAX_AUDIO_PAYLOAD,
    MAX_CTRL_PAYLOAD,
    MAX_PAYLOAD,
    MSG_AUDIO,
    MSG_CTRL,
    MSG_FRAME,
    MSG_VIDEO,
    VIDEO_FLAG_KEY,
)

_HEADER = struct.Struct(">BI")
_TS = struct.Struct(">Q")
_VIDEO = struct.Struct(">QBBI")
_AUDIO = struct.Struct(">QBBI")
_KINDS = (MSG_FRAME, MSG_CTRL, MSG_VIDEO, MSG_AUDIO)
_U32 = 0xFFFFFFFF
_COMPACT_AT = 65536
BytesLike = bytes | bytearray | memoryview
ParsedMessage = tuple[int, int | None, bytes | None]


class VideoPacket(NamedTuple):
    ts: int
    codec: int
    flags: int
    seq: int
    nal: bytes

    @property
    def is_keyframe(self) -> bool:
        return bool(self.flags & VIDEO_FLAG_KEY)


class AudioPacket(NamedTuple):
    ts: int
    codec: int
    flags: int
    seq: int
    data: bytes


def _timestamp(ts: int | None) -> int:
    return time.time_ns() // 1000 if ts is None else ts


def _max_payload_for(kind: int) -> int:
    if kind == MSG_CTRL:
        return MAX_CTRL_PAYLOAD
    if kind == MSG_AUDIO:
        return MAX_AUDIO_PAYLOAD
    return MAX_PAYLOAD


def _pack(kind: int, prefix: bytes, body: bytes | memoryview) -> bytes:
    size = len(prefix) + memoryview(body).nbytes
    if not 0 < size <= _max_payload_for(kind):
        raise ValueError("非法消息长度：%d" % size)
    return b"".join((_HEADER.pack(kind, size), prefix, body))


def pack_frame(jpeg_bytes: bytes | memoryview, ts: int | None = None) -> bytes:
    return _pack(MSG_FRAME, _TS.pack(_timestamp(ts)), jpeg_bytes)


def _validate_codec(codec: int) -> None:
    if codec not in (CODEC_H264, CODEC_HEVC):
        raise ValueError("不支持的视频编码：%d" % codec)


def pack_video(
    video_bytes: bytes | memoryview,
    ts: int | None = None,
    keyframe: bool = False,
    codec: int = CODEC_H264,
    seq: int = 0,
) -> bytes:
    _validate_codec(codec)
    return _pack(
        MSG_VIDEO,
        _VIDEO.pack(_timestamp(ts), codec, VIDEO_FLAG_KEY if keyframe else 0, seq & _U32),
        video_bytes,
    )


def peek_video_header(payload: BytesLike) -> tuple[int, int, int, int]:
    if len(payload) < _VIDEO.size:
        raise ValueError("视频载荷头不足 %d 字节" % _VIDEO.size)
    ts, codec, flags, seq = _VIDEO.unpack_from(payload)
    _validate_codec(codec)
    return ts, codec, flags, seq


def parse_video(payload: BytesLike) -> VideoPacket:
    ts, codec, flags, seq = peek_video_header(payload)
    return VideoPacket(ts, codec, flags, seq, bytes(memoryview(payload)[_VIDEO.size :]))


def _validate_audio_codec(codec: int) -> None:
    if codec != CODEC_OPUS:
        raise ValueError("不支持的音频编码：%d" % codec)


def pack_audio(
    audio_bytes: bytes | memoryview,
    ts: int | None = None,
    *,
    codec: int = CODEC_OPUS,
    flags: int = 0,
    seq: int = 0,
) -> bytes:
    _validate_audio_codec(codec)
    return _pack(
        MSG_AUDIO,
        _AUDIO.pack(_timestamp(ts), codec, flags & 0xFF, seq & _U32),
        audio_bytes,
    )


def peek_audio_header(payload: BytesLike) -> tuple[int, int, int, int]:
    if len(payload) < _AUDIO.size:
        raise ValueError("音频载荷头不足 %d 字节" % _AUDIO.size)
    ts, codec, flags, seq = _AUDIO.unpack_from(payload)
    _validate_audio_codec(codec)
    return ts, codec, flags, seq


def parse_audio(payload: BytesLike) -> AudioPacket:
    ts, codec, flags, seq = peek_audio_header(payload)
    return AudioPacket(ts, codec, flags, seq, bytes(memoryview(payload)[_AUDIO.size :]))


class SeqCounter:
    """零是有效序号，跳过它会在回绕时制造一次假丢帧。"""

    def __init__(self, start: int = 1) -> None:
        self._lock = threading.Lock()
        self._next = start & _U32

    def next(self) -> int:
        with self._lock:
            out = self._next
            self._next = (out + 1) & _U32
            return out


def pack_raw_ctrl(payload: bytes | memoryview) -> bytes:
    return _pack(MSG_CTRL, b"", payload)


def pack_msg(obj: dict[str, Any]) -> bytes:
    text = json.dumps(obj, ensure_ascii=False)
    # 对端文本里的游离代理位不应打断广播。
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        data = text.encode("utf-8", "replace")
    return pack_raw_ctrl(data)


def send_msg(sock: socket.socket, obj: dict[str, Any]) -> None:
    sock.sendall(pack_msg(obj))


def send_with_timeout(
    sock: Any,
    lock: AbstractContextManager[Any] | None,
    data: BytesLike,
    timeout: float | None,
) -> None:
    """在写锁保护下临时切换发送超时并写出数据，退出时安全恢复原超时。"""
    with lock if lock is not None else nullcontext():
        prev: float | None = None
        saved = False
        try:
            prev = sock.gettimeout()
            sock.settimeout(timeout)
            saved = True
        except Exception:
            saved = False
        try:
            sock.sendall(data)
        finally:
            if saved:
                try:
                    sock.settimeout(prev)
                except Exception:
                    pass


def _bounded_timeout(sock: socket.socket, deadline: float, original: float | None) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("收发总时限已耗尽")
    sock.settimeout(remaining if original is None else min(remaining, original))


def recv_exact(sock: socket.socket, n: int, deadline: float | None = None) -> bytes:
    """在整次读取的时限内累积数据，不为每个碎片保留独立对象。"""
    if n < 0:
        raise ValueError("读取长度不能为负")
    original = sock.gettimeout() if deadline is not None else None
    out = bytearray()
    try:
        while len(out) < n:
            if deadline is not None:
                _bounded_timeout(sock, deadline, original)
            chunk = sock.recv(min(65536, n - len(out)))
            if not chunk:
                raise ConnectionError("连接提前关闭，收到的数据不完整")
            out.extend(chunk)
    finally:
        if deadline is not None:
            sock.settimeout(original)
    return bytes(out)


def recv_msg(sock: socket.socket, deadline: float | None = None) -> dict[str, Any]:
    kind, length = _HEADER.unpack(recv_exact(sock, _HEADER.size, deadline))
    if kind != MSG_CTRL or not 0 < length <= MAX_CTRL_PAYLOAD:
        raise ConnectionError("非法控制消息头：类型 %d，长度 %d" % (kind, length))
    data = json.loads(recv_exact(sock, length, deadline).decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("控制消息的 JSON 顶层必须是对象")
    return data


def _send_magic(sock: socket.socket, magic: bytes, deadline: float | None) -> None:
    if deadline is None:
        sock.sendall(magic)
        return
    original = sock.gettimeout()
    try:
        _bounded_timeout(sock, deadline, original)
        sock.sendall(magic)
    finally:
        sock.settimeout(original)


def client_handshake(sock: socket.socket, deadline: float | None = None) -> None:
    _send_magic(sock, MAGIC_CLIENT, deadline)
    if recv_exact(sock, len(MAGIC_SERVER), deadline) != MAGIC_SERVER:
        raise ConnectionError("服务端握手响应无效")


def server_handshake(sock: socket.socket, deadline: float | None = None) -> None:
    if recv_exact(sock, len(MAGIC_CLIENT), deadline) != MAGIC_CLIENT:
        raise ConnectionError("客户端握手请求无效")
    _send_magic(sock, MAGIC_SERVER, deadline)


def tune_socket(
    sock: socket.socket,
    sndbuf: int | None = None,
    rcvbuf: int | None = None,
    keepalive: bool = True,
    keepalive_idle: int = 60,
) -> None:
    def set_option(level: int, option: int, value: int) -> bool:
        try:
            sock.setsockopt(level, option, value)
            return True
        except (OSError, ValueError, TypeError, OverflowError):
            return False

    set_option(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    if sndbuf:
        set_option(socket.SOL_SOCKET, socket.SO_SNDBUF, sndbuf)
    if rcvbuf:
        set_option(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
    if not set_option(socket.SOL_SOCKET, socket.SO_KEEPALIVE, int(keepalive)):
        return
    if not keepalive or keepalive_idle <= 0:
        return
    interval = max(1, keepalive_idle // 6)
    if sys.platform == "win32" and not hasattr(socket, "TCP_KEEPIDLE"):
        try:
            # socket.ioctl 在 Windows 内部调用 WSAIoctl；旧 Python 没有 TCP_KEEPIDLE。
            sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, keepalive_idle * 1000, interval * 1000))
        except (OSError, ValueError, TypeError, OverflowError):
            pass
    for name, value in (
        ("TCP_KEEPIDLE", keepalive_idle),
        ("TCP_KEEPINTVL", interval),
        ("TCP_KEEPCNT", 3),
    ):
        option = getattr(socket, name, None)
        if option is not None:
            set_option(socket.IPPROTO_TCP, option, value)


def _parse(buf: BytesLike, offset: int, raw: bool) -> ParsedMessage:
    available = len(buf) - offset
    if available < _HEADER.size:
        return 0, None, None
    kind, length = _HEADER.unpack_from(buf, offset)
    if kind not in _KINDS or not 0 < length <= _max_payload_for(kind):
        raise ValueError("非法消息头：类型 %d，长度 %d" % (kind, length))
    consumed = _HEADER.size + length
    if available < consumed:
        return 0, None, None
    start = offset if raw else offset + _HEADER.size
    return consumed, kind, bytes(memoryview(buf)[start : offset + consumed])


class RecvBuffer:
    """游标之前的字节不再可见；只在足够多数据已消费时搬移剩余数据。"""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._offset = 0

    def __len__(self) -> int:
        return len(self._buf) - self._offset

    def extend(self, chunk: BytesLike) -> None:
        self._buf.extend(chunk)

    def pop(
        self, raw_kinds: frozenset[int] = frozenset()
    ) -> tuple[int, bytes | memoryview, bytes | None] | None:
        raw = bool(len(self) and self._buf[self._offset] in raw_kinds)
        consumed, kind, data = _parse(self._buf, self._offset, raw)
        if kind is None or data is None:
            return None
        self._offset += consumed
        if self._offset == len(self._buf):
            self._buf.clear()
            self._offset = 0
        elif self._offset >= _COMPACT_AT and self._offset * 2 >= len(self._buf):
            del self._buf[: self._offset]
            self._offset = 0
        # 只物化一次可跨线程持有的整包 bytes；载荷视图与中继共用其存储。
        return (kind, memoryview(data)[_HEADER.size :], data) if raw else (kind, data, None)


def message_pump(
    sock: socket.socket,
    *,
    should_stop: Callable[[], bool],
    on_idle: Callable[[float, RecvBuffer], str | None],
    on_message: Callable[[int, bytes | memoryview, bytes | None], str | None],
    on_rx: Callable[[float], None] | None = None,
    on_recv_error: Callable[[OSError], str | None] | None = None,
    on_eof: Callable[[], str | None] | None = None,
    on_chunk: Callable[[], None] | None = None,
    on_batch: Callable[[RecvBuffer], None] | None = None,
    on_buf: Callable[[str, RecvBuffer, float, int], None] | None = None,
    on_tick: Callable[[float, RecvBuffer], str | None] | None = None,
    raw_kinds: Iterable[int] = (),
    max_drain_bytes: int = 0,
    max_drain_reads: int = 0,
) -> str | None:
    """将空转副作用与有数据时的时限检查分开，半包不会被算成已消费消息。

    启用 ``max_drain_bytes`` 与 ``max_drain_reads`` 时，在首包读回后非阻塞排空
    已就绪的后续 TLS 记录，使突发帧合并进入同一批处理而不阻塞稳态单帧。
    """
    buf = RecvBuffer()
    raw_set = frozenset(raw_kinds)
    can_drain = max_drain_bytes > 0 and max_drain_reads > 0
    while not should_stop():
        pending_fn = getattr(sock, "pending", None)
        has_pending = bool(callable(pending_fn) and pending_fn() > 0)
        if not has_pending:
            ready, _, _ = select.select([sock], [], [], 1.0)
            if not ready:
                idle_reason = on_idle(time.monotonic(), buf)
                if idle_reason is not None:
                    return idle_reason
                continue
        try:
            data = sock.recv(65536)
        except (ssl.SSLWantReadError, BlockingIOError):
            continue
        except OSError as exc:
            recv_reason = on_recv_error(exc) if on_recv_error else None
            if recv_reason is None:
                raise
            return recv_reason
        if not data:
            return on_eof() if on_eof else None
        now = time.monotonic()
        if on_rx:
            on_rx(now)
        if on_buf and not buf:
            on_buf("pre_empty", buf, now, 0)
        buf.extend(data)
        saw_eof = False
        drain_recv_exc: OSError | None = None
        if can_drain:
            drained_bytes = len(data)
            drained_reads = 0
            gettimeout_fn = getattr(sock, "gettimeout", None)
            settimeout_fn = getattr(sock, "settimeout", None)
            prev_timeout: float | None = None
            timeout_switched = False
            try:
                while (
                    drained_reads < max_drain_reads
                    and drained_bytes < max_drain_bytes
                    and not should_stop()
                ):
                    has_more = bool(callable(pending_fn) and pending_fn() > 0)
                    if not has_more:
                        try:
                            ready_more, _, _ = select.select([sock], [], [], 0.0)
                        except OSError as exc:
                            drain_recv_exc = exc
                            break
                        except ValueError:
                            drain_recv_exc = OSError("套接字已关闭")
                            break
                        if not ready_more:
                            break
                    if not timeout_switched and callable(gettimeout_fn) and callable(settimeout_fn):
                        prev_timeout = gettimeout_fn()
                        if prev_timeout != 0.0:
                            settimeout_fn(0.0)
                            timeout_switched = True
                    read_limit = min(65536, max_drain_bytes - drained_bytes)
                    try:
                        chunk = sock.recv(read_limit)
                    except (ssl.SSLWantReadError, BlockingIOError):
                        break
                    except OSError as exc:
                        drain_recv_exc = exc
                        break
                    if not chunk:
                        saw_eof = True
                        break
                    buf.extend(chunk)
                    drained_bytes += len(chunk)
                    drained_reads += 1
            finally:
                if timeout_switched and callable(settimeout_fn):
                    try:
                        settimeout_fn(prev_timeout)
                    except OSError:
                        pass
        if on_chunk:
            on_chunk()
        n_msgs = 0
        while (item := buf.pop(raw_set)) is not None:
            reason = on_message(*item)
            if reason is not None:
                return reason
            n_msgs += 1
        if on_batch:
            on_batch(buf)
        if on_buf:
            on_buf("post", buf, time.monotonic(), n_msgs)
        if on_tick:
            tick_reason = on_tick(time.monotonic(), buf)
            if tick_reason is not None:
                return tick_reason
        if saw_eof:
            return on_eof() if on_eof else None
        if drain_recv_exc is not None:
            recv_reason = on_recv_error(drain_recv_exc) if on_recv_error else None
            if recv_reason is None:
                raise drain_recv_exc
            return recv_reason
    return None
