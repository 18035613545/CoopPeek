# -*- coding: utf-8 -*-
"""单个观看端连接状态、速率/丢帧统计、限速桶与独立发送线程。"""

from __future__ import annotations

import queue
import socket
import threading
import time
from collections import deque
from typing import Any

from cooppeek.core.logging import get_logger
from cooppeek.protocol.framing import pack_msg, send_with_timeout
from cooppeek.protocol.messages import Act, QualityFeedback

#: 速率滑动窗口历史保留时长（覆盖 3 秒 ABR 均速窗口）。
_RATE_KEEP_S = 3.5
#: 客户端发送耗时样本有效窗口（秒），防切源后陈旧高延迟永久毒化 ABR。
SEND_MS_WINDOW_S = 3.0
#: 单连接控制消息 FIFO 队列上限，防止彻底卡死的对端导致内存无限增长。
_CTRL_QUEUE_MAX = 64
#: 单连接音频包有界 FIFO 队列上限（16 帧 ≈ 320 ms），与容量 1 的视频队列隔离。
_AUDIO_QUEUE_MAX = 16
#: 单个客户端每次发送循环最多连续排空的音频包数，保证音频低延迟同时不饿死视频与控制帧。
_AUDIO_DRAIN_BURST = 4
#: 单个观看端 FEEDBACK 最小受理间隔（秒），防止高频伪造反馈洪泛（正常客户端默认 3 秒上报一次）。
FEEDBACK_MIN_INTERVAL_S = 1.0
#: 单个观看端触发队友流 FB_ADJUST 转发的最小间隔（秒），防止单人反复重置共享者码率恢复计时器。
PEER_FB_MIN_INTERVAL_S = 2.0
#: 单个观看端 PING 心跳令牌桶持续速率（次/秒）与突发上限，放行正常保活并丢弃洪泛。
PING_RATE_PER_S = 2.0
PING_BURST = 5.0
#: 单个观看端被限流 WATCH_REJECT 回包的令牌桶速率（次/秒）与突发上限，防重复洪泛放大出站流量。
WATCH_REJECT_RATE_PER_S = 0.5
WATCH_REJECT_BURST = 2.0
#: 单个观看端待机/恢复 WATCH 切换的滑动窗口突发上限与窗口时长，放行快速切频道并防洪泛。
STANDBY_WATCH_BURST = 20
STANDBY_WATCH_WINDOW_S = 10.0


