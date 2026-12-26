# -*- coding: utf-8 -*-
"""ClientInfo 队列丢帧自愈、上行限速令牌桶与控制帧节流测试。"""

import json
import socket
import threading
import time
import unittest
from unittest.mock import patch

from cooppeek.core.constants import MSG_CTRL, MSG_VIDEO
from cooppeek.host.client import ClientInfo, client_sender_loop
from cooppeek.protocol.framing import RecvBuffer, pack_msg, pack_video
from cooppeek.protocol.messages import Act


class TestClientInfo(unittest.TestCase):
    def _make_pair(self) -> tuple[socket.socket, socket.socket]:
        s1, s2 = socket.socketpair()
        self.addCleanup(s1.close)
        self.addCleanup(s2.close)
        s1.settimeout(2.0)
        s2.settimeout(2.0)
        return s1, s2

    def test_member_id_switches_between_viewer_and_peer(self) -> None:
        info = ClientInfo(("127.0.0.1", 12345), username="alice")
        info.viewer_id = "viewer:7"
        self.assertEqual(info.member_id, "viewer:7")
        info.share_id = "peer:7"
        self.assertEqual(info.member_id, "peer:7")

    def test_enqueue_frame_replaces_oldest_and_tracks_drop(self) -> None:
        info = ClientInfo(("127.0.0.1", 10001))
        f1 = pack_video(b"a", keyframe=True, seq=1)
        f2 = pack_video(b"b", keyframe=False, seq=2)

        # 容量 1 队列：第一帧入队无丢弃，第二帧替换旧帧并记丢帧
        self.assertFalse(info.enqueue_frame(f1))
        self.assertEqual(info.dropped_frames, 0)
        self.assertTrue(info.enqueue_frame(f2))
        self.assertEqual(info.dropped_frames, 1)
        self.assertTrue(info.has_recent_drop(now=time.monotonic()))
        self.assertEqual(info.send_queue.get_nowait(), f2)

    def test_upstream_token_bucket_exact_rate(self) -> None:
        info = ClientInfo(("127.0.0.1", 10002))
        # 1000 kbps = 125_000 B/s，突发上限 = 250_000 B
        t0 = 1000.0
        self.assertTrue(info.allow_upstream(200_000, max_kbps=1000, max_fps=30, now=t0))
        # 同一时刻只剩 50_000 B，再发 100_000 B 应被拒
        self.assertFalse(info.allow_upstream(100_000, max_kbps=1000, max_fps=30, now=t0))
        # 过 0.5 秒补回 62_500 B（共 112_500 B），再发 100_000 B 应放行
        self.assertTrue(info.allow_upstream(100_000, max_kbps=1000, max_fps=30, now=t0 + 0.5))

    def test_ctrl_broadcast_rate_limit(self) -> None:
        info = ClientInfo(("127.0.0.1", 10003))
        t0 = 2000.0
        for _ in range(3):
            self.assertTrue(info.allow_ctrl_broadcast(now=t0, burst=3, window=10.0))
        self.assertFalse(info.allow_ctrl_broadcast(now=t0, burst=3, window=10.0))
        self.assertTrue(info.allow_ctrl_broadcast(now=t0 + 10.5, burst=3, window=10.0))

    def test_standby_watch_rate_limit_allows_rapid_switches(self) -> None:
        info = ClientInfo(("127.0.0.1", 10013))
        t0 = 2500.0
        for _ in range(20):
            self.assertTrue(info.allow_standby_watch(now=t0))
        self.assertFalse(info.allow_standby_watch(now=t0))
        self.assertTrue(info.allow_standby_watch(now=t0 + 10.5))

    def test_ping_token_bucket_allows_keepalive_and_drops_flood(self) -> None:
        info = ClientInfo(("127.0.0.1", 10011))
        t0 = 3000.0
        for _ in range(5):
            self.assertTrue(info.allow_ping(now=t0, rate=2.0, burst=5.0))
        # 突发耗尽后立即洪泛被拦截
        self.assertFalse(info.allow_ping(now=t0, rate=2.0, burst=5.0))
        self.assertFalse(info.allow_ping(now=t0 + 0.2, rate=2.0, burst=5.0))
        # 经过 0.5 秒补回 1 个令牌后恢复放行
        self.assertTrue(info.allow_ping(now=t0 + 0.5, rate=2.0, burst=5.0))
        self.assertFalse(info.allow_ping(now=t0 + 0.5, rate=2.0, burst=5.0))

    def test_watch_reject_token_bucket_bounds_throttled_replies(self) -> None:
        info = ClientInfo(("127.0.0.1", 10012))
        t0 = 4000.0
        self.assertTrue(info.allow_watch_reject(now=t0, rate=0.5, burst=2.0))
        self.assertTrue(info.allow_watch_reject(now=t0, rate=0.5, burst=2.0))
        self.assertFalse(info.allow_watch_reject(now=t0, rate=0.5, burst=2.0))
        # 经过 2.0 秒补回 1 个令牌后允许再回 1 条
        self.assertTrue(info.allow_watch_reject(now=t0 + 2.0, rate=0.5, burst=2.0))
        self.assertFalse(info.allow_watch_reject(now=t0 + 2.0, rate=0.5, burst=2.0))

    def test_sender_loop_delivers_ctrl_and_video(self) -> None:
        s1, s2 = self._make_pair()
        info = ClientInfo(("127.0.0.1", 10004))
        dropped: list[str] = []

        class _StubRuntime:
            stop_event = threading.Event()

            def drop_client(self, _s: socket.socket, reason: str) -> bool:
                dropped.append(reason)
                return True

        th = threading.Thread(
            target=client_sender_loop,
            args=(s1, info, _StubRuntime()),
            daemon=True,
        )
        th.start()
        try:
            info.send_ctrl(s1, {"action": "ping", "t": 123})
            info.enqueue_frame(pack_video(b"xyz", keyframe=True, seq=9))

            buf = RecvBuffer()
            got: list[tuple[int, bytes]] = []
            deadline = time.monotonic() + 2.0
            while len(got) < 2 and time.monotonic() < deadline:
                chunk = s2.recv(4096)
                self.assertTrue(chunk)
                buf.extend(chunk)
                while True:
                    item = buf.pop()
                    if item is None:
                        break
                    kind, payload, _raw = item
                    got.append((kind, bytes(payload)))

            self.assertEqual(len(got), 2)
            self.assertEqual(got[0][0], MSG_CTRL)
            self.assertIn(b"ping", got[0][1])
            self.assertEqual(got[1][0], MSG_VIDEO)
            self.assertIn(b"xyz", got[1][1])
        finally:
            info.stop_sender()
            th.join(timeout=2.0)
        self.assertGreater(info.total_sent_mb(), 0.0)
        self.assertEqual(dropped, [])
        self.assertTrue(pack_msg({"action": "pong"}).startswith(bytes([MSG_CTRL])))

    def test_sender_loop_wakes_and_coalesces_keyframe_requests(self) -> None:
        s1, s2 = self._make_pair()
        info = ClientInfo(("127.0.0.1", 10005))
        info.sender_active = True
        dropped: list[str] = []

        class _StubRuntime:
            stop_event = threading.Event()

            def drop_client(self, _s: socket.socket, reason: str) -> bool:
                dropped.append(reason)
                return True

        # 1) 启动前连续多次 request_keyframe 应合并为一条 REQ_KEYFRAME 且立即唤醒
        for _ in range(5):
            info.request_keyframe()

        th = threading.Thread(
            target=client_sender_loop,
            args=(s1, info, _StubRuntime()),
            daemon=True,
        )
        t0 = time.monotonic()
        th.start()
        try:
            buf = RecvBuffer()
            got: list[dict[str, object]] = []
            deadline = time.monotonic() + 2.0
            while not got and time.monotonic() < deadline:
                chunk = s2.recv(4096)
                self.assertTrue(chunk)
                buf.extend(chunk)
                while True:
                    item = buf.pop()
                    if item is None:
                        break
                    kind, payload, _raw = item
                    self.assertEqual(kind, MSG_CTRL)
                    got.append(json.loads(bytes(payload).decode("utf-8")))

            # 应立即唤醒送达，远低于 0.2s 空闲超时，且 5 次请求合并为 1 条消息
            self.assertLess(time.monotonic() - t0, 0.15)
            self.assertEqual(got, [{"action": Act.REQ_KEYFRAME.value}])

            # 2) 运行态空闲等待中调用 request_keyframe 也应立即唤醒
            time.sleep(0.03)
            t1 = time.monotonic()
            info.request_keyframe()
            got2: list[dict[str, object]] = []
            deadline = time.monotonic() + 2.0
            while not got2 and time.monotonic() < deadline:
                chunk = s2.recv(4096)
                self.assertTrue(chunk)
                buf.extend(chunk)
                while True:
                    item = buf.pop()
                    if item is None:
                        break
                    kind, payload, _raw = item
                    self.assertEqual(kind, MSG_CTRL)
                    got2.append(json.loads(bytes(payload).decode("utf-8")))
            self.assertLess(time.monotonic() - t1, 0.15)
            self.assertEqual(got2, [{"action": Act.REQ_KEYFRAME.value}])
        finally:
            info.stop_sender()
            th.join(timeout=2.0)
        self.assertFalse(th.is_alive())
        self.assertFalse(info.sender_active)
        self.assertEqual(dropped, [])

    def test_sender_loop_drops_stalled_client_on_keyframe_oserror(self) -> None:
        s1, _s2 = self._make_pair()
        info = ClientInfo(("127.0.0.1", 10006))
        info.sender_active = True
        dropped: list[tuple[socket.socket, str]] = []

        class _StubRuntime:
            stop_event = threading.Event()

            def drop_client(self, sock: socket.socket, reason: str) -> bool:
                dropped.append((sock, reason))
                return True

        with patch.object(info, "send_ctrl", side_effect=OSError("stalled write")):
            info.request_keyframe()
            th = threading.Thread(
                target=client_sender_loop,
                args=(s1, info, _StubRuntime()),
                daemon=True,
            )
            th.start()
            th.join(timeout=2.0)

        self.assertFalse(th.is_alive())
        self.assertFalse(info.sender_active)
        self.assertEqual(dropped, [(s1, "控制消息写入失败")])

    def test_sender_loop_prioritizes_and_coalesces_room_state_ahead_of_video(self) -> None:
        s1, s2 = self._make_pair()
        info = ClientInfo(("127.0.0.1", 10007))
        info.sender_active = True
        dropped: list[str] = []

        class _StubRuntime:
            stop_event = threading.Event()

            def drop_client(self, _s: socket.socket, reason: str) -> bool:
                dropped.append(reason)
                return True

        # 先入队视频帧，再连续入队 3 份 ROOM_STATE；发送线程应优先发最新 ROOM_STATE，再发视频帧
        video_frame = pack_video(b"vid-payload", keyframe=True, seq=42)
        info.enqueue_frame(video_frame)
        info.enqueue_room_state(
            {
                "action": Act.ROOM_STATE.value,
                "room_name": "v1",
                "self_id": "viewer:1",
                "members": [],
            }
        )
        info.enqueue_room_state(
            {
                "action": Act.ROOM_STATE.value,
                "room_name": "v2",
                "self_id": "viewer:1",
                "members": [],
            }
        )
        latest_state = {
            "action": Act.ROOM_STATE.value,
            "room_name": "v3",
            "self_id": "viewer:1",
            "members": [],
        }
        info.enqueue_room_state(latest_state)

        # ROOM_STATE 合并覆写不得计入视频丢帧
        self.assertEqual(info.dropped_frames, 0)

        th = threading.Thread(
            target=client_sender_loop,
            args=(s1, info, _StubRuntime()),
            daemon=True,
        )
        t0 = time.monotonic()
        th.start()
        try:
            buf = RecvBuffer()
            got: list[tuple[int, bytes]] = []
            deadline = time.monotonic() + 2.0
            while len(got) < 2 and time.monotonic() < deadline:
                chunk = s2.recv(4096)
                self.assertTrue(chunk)
                buf.extend(chunk)
                while True:
                    item = buf.pop()
                    if item is None:
                        break
                    kind, payload, _raw = item
                    got.append((kind, bytes(payload)))

            self.assertLess(time.monotonic() - t0, 0.15)
            self.assertEqual(len(got), 2)
            # 第一条必须是合并后的最新 ROOM_STATE，第二条才是视频帧
            self.assertEqual(got[0][0], MSG_CTRL)
            self.assertEqual(json.loads(got[0][1].decode("utf-8")), latest_state)
            self.assertEqual(got[1][0], MSG_VIDEO)
            self.assertIn(b"vid-payload", got[1][1])
            # 累计发送字节只统计视频帧，不包含 ROOM_STATE 控制帧
            # 对端 recv 返回时发送线程可能尚未从 sendall 返回并执行 record_sent，短轮询等待统计落账
            stat_deadline = time.monotonic() + 1.0
            while info.bytes_sent < len(video_frame) and time.monotonic() < stat_deadline:
                time.sleep(0.002)
            self.assertEqual(info.bytes_sent, len(video_frame))
            self.assertEqual(info.dropped_frames, 0)

            # 空闲等待中追加 ROOM_STATE 也应通过条件变量立即唤醒，且不计入 bytes_sent
            time.sleep(0.03)
            t1 = time.monotonic()
            follow_state = {
                "action": Act.ROOM_STATE.value,
                "room_name": "v4",
                "self_id": "viewer:1",
                "members": [],
            }
            info.enqueue_room_state(follow_state)
            got2: list[dict[str, object]] = []
            deadline = time.monotonic() + 2.0
            while not got2 and time.monotonic() < deadline:
                chunk = s2.recv(4096)
                self.assertTrue(chunk)
                buf.extend(chunk)
                while True:
                    item = buf.pop()
                    if item is None:
                        break
                    kind, payload, _raw = item
                    self.assertEqual(kind, MSG_CTRL)
                    got2.append(json.loads(bytes(payload).decode("utf-8")))
            self.assertLess(time.monotonic() - t1, 0.15)
            self.assertEqual(got2, [follow_state])
            self.assertEqual(info.bytes_sent, len(video_frame))
        finally:
            info.stop_sender()
            th.join(timeout=2.0)
        self.assertFalse(th.is_alive())
        self.assertFalse(info.sender_active)
        self.assertEqual(dropped, [])

    def test_sender_loop_drops_stalled_client_on_room_state_oserror(self) -> None:
        s1, _s2 = self._make_pair()
        info = ClientInfo(("127.0.0.1", 10008))
        info.sender_active = True
        dropped: list[tuple[socket.socket, str]] = []

        class _StubRuntime:
            stop_event = threading.Event()

            def drop_client(self, sock: socket.socket, reason: str) -> bool:
                dropped.append((sock, reason))
                return True

        with patch.object(info, "send_ctrl", side_effect=OSError("stalled room_state write")):
            info.enqueue_room_state(
                {
                    "action": Act.ROOM_STATE.value,
                    "room_name": "r",
                    "self_id": "viewer:1",
                    "members": [],
                }
            )
            th = threading.Thread(
                target=client_sender_loop,
                args=(s1, info, _StubRuntime()),
                daemon=True,
            )
            th.start()
            th.join(timeout=2.0)

        self.assertFalse(th.is_alive())
        self.assertFalse(info.sender_active)
        self.assertEqual(dropped, [(s1, "控制消息写入失败")])

    def test_sender_loop_sends_and_coalesces_prepacked_room_state_bytes(self) -> None:
        s1, s2 = self._make_pair()
        info = ClientInfo(("127.0.0.1", 10018))
        info.sender_active = True
        dropped: list[str] = []

        class _StubRuntime:
            stop_event = threading.Event()

            def drop_client(self, _s: socket.socket, reason: str) -> bool:
                dropped.append(reason)
                return True

        latest_state = {
            "action": Act.ROOM_STATE.value,
            "room_name": "v2",
            "self_id": "viewer:1",
            "members": [],
        }
        info.enqueue_room_state(
            pack_msg(
                {
                    "action": Act.ROOM_STATE.value,
                    "room_name": "v1",
                    "self_id": "viewer:1",
                    "members": [],
                }
            )
        )
        info.enqueue_room_state(pack_msg(latest_state))

        th = threading.Thread(
            target=client_sender_loop,
            args=(s1, info, _StubRuntime()),
            daemon=True,
        )
        th.start()
        try:
            buf = RecvBuffer()
            deadline = time.monotonic() + 2.0
            got: list[dict[str, object]] = []
            while not got and time.monotonic() < deadline:
                chunk = s2.recv(4096)
                self.assertTrue(chunk)
                buf.extend(chunk)
                while (item := buf.pop()) is not None:
                    kind, payload, _raw = item
                    self.assertEqual(kind, MSG_CTRL)
                    got.append(json.loads(bytes(payload).decode("utf-8")))
            self.assertEqual(got, [latest_state])
            self.assertEqual(info.bytes_sent, 0)
            self.assertEqual(info.dropped_frames, 0)
        finally:
            info.stop_sender()
            th.join(timeout=2.0)
        self.assertEqual(dropped, [])

    def _make_tcp_pair(self) -> tuple[socket.socket, socket.socket]:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        cli.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        cli.connect(("127.0.0.1", port))
        acc, _ = srv.accept()
        srv.close()
        acc.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.addCleanup(cli.close)
        self.addCleanup(acc.close)
        return cli, acc

    def test_send_ctrl_does_not_block_under_tcp_backpressure_and_preserves_frames(self) -> None:
        sender_sock, receiver_sock = self._make_tcp_pair()
        receiver_sock.settimeout(5.0)
        info = ClientInfo(("127.0.0.1", 10009))
        info.sender_active = True
        dropped: list[str] = []

        class _StubRuntime:
            stop_event = threading.Event()

            def drop_client(self, _s: socket.socket, reason: str) -> bool:
                dropped.append(reason)
                return True

        video_in_flight = threading.Event()
        release_video = threading.Event()
        self.addCleanup(release_video.set)

        class _GateSock:
            """在首次大视频帧 sendall 处确定性模拟 TCP 背压，放行后仍走真实 TCP socket。"""

            def __init__(self, inner: socket.socket) -> None:
                self._inner = inner
                self._gated = False

            def settimeout(self, t: float | None) -> None:
                self._inner.settimeout(t)

            def gettimeout(self) -> float | None:
                return self._inner.gettimeout()

            def sendall(self, data: bytes) -> None:
                if not self._gated:
                    self._gated = True
                    video_in_flight.set()
                    release_video.wait(timeout=5.0)
                self._inner.sendall(data)

            def close(self) -> None:
                self._inner.close()

        gate_sock = _GateSock(sender_sock)

        # 构造 256 KiB 跨分片大视频帧，在首次 sendall 处模拟背压阻塞（避免 Windows 小缓冲 Nagle+Delayed-ACK  stalls）
        big_payload = bytes(range(256)) * 1024  # 256 KiB
        big_video = pack_video(big_payload, keyframe=True, seq=77)
        ctrl_obj = {"action": Act.PONG.value, "t": 987654321}

        th = threading.Thread(
            target=client_sender_loop,
            args=(gate_sock, info, _StubRuntime(), 5.0),
            daemon=True,
        )
        info.attach_sender_thread(th)
        th.start()
        try:
            info.enqueue_frame(big_video)
            # 等待发送线程进入阻塞 sendall
            self.assertTrue(video_in_flight.wait(timeout=2.0))

            t0 = time.perf_counter()
            info.send_ctrl(gate_sock, ctrl_obj)  # type: ignore[arg-type]
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 50.0, "send_ctrl 在 TCP 背压下耗时 %.2f ms" % elapsed_ms)

            # 放行视频帧并由对端排空真实 TCP 流，校验完整视频帧与完整控制帧均无损坏、无交错
            release_video.set()
            buf = RecvBuffer()
            got: list[tuple[int, bytes]] = []
            read_deadline = time.monotonic() + 5.0
            while len(got) < 2 and time.monotonic() < read_deadline:
                chunk = receiver_sock.recv(65536)
                self.assertTrue(chunk)
                buf.extend(chunk)
                while True:
                    item = buf.pop()
                    if item is None:
                        break
                    kind, payload, _raw = item
                    got.append((kind, bytes(payload)))

            self.assertEqual(len(got), 2)
            self.assertEqual(got[0][0], MSG_VIDEO)
            self.assertTrue(got[0][1].endswith(big_payload))
            self.assertEqual(got[1][0], MSG_CTRL)
            self.assertEqual(json.loads(got[1][1].decode("utf-8")), ctrl_obj)
        finally:
            release_video.set()
            info.stop_sender()
        self.assertFalse(th.is_alive())
        self.assertFalse(info.sender_active)
        self.assertEqual(dropped, [])

    def test_sender_loop_zero_per_frame_timeout_toggling_and_ctrl_overflow_drop(self) -> None:
        s1, s2 = self._make_pair()

        class _CountingSock:
            def __init__(self, inner: socket.socket) -> None:
                self._inner = inner
                self.get_calls = 0
                self.set_calls = 0
                self.block_evt: threading.Event | None = None
                self.entered_evt = threading.Event()

            def gettimeout(self) -> float | None:
                self.get_calls += 1
                return self._inner.gettimeout()

            def settimeout(self, t: float | None) -> None:
                self.set_calls += 1
                self._inner.settimeout(t)

            def sendall(self, data: bytes) -> None:
                if self.block_evt is not None:
                    self.entered_evt.set()
                    self.block_evt.wait(timeout=2.0)
                self._inner.sendall(data)

        cs1 = _CountingSock(s1)
        info = ClientInfo(("127.0.0.1", 10010), ctrl_queue_max=8)
        info.sender_active = True
        dropped: list[str] = []

        class _StubRuntime:
            stop_event = threading.Event()

            def drop_client(self, _s: socket.socket, reason: str) -> bool:
                dropped.append(reason)
                return True

        th = threading.Thread(
            target=client_sender_loop,
            args=(cs1, info, _StubRuntime()),
            daemon=True,
        )
        info.attach_sender_thread(th)
        th.start()
        try:
            for idx in range(5):
                info.send_ctrl(cs1, {"action": Act.PONG.value, "t": idx})  # type: ignore[arg-type]
                info.enqueue_frame(pack_video(b"v%d" % idx, keyframe=True, seq=idx + 1))

            buf = RecvBuffer()
            got_count = 0
            deadline = time.monotonic() + 2.0
            while got_count < 6 and time.monotonic() < deadline:
                chunk = s2.recv(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                while buf.pop() is not None:
                    got_count += 1
            self.assertGreaterEqual(got_count, 6)
            # 稳态路径零每帧 gettimeout/settimeout，仅启动时配置一次 settimeout
            self.assertEqual(cs1.get_calls, 0)
            self.assertEqual(cs1.set_calls, 1)

            # 阻塞发送线程并灌满有界控制队列（容量 8），第 9 条必须抛出 OSError 并淘汰卡死客户端
            cs1.block_evt = threading.Event()
            info.enqueue_frame(pack_video(b"hold", keyframe=True, seq=99))
            self.assertTrue(cs1.entered_evt.wait(timeout=1.0))
            for idx in range(8):
                info.send_ctrl(cs1, {"action": Act.PONG.value, "t": 100 + idx})  # type: ignore[arg-type]
            with self.assertRaises(OSError):
                info.send_ctrl(cs1, {"action": Act.PONG.value, "t": 999})  # type: ignore[arg-type]
            cs1.block_evt.set()
            th.join(timeout=2.0)
        finally:
            if cs1.block_evt is not None:
                cs1.block_evt.set()
            info.stop_sender()
        self.assertFalse(th.is_alive())
        self.assertEqual(dropped, ["控制消息写入失败"])


if __name__ == "__main__":
    unittest.main()
