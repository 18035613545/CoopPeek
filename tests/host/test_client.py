# -*- coding: utf-8 -*-
"""ClientInfo 队列丢帧自愈、上行限速令牌桶与控制帧节流测试。"""

import socket
import threading
import time
import unittest

from cooppeek.core.constants import MSG_CTRL, MSG_VIDEO
from cooppeek.host.client import ClientInfo, client_sender_loop
from cooppeek.protocol.framing import RecvBuffer, pack_msg, pack_video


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

    def test_sender_loop_delivers_ctrl_and_video(self) -> None:
        s1, s2 = self._make_pair()
        info = ClientInfo(("127.0.0.1", 10004))
        dropped: list[str] = []

        class _StubRuntime:
            stop_event = threading.Event()

            def drop_client(self, _s: socket.socket, _i: ClientInfo, reason: str) -> bool:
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


if __name__ == "__main__":
    unittest.main()