class ClientInfo:
    """单个观看端连接的状态与隔离发送通道（容量 1，慢客户端不拖累其他观众）。"""

    def __init__(
        self,
        addr: tuple[str, int] | str,
        username: str | None = None,
        *,
        ctrl_queue_max: int = _CTRL_QUEUE_MAX,
        audio_queue_max: int = _AUDIO_QUEUE_MAX,
    ) -> None:
        self.addr = addr
        self.username = username
        self.connected_at = time.monotonic()
        self.bytes_sent = 0
        self._window: deque[tuple[float, int]] = deque()
        self._lock = threading.Lock()
        self.last_rx_at = time.monotonic()
        self.last_up_at = 0.0
        self._fb_pair: tuple[QualityFeedback | None, float] = (None, 0.0)

        self.send_queue: queue.Queue[bytes] = queue.Queue(maxsize=1)
        self.dropped_frames = 0
        self.last_drop_at = 0.0
        self.last_send_ms = 0.0
        self.last_send_at = 0.0
        self._stop = threading.Event()
        self._send_cond = threading.Condition(self._lock)
        self._ctrl_queue: deque[bytes] = deque()
        self._ctrl_queue_max = max(1, int(ctrl_queue_max))
        self._ctrl_overflow = False
        self._pending_kick: bytes | None = None
        self._kick_done = threading.Event()
        self._kick_done.set()
        self._audio_queue: deque[bytes] = deque()
        self._audio_queue_max = max(1, int(audio_queue_max))
        self.dropped_audio_packets = 0
        self.audio_capable = False
        self._pending_room_state: bytes | dict[str, Any] | None = None
        self._pending_keyframe = False
        self.sender_active = False
        self._sender_thread: threading.Thread | None = None
        self._sender_tid: int | None = None

        self.watch_source = "local"
        self.need_key = True
        self.share_id: str | None = None
        self.viewer_id: str | None = None
        self.pending_unshare = False
        self._write_lock = threading.Lock()

        self._up_tokens = 0.0
        self._up_frames = 0.0
        self._up_at = 0.0
        self._up_dropped = 0
        self._up_warned_at = 0.0
        self._up_audio_tokens = 0.0
        self._up_audio_pkts = 0.0
        self._up_audio_at = 0.0
        self._up_audio_dropped = 0
        self._up_audio_warned_at = 0.0
        self._ctrl_btimes: deque[float] = deque()
        self._ctrl_bdropped = 0
        self._ctrl_bwarn_at = 0.0
        self._standby_wtimes: deque[float] = deque()
        self._standby_wdropped = 0
        self._standby_wwarn_at = 0.0
        self._fb_last_at = 0.0
        self._fb_dropped = 0
        self._fb_warn_at = 0.0
        self._peer_fb_at = 0.0
        self._ping_tokens = 0.0
        self._ping_at: float | None = None
        self._ping_dropped = 0
        self._ping_warn_at = 0.0
        self._watch_rej_tokens = 0.0
        self._watch_rej_at: float | None = None
        self._watch_rej_dropped = 0

    @property
    def member_id(self) -> str:
        """该连接在房间视图中的规范 ID（共享者优先 peer:<n>，否则 viewer:<n>）。"""
        return self.share_id or self.viewer_id or ""

    def allow_upstream(
        self,
        nbytes: int,
        max_kbps: float,
        max_fps: float,
        now: float | None = None,
    ) -> bool:
        """成员上行令牌桶：速率=max_kbps×125 B/s，桶容=2 秒额度以容忍关键帧突发。"""
        cur = time.monotonic() if now is None else now
        rate_bytes_s = max(1.0, float(max_kbps) * 125.0)
        burst_bytes = rate_bytes_s * 2.0
        fps_cap = max(1.0, float(max_fps))
        if self._up_at <= 0.0:
            self._up_tokens = burst_bytes
            self._up_frames = fps_cap
        else:
            elapsed = max(0.0, cur - self._up_at)
            self._up_tokens = min(burst_bytes, self._up_tokens + elapsed * rate_bytes_s)
            self._up_frames = min(fps_cap, self._up_frames + elapsed * fps_cap)
        self._up_at = cur
        if self._up_tokens < nbytes or self._up_frames < 1.0:
            self._up_dropped += 1
            return False
        self._up_tokens -= nbytes
        self._up_frames -= 1.0
        return True

    def allow_upstream_audio(
        self,
        nbytes: int,
        max_kbps: float = 160.0,
        max_pps: float = 75.0,
        now: float | None = None,
    ) -> bool:
        """成员上行音频令牌桶：独立记账字节与包速率，避免 50 pps Opus 挤占 30 fps 视频配额。"""
        cur = time.monotonic() if now is None else now
        rate_bytes_s = max(1.0, float(max_kbps) * 125.0)
        burst_bytes = rate_bytes_s * 1.0
        pps_cap = max(1.0, float(max_pps))
        if self._up_audio_at <= 0.0:
            self._up_audio_tokens = burst_bytes
            self._up_audio_pkts = pps_cap
        else:
            elapsed = max(0.0, cur - self._up_audio_at)
            self._up_audio_tokens = min(burst_bytes, self._up_audio_tokens + elapsed * rate_bytes_s)
            self._up_audio_pkts = min(pps_cap, self._up_audio_pkts + elapsed * pps_cap)
        self._up_audio_at = cur
        if self._up_audio_tokens < nbytes or self._up_audio_pkts < 1.0:
            self._up_audio_dropped += 1
            return False
        self._up_audio_tokens -= nbytes
        self._up_audio_pkts -= 1.0
        return True

    def allow_ctrl_broadcast(
        self,
        now: float | None = None,
        burst: int = 3,
        window: float = 10.0,
    ) -> bool:
        """限制触发全量广播的控制消息频率（默认 10 秒内最多 3 次）。"""
        cur = time.monotonic() if now is None else now
        cutoff = cur - window
        while self._ctrl_btimes and self._ctrl_btimes[0] < cutoff:
            self._ctrl_btimes.popleft()
        if len(self._ctrl_btimes) >= burst:
            self._ctrl_bdropped += 1
            if cur - self._ctrl_bwarn_at >= 10.0:
                self._ctrl_bwarn_at = cur
                get_logger().warning(
                    "客户端 %s 控制消息过于频繁（已丢弃 %d 条 watch/unshare）",
                    self.addr,
                    self._ctrl_bdropped,
                )
            return False
        self._ctrl_btimes.append(cur)
        return True

    def allow_standby_watch(
        self,
        now: float | None = None,
        burst: int = STANDBY_WATCH_BURST,
        window: float = STANDBY_WATCH_WINDOW_S,
    ) -> bool:
        """限制单客户端待机/恢复 WATCH 切换频率（默认 10 秒内最多 20 次），放行快速切频道并防洪泛。"""
        cur = time.monotonic() if now is None else now
        cutoff = cur - window
        while self._standby_wtimes and self._standby_wtimes[0] < cutoff:
            self._standby_wtimes.popleft()
        if len(self._standby_wtimes) >= burst:
            self._standby_wdropped += 1
            if cur - self._standby_wwarn_at >= 10.0:
                self._standby_wwarn_at = cur
                get_logger().warning(
                    "客户端 %s 待机切换过于频繁（已丢弃 %d 条 watch）",
                    self.addr,
                    self._standby_wdropped,
                )
            return False
        self._standby_wtimes.append(cur)
        return True

    def allow_feedback(
        self,
        now: float | None = None,
        min_interval: float = FEEDBACK_MIN_INTERVAL_S,
    ) -> bool:
        """限制单客户端 FEEDBACK 上报频率，拦截高频伪造反馈洪泛。"""
        cur = time.monotonic() if now is None else now
        interval = max(0.0, float(min_interval))
        with self._lock:
            if self._fb_last_at > 0.0 and (cur - self._fb_last_at) < interval:
                self._fb_dropped += 1
                warn_dropped = 0
                if cur - self._fb_warn_at >= 10.0:
                    self._fb_warn_at = cur
                    warn_dropped = self._fb_dropped
                should_warn = warn_dropped > 0
            else:
                self._fb_last_at = cur
                return True
        if should_warn:
            get_logger().warning(
                "客户端 %s 反馈消息过于频繁（已丢弃 %d 条 feedback）",
                self.addr,
                warn_dropped,
            )
        return False

    def allow_peer_fb_forward(
        self,
        now: float | None = None,
        min_interval: float = PEER_FB_MIN_INTERVAL_S,
    ) -> bool:
        """限制单客户端触发队友流 FB_ADJUST 转发的频率，防反复重置共享者恢复计时器。"""
        cur = time.monotonic() if now is None else now
        interval = max(0.0, float(min_interval))
        with self._lock:
            if self._peer_fb_at > 0.0 and (cur - self._peer_fb_at) < interval:
                return False
            self._peer_fb_at = cur
            return True

    def allow_ping(
        self,
        now: float | None = None,
        rate: float = PING_RATE_PER_S,
        burst: float = PING_BURST,
    ) -> bool:
        """单客户端 PING 回包令牌桶，放行正常心跳保活并拦截高频 PING 洪泛。"""
        cur = time.monotonic() if now is None else now
        rate_s = max(0.0, float(rate))
        cap = max(1.0, float(burst))
        warn_dropped = 0
        with self._lock:
            if self._ping_at is None:
                self._ping_tokens = cap
            else:
                elapsed = max(0.0, cur - self._ping_at)
                self._ping_tokens = min(cap, self._ping_tokens + elapsed * rate_s)
            self._ping_at = cur
            if self._ping_tokens < 1.0:
                self._ping_dropped += 1
                if cur - self._ping_warn_at >= 10.0:
                    self._ping_warn_at = cur
                    warn_dropped = self._ping_dropped
            else:
                self._ping_tokens -= 1.0
                return True
        if warn_dropped > 0:
            get_logger().warning(
                "客户端 %s PING 心跳过于频繁（已丢弃 %d 条 ping）",
                self.addr,
                warn_dropped,
            )
        return False

    def allow_watch_reject(
        self,
        now: float | None = None,
        rate: float = WATCH_REJECT_RATE_PER_S,
        burst: float = WATCH_REJECT_BURST,
    ) -> bool:
        """限制单客户端被限流后的 WATCH_REJECT 回包频率，避免重复洪泛触发出站放大。"""
        cur = time.monotonic() if now is None else now
        rate_s = max(0.0, float(rate))
        cap = max(1.0, float(burst))
        with self._lock:
            if self._watch_rej_at is None:
                self._watch_rej_tokens = cap
            else:
                elapsed = max(0.0, cur - self._watch_rej_at)
                self._watch_rej_tokens = min(cap, self._watch_rej_tokens + elapsed * rate_s)
            self._watch_rej_at = cur
            if self._watch_rej_tokens < 1.0:
                self._watch_rej_dropped += 1
                return False
            self._watch_rej_tokens -= 1.0
            return True

    def note_feedback(self, fb: QualityFeedback, now: float | None = None) -> None:
        cur = time.monotonic() if now is None else now
        with self._lock:
            self._fb_pair = (fb, cur)

    def clear_feedback(self) -> None:
        """切换画面源时清空旧源的体验反馈，防止陈旧报告计入新源的多数派仲裁。"""
        with self._lock:
            self._fb_pair = (None, 0.0)

    def latest_feedback(self) -> tuple[QualityFeedback | None, float]:
        with self._lock:
            return self._fb_pair

    def note_rx(self, now: float | None = None) -> None:
        self.last_rx_at = time.monotonic() if now is None else now

    def send_ctrl(
        self,
        sock: socket.socket,
        obj: dict[str, Any],
        send_timeout: float = 2.0,
    ) -> None:
        """发送控制消息：发送线程活跃时入队优先控制队列立即返回，未启动或单测回退走同步写锁。"""
        if self.sender_active:
            if threading.get_ident() == self._sender_tid:
                # 已处于该连接的唯一发送线程内：直接整包写出，零锁竞争、零每帧超时切换。
                sock.sendall(pack_msg(obj))
                return
            raw = pack_msg(obj)
            with self._send_cond:
                if self._stop.is_set():
                    raise OSError("客户端发送线程已停止")
                if self.sender_active:
                    if len(self._ctrl_queue) >= self._ctrl_queue_max:
                        self._ctrl_overflow = True
                        self._send_cond.notify_all()
                        raise OSError("控制消息发送队列已满")
                    self._ctrl_queue.append(raw)
                    self._send_cond.notify()
                    return
        send_with_timeout(sock, self._write_lock, pack_msg(obj), send_timeout)

    def send_raw_sync(self, sock: socket.socket, frame: bytes, send_timeout: float = 2.0) -> None:
        """同步发送路径（测试或未启用独立发送线程时使用），同样受写锁保护；发送线程内直接写出。"""
        if self.sender_active and threading.get_ident() == self._sender_tid:
            sock.sendall(frame)
            return
        send_with_timeout(sock, self._write_lock, frame, send_timeout)

    def enqueue_frame(self, frame: bytes) -> bool:
        """原子替换容量 1 发送队列中的最新帧；返回是否因队列满丢弃了旧帧。"""
        with self._send_cond:
            dropped = False
            try:
                self.send_queue.get_nowait()
                self.dropped_frames += 1
                self.last_drop_at = time.monotonic()
                dropped = True
            except queue.Empty:
                pass
            try:
                self.send_queue.put_nowait(frame)
            except queue.Full:
                pass
            self._send_cond.notify()
        return dropped

    def consume_frame(self) -> bytes | None:
        """原子取出待发最新视频帧，避免与 enqueue_frame 替换窗口竞态。"""
        with self._lock:
            try:
                return self.send_queue.get_nowait()
            except queue.Empty:
                return None

    def enqueue_audio(self, packet: bytes) -> bool:
        """向独立有界音频队列追加 Opus 包；队列满时丢弃最旧音频包，不影响视频队列与关键帧状态。"""
        with self._send_cond:
            dropped = False
            while len(self._audio_queue) >= self._audio_queue_max:
                self._audio_queue.popleft()
                self.dropped_audio_packets += 1
                dropped = True
            self._audio_queue.append(packet)
            self._send_cond.notify()
        return dropped

    def consume_audio(self) -> bytes | None:
        """原子取出一条待发音频包（FIFO）。"""
        with self._lock:
            if not self._audio_queue:
                return None
            return self._audio_queue.popleft()

    def clear_audio_queue(self) -> None:
        """切源时清空待发音频包，避免旧源音频在切源后继续发出。"""
        with self._lock:
            self._audio_queue.clear()

    def enqueue_room_state(self, msg: bytes | dict[str, Any]) -> None:
        """原子覆写待发房间状态最新快照并立即唤醒发送线程（不计入丢帧与 ABR 码率统计）。"""
        with self._send_cond:
            self._pending_room_state = msg
            self._send_cond.notify()

    def consume_room_state(self) -> bytes | dict[str, Any] | None:
        """原子取出并清除待发房间状态快照。"""
        with self._lock:
            msg = self._pending_room_state
            self._pending_room_state = None
            return msg

    def request_keyframe(self) -> None:
        """记录待发关键帧请求并唤醒独立发送线程（多次请求自动合并）。"""
        with self._send_cond:
            self._pending_keyframe = True
            self._send_cond.notify()

    def consume_keyframe_request(self) -> bool:
        """原子取出并清除待发关键帧请求标记。"""
        with self._lock:
            if not self._pending_keyframe:
                return False
            self._pending_keyframe = False
            return True

    def consume_ctrl(self) -> bytes | None:
        """原子取出一条待发序列化控制消息（FIFO）。"""
        with self._lock:
            if not self._ctrl_queue:
                return None
            return self._ctrl_queue.popleft()

    def enqueue_kick(self, raw: bytes) -> bool:
        """若发送线程活跃则投递最高优先级踢出帧并唤醒写出；未启动发送线程时返回 False。"""
        with self._send_cond:
            if not self.sender_active or self._stop.is_set():
                return False
            self._pending_kick = raw
            self._kick_done.clear()
            self._send_cond.notify_all()
            return True

    def consume_kick(self) -> bytes | None:
        """原子取出待发踢出控制帧。"""
        with self._lock:
            raw = self._pending_kick
            self._pending_kick = None
            return raw

    def wait_kick_flushed(self, timeout: float = 0.5) -> bool:
        """等待发送线程完成踢出帧写出（或退出），不持锁且有界超时。"""
        return self._kick_done.wait(timeout=max(0.0, float(timeout)))

    def has_ctrl_overflow(self) -> bool:
        """检查控制队列是否已发生溢出。"""
        with self._lock:
            return self._ctrl_overflow

    def _has_pending_work_locked(self) -> bool:
        return (
            self._pending_kick is not None
            or self._ctrl_overflow
            or bool(self._ctrl_queue)
            or self._pending_room_state is not None
            or self._pending_keyframe
            or bool(self._audio_queue)
            or not self.send_queue.empty()
        )

    def wait_send_work(self, stop_event: threading.Event, timeout: float = 0.2) -> bool:
        """在条件变量上等待控制快照或视频帧，避免轮询延迟与丢失唤醒。"""
        with self._send_cond:
            if self._stop.is_set() or stop_event.is_set():
                return False
            if self._has_pending_work_locked():
                return True
            self._send_cond.wait(timeout=timeout)
            if self._stop.is_set() or stop_event.is_set():
                return False
            return self._has_pending_work_locked()

    def record_sent(self, nbytes: int, now: float | None = None, send_ms: float = 0.0) -> None:
        cur = time.monotonic() if now is None else now
        with self._lock:
            self.bytes_sent += nbytes
            self._window.append((cur, nbytes))
            cutoff = cur - _RATE_KEEP_S
            while self._window and self._window[0][0] <= cutoff:
                self._window.popleft()
            if send_ms > 0.0:
                self.last_send_ms = send_ms
                self.last_send_at = cur

    def total_sent_mb(self) -> float:
        with self._lock:
            return self.bytes_sent / (1024.0 * 1024.0)

    def rate_kbps(self, now: float | None = None, window: float = 1.0) -> float:
        """最近 window 秒的平均发送速率（KB/s）。"""
        cur = time.monotonic() if now is None else now
        win = max(0.1, float(window))
        cutoff = cur - win
        total = 0.0
        with self._lock:
            for ts, n in self._window:
                if ts > cutoff:
                    total += n
        return total / (win * 1024.0)

    def has_recent_drop(self, now: float | None = None) -> bool:
        cur = time.monotonic() if now is None else now
        with self._lock:
            return self.last_drop_at > 0.0 and (cur - self.last_drop_at) < 1.0

    def recent_send_ms(self, now: float | None = None, window: float = SEND_MS_WINDOW_S) -> float:
        cur = time.monotonic() if now is None else now
        with self._lock:
            if self.last_send_at > 0.0 and (cur - self.last_send_at) <= window:
                return self.last_send_ms
            return 0.0

    def attach_sender_thread(self, thread: threading.Thread) -> None:
        """登记当前连接的唯一发送线程句柄，供断开时安全 join。"""
        with self._lock:
            self._sender_thread = thread

    def _bind_sender_thread(self, thread: threading.Thread) -> None:
        with self._send_cond:
            self._sender_thread = thread
            self._sender_tid = thread.ident
            self.sender_active = True

    def _unbind_sender_thread(self, thread: threading.Thread) -> None:
        with self._send_cond:
            if self._sender_thread is thread:
                self._sender_thread = None
            if self._sender_tid == thread.ident:
                self._sender_tid = None
            self.sender_active = False
            self._ctrl_queue.clear()
            self._pending_kick = None
            self._kick_done.set()
            self._audio_queue.clear()
            self._send_cond.notify_all()

    def signal_stop_sender(self) -> None:
        """非阻塞通知发送线程退出（配合先 close socket 再 join_sender 避免阻塞）。"""
        self._stop.set()
        with self._send_cond:
            self._send_cond.notify_all()

    def join_sender(self, timeout: float = 2.0) -> None:
        """等待发送线程彻底退出，防止陈旧线程写入已关闭或已替换的 socket。"""
        with self._lock:
            th = self._sender_thread
        if th is not None and th is not threading.current_thread() and th.is_alive():
            th.join(timeout=timeout)

    def stop_sender(self, join_timeout: float = 2.0) -> None:
        """停止并等待当前连接的发送线程退出。"""
        self.signal_stop_sender()
        if join_timeout > 0.0:
            self.join_sender(timeout=join_timeout)

    @property
    def send_stop(self) -> threading.Event:
        return self._stop


