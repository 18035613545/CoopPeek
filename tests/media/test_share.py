# -*- coding: utf-8 -*-
"""测试 cooppeek.media.share：按需共享暂停/恢复、反馈 ABR 与发送超时还原。"""

from __future__ import annotations

import threading
import unittest
from unittest.mock import MagicMock

import numpy as np

from cooppeek.core.constants import MSG_VIDEO
from cooppeek.media.share import ScreenShareSession
from cooppeek.protocol.framing import RecvBuffer, parse_video
from cooppeek.protocol.messages import QualityFeedback


class _FakeSock:
    def __init__(self, initial_timeout: float | None = None) -> None:
        self._timeout = initial_timeout
        self.sent: list[bytes] = []
        self.timeouts_seen: list[float | None] = []

    def gettimeout(self) -> float | None:
        return self._timeout

    def settimeout(self, t: float | None) -> None:
        self._timeout = t
        self.timeouts_seen.append(t)

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)


class ShareSessionTests(unittest.TestCase):
    def test_send_msg_restores_socket_timeout(self) -> None:
        sock = _FakeSock(initial_timeout=None)
        sess = ScreenShareSession(sock, threading.Lock(), {}, "test")
        self.assertTrue(sess._send_msg(b"hello"))
        self.assertIsNone(sock.gettimeout())
        self.assertEqual(sock.timeouts_seen, [5.0, None])

    def test_apply_feedback_cooldown_and_restore(self) -> None:
        sock = _FakeSock()
        cfg = {"host": {"codec": {"bitrate_kbps": 2000, "min_bitrate_kbps": 500}}}
        sess = ScreenShareSession(sock, threading.Lock(), cfg, "room")
        dropped = sess.apply_feedback(QualityFeedback(backlog_ms=900.0))
        self.assertEqual(dropped, 1400)
        # 冷却期内不重复降档
        self.assertIsNone(sess.apply_feedback(QualityFeedback(backlog_ms=950.0)))
        # 30 秒后无卡顿回升一档
        restored = sess._maybe_restore_bitrate(now=sess._fb_stuck_at + 35.0)
        self.assertEqual(restored, 1820)

    def test_encode_send_always_packs_v3_seq(self) -> None:
        sock = _FakeSock()
        cfg = {"host": {"codec": {"encoder": "x264", "bitrate_kbps": 600, "target_width": 160}}}
        sess = ScreenShareSession(sock, threading.Lock(), cfg, "peer1")
        self.addCleanup(sess._close_resources)
        frame = np.full((96, 160, 3), 50, dtype=np.uint8)
        out = sess._encode_send(frame, 100_000, force_key=True)
        self.assertIsNotNone(out)
        self.assertEqual(len(sock.sent), 1)
        buf = RecvBuffer()
        buf.extend(sock.sent[0])
        item = buf.pop()
        self.assertIsNotNone(item)
        assert item is not None
        kind, payload, _ = item
        self.assertEqual(len(buf), 0)
        if kind == MSG_VIDEO:
            pkt = parse_video(payload)
            self.assertEqual(pkt.seq, 1)
            self.assertTrue(pkt.is_keyframe)

    def test_demand_pause_and_resume(self) -> None:
        sock = _FakeSock()
        fake_cap = MagicMock()
        fake_cap.working = True
        fake_cap.consecutive_errors = 0
        fake_cap.grab.return_value = np.zeros((64, 64, 3), dtype=np.uint8)
        cfg = {"host": {"fps": 60, "codec": {"encoder": "jpeg"}}}
        sess = ScreenShareSession(sock, threading.Lock(), cfg, "p", capture=fake_cap)
        sess.set_demand(False)
        sess.start()
        try:
            threading.Event().wait(0.06)
            self.assertEqual(fake_cap.grab.call_count, 0)
            sess.set_demand(True)
            threading.Event().wait(0.08)
            self.assertGreater(fake_cap.grab.call_count, 0)
        finally:
            sess.stop()

    def test_send_fn_callback_bypasses_socket_timeout_toggling_and_handles_close(self) -> None:
        sock = _FakeSock(initial_timeout=None)
        queued: list[bytes] = []
        sess = ScreenShareSession(
            sock, None, {}, "cb", send_fn=lambda data: queued.append(data) or True
        )
        self.assertTrue(sess._send_msg(b"frame-1"))
        self.assertEqual(queued, [b"frame-1"])
        self.assertEqual(sock.timeouts_seen, [])
        self.assertEqual(sock.sent, [])

        closed_sess = ScreenShareSession(sock, None, {}, "cb-closed", send_fn=lambda _data: False)
        self.assertFalse(closed_sess._send_msg(b"frame-2"))
        self.assertTrue(closed_sess._stop.is_set())
        self.assertIsNotNone(closed_sess.exit_reason)