def client_sender_loop(
    sock: socket.socket,
    info: ClientInfo,
    runtime: Any,
    send_timeout: float = 2.0,
) -> None:
    """单个客户端的唯一发送线程：先排空优先控制队列，再发最新视频帧，零锁竞争与零每帧超时切换。"""
    cur_thread = threading.current_thread()
    info._bind_sender_thread(cur_thread)
    try:
        try:
            sock.settimeout(send_timeout)
        except OSError:
            pass
        while not info.send_stop.is_set() and not runtime.stop_event.is_set():
            if not info.wait_send_work(runtime.stop_event, timeout=0.2):
                continue
            if info.send_stop.is_set() or runtime.stop_event.is_set():
                break
            kick_raw = info.consume_kick()
            if kick_raw is not None:
                try:
                    sock.sendall(kick_raw)
                except OSError as exc:
                    get_logger().debug("异步发送踢出控制消息失败: %s", exc)
                finally:
                    info._kick_done.set()
                return
            if info.has_ctrl_overflow():
                runtime.drop_client(sock, "控制消息写入失败")
                return
            # 1) 先排空所有待发控制帧，确保心跳/关键帧/房间状态优先于视频帧发出
            while not info.send_stop.is_set() and not runtime.stop_event.is_set():
                if info.has_ctrl_overflow():
                    runtime.drop_client(sock, "控制消息写入失败")
                    return
                ctrl_raw = info.consume_ctrl()
                if ctrl_raw is not None:
                    try:
                        sock.sendall(ctrl_raw)
                    except OSError as exc:
                        get_logger().debug("异步发送控制消息失败: %s", exc)
                        runtime.drop_client(sock, "控制消息写入失败")
                        return
                    continue
                room_state = info.consume_room_state()
                if room_state is not None:
                    try:
                        if isinstance(room_state, bytes):
                            info.send_raw_sync(sock, room_state, send_timeout=send_timeout)
                        else:
                            info.send_ctrl(sock, room_state, send_timeout=send_timeout)
                    except OSError as exc:
                        get_logger().debug("异步推送房间状态失败: %s", exc)
                        runtime.drop_client(sock, "控制消息写入失败")
                        return
                    continue
                if info.consume_keyframe_request():
                    try:
                        info.send_ctrl(
                            sock,
                            {"action": Act.REQ_KEYFRAME.value},
                            send_timeout=send_timeout,
                        )
                    except OSError as exc:
                        get_logger().debug("异步发送关键帧请求失败: %s", exc)
                        runtime.drop_client(sock, "控制消息写入失败")
                        return
                    continue
                break
            if info.send_stop.is_set() or runtime.stop_event.is_set():
                break
            # 2) 发送独立有界音频队列中的待发音频包（不干扰视频丢帧与 ABR 耗时统计）
            for _ in range(_AUDIO_DRAIN_BURST):
                if info.send_stop.is_set() or runtime.stop_event.is_set():
                    break
                audio_pkt = info.consume_audio()
                if audio_pkt is None:
                    break
                try:
                    sock.sendall(audio_pkt)
                    info.record_sent(len(audio_pkt))
                except OSError:
                    runtime.drop_client(sock, "发送失败")
                    return
            if info.send_stop.is_set() or runtime.stop_event.is_set():
                break
            # 3) 再弹出单槽最新视频帧直接写出
            frame = info.consume_frame()
            if frame is None:
                continue
            try:
                start = time.perf_counter()
                sock.sendall(frame)
                info.record_sent(len(frame), send_ms=(time.perf_counter() - start) * 1000.0)
            except OSError:
                runtime.drop_client(sock, "发送失败")
                return
    finally:
        info._unbind_sender_thread(cur_thread)
