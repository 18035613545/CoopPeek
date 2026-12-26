# -*- coding: utf-8 -*-
"""测试 cooppeek.media.share：按需共享暂停/恢复、反馈 ABR 与发送超时还原。"""

from __future__ import annotations

import threading
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from cooppeek.core.constants import MSG_VIDEO
from cooppeek.media import pipeline, share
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

    def test_run_passes_dead_handle_guard_and_idle_warn_to_capture_source(self) -> None:
        sock = _FakeSock()
        cfg = {"host": {"fps": 30, "capture": {"backend": "dxgi", "monitor": 1}}}
        sess = ScreenShareSession(sock, threading.Lock(), cfg, "peer-dxgi")
        fake_src = MagicMock()
        fake_src.working.return_value = False
        with patch.object(share, "CaptureSource", return_value=fake_src) as ctor:
            sess._run()
        ctor.assert_called_once()
        _, kwargs = ctor.call_args
        self.assertEqual(kwargs["none_rebuild_s"], 5.0)
        self.assertTrue(kwargs["none_rebuild_requires_dead"])
        self.assertEqual(kwargs["none_warn_s"], 30.0)
        self.assertIsNone(kwargs["capture"])
        self.assertTrue(kwargs["owned"])

    def test_static_dxgi_healthy_skips_rebuild_and_dead_rebuilds_after_5s(self) -> None:
        sock = _FakeSock()
        cfg = {"host": {"fps": 30, "capture": {"backend": "dxgi", "monitor": 1}}}

        # 健康静止画面：working=True 且连续返回 None 超过 30 秒，不触发重建与 0.5s 错误休眠
        healthy_cap = MagicMock()
        healthy_cap.working = True
        healthy_cap.consecutive_errors = 0
        healthy_steps = [0.0, 2.5, 5.5, 10.0, 31.0]
        healthy_clock = [0.0]
        healthy_grabs = 0
        healthy_sleeps: list[float] = []

        sess_healthy = ScreenShareSession(sock, threading.Lock(), cfg, "peer-healthy")

        def _healthy_grab() -> None:
            nonlocal healthy_grabs
            healthy_clock[0] = healthy_steps[healthy_grabs]
            healthy_grabs += 1
            if healthy_grabs >= len(healthy_steps):
                sess_healthy.signal_stop()
            return None

        healthy_cap.grab.side_effect = _healthy_grab
        with (
            patch.object(pipeline, "CaptureManager", return_value=healthy_cap) as cm_healthy,
            patch.object(pipeline.time, "monotonic", side_effect=lambda: healthy_clock[0]),
            patch.object(pipeline.time, "sleep", side_effect=healthy_sleeps.append),
        ):
            sess_healthy._run()

        self.assertEqual(cm_healthy.call_count, 1)
        self.assertEqual(healthy_grabs, len(healthy_steps))
        self.assertNotIn(0.5, healthy_sleeps)

        # 后端失效：working=False 且连续返回 None 满 5.0 秒，触发一次重建与 0.5s 错误休眠
        dead_cap = MagicMock()
        dead_cap.working = True
        dead_cap.consecutive_errors = 0
        rebuilt_cap = MagicMock()
        rebuilt_cap.working = True
        rebuilt_cap.consecutive_errors = 0
        dead_steps = [100.0, 104.9, 105.0]
        dead_clock = [100.0]
        dead_grabs = 0
        dead_sleeps: list[float] = []

        sess_dead = ScreenShareSession(sock, threading.Lock(), cfg, "peer-dead")

        def _dead_grab() -> None:
            nonlocal dead_grabs
            dead_clock[0] = dead_steps[dead_grabs]
            dead_grabs += 1
            dead_cap.working = False
            if dead_grabs >= len(dead_steps):
                sess_dead.signal_stop()
            return None

        dead_cap.grab.side_effect = _dead_grab
        with (
            patch.object(
                pipeline, "CaptureManager", side_effect=[dead_cap, rebuilt_cap]
            ) as cm_dead,
            patch.object(pipeline.time, "monotonic", side_effect=lambda: dead_clock[0]),
            patch.object(pipeline.time, "sleep", side_effect=dead_sleeps.append),
        ):
            sess_dead._run()

        self.assertEqual(cm_dead.call_count, 2)
        dead_cap.close.assert_called_once()
        rebuilt_cap.close.assert_called_once()
        self.assertIn(0.5, dead_sleeps)

    def test_viewer_share_config_isolated_from_host_defaults_and_passes_window_hwnd(self) -> None:
        sock = _FakeSock()
        cfg = {
            "host": {
                "fps": 60,
                "capture": {"backend": "dxgi", "monitor": 2, "window_hwnd": 0},
                "codec": {"encoder": "nvenc", "target_width": 1920, "bitrate_kbps": 6000},
            },
            "viewer": {
                "share": {
                    "source_type": "window",
                    "monitor": 1,
                    "window_hwnd": 4242,
                    "window_title": "Hollow Knight",
                    "backend": "mss",
                    "fps": 30,
                    "target_width": 1280,
                }
            },
        }
        sess = ScreenShareSession(sock, threading.Lock(), cfg, "peer-win")
        self.assertEqual(sess._fps, 30)
        self.assertEqual(sess._target_width, 1280)
        self.assertEqual(sess._backend, "mss")
        self.assertEqual(sess._monitor, 1)
        self.assertEqual(sess._window_hwnd, 4242)
        self.assertEqual(sess._window_title, "Hollow Knight")
        # 宿主机配置原封不动
        self.assertEqual(cfg["host"]["fps"], 60)
        self.assertEqual(cfg["host"]["capture"]["monitor"], 2)

        fake_src = MagicMock()
        fake_src.working.return_value = False
        with patch.object(share, "CaptureSource", return_value=fake_src) as ctor:
            sess._run()
        args, kwargs = ctor.call_args
        self.assertEqual(args[0], "mss")
        self.assertEqual(kwargs["window_hwnd"], 4242)

    def test_tracked_window_minimized_pauses_and_closed_exits_with_actionable_reason(self) -> None:
        sock = _FakeSock()
        share_cfg = {
            "source_type": "window",
            "monitor": 1,
            "window_hwnd": 7777,
            "window_title": "Valorant",
            "backend": "mss",
            "fps": 30,
            "target_width": 1280,
        }
        sess = ScreenShareSession(sock, threading.Lock(), {}, "peer-track", share_config=share_cfg)

        states = iter(
            [
                ("minimized", "目标窗口已最小化，画面暂时冻结"),
                ("closed", "共享窗口已关闭，请重新选择共享源"),
            ]
        )
        observed_statuses: list[str] = []

        fake_src = MagicMock()
        fake_src.working.return_value = True
        fake_src.effective.return_value = "mss"

        def _next_grab() -> None:
            st, msg = next(states)
            fake_src.window_state = st
            fake_src.window_status_message = msg
            if st == "minimized":
                observed_statuses.append(msg)
            return None

        fake_src.grab.side_effect = _next_grab
        fake_src.window_state = "ok"
        fake_src.window_status_message = ""

        with (
            patch.object(share, "CaptureSource", return_value=fake_src),
            patch.object(share.time, "sleep", return_value=None),
        ):
            sess._run()

        self.assertEqual(observed_statuses, ["目标窗口已最小化，画面暂时冻结"])
        self.assertEqual(sess.window_state, "closed")
        self.assertIsNotNone(sess.exit_reason)
        assert sess.exit_reason is not None
        self.assertIn("已关闭", sess.exit_reason)
        self.assertIn("重新选择", sess.exit_reason)

    def test_config_normalization_reuses_pipeline_params_and_still_frames_3600_cap(self) -> None:
        sock = _FakeSock()
        cfg = {
            "host": {
                "fps": 999,
                "jpeg_quality": 120,
                "codec": {
                    "encoder": "h264_nvenc",
                    "target_width": 1280,
                    "bitrate_kbps": 3000,
                    "min_bitrate_kbps": 500,
                    "max_bitrate_kbps": 6000,
                    "keyint": 9999,
                    "preset": "p4",
                },
                "perf": {
                    "still": {
                        "enabled": True,
                        "probe_fps": 5,
                        "still_frames": 9999,
                        "point_thr": 300,
                        "ratio_thr": 1.5,
                    }
                },
            }
        }
        expected = pipeline.PipelineParams.from_config(cfg)
        sess = ScreenShareSession(sock, threading.Lock(), cfg, "peer-norm")
        self.assertEqual(sess._fps, expected.base_fps)
        self.assertEqual(sess._quality, expected.base_quality)
        self.assertEqual(sess._target_width, expected.target_width)
        self.assertEqual(sess._encoder_sel, expected.encoder_sel)
        self.assertEqual(sess._min_bitrate, expected.min_bitrate)
        self.assertEqual(sess._keyint, expected.keyint)
        self.assertEqual(sess._preset, expected.codec_preset)
        self.assertEqual(sess._still_enabled, expected.still_enabled)
        self.assertAlmostEqual(sess._probe_interval, expected.still_probe_interval)
        # still_frames 上限与 PipelineParams 对齐为 3600（不再停留在 600）
        self.assertAlmostEqual(sess._quiet_s, 3600 / 5)
        self.assertAlmostEqual(sess._quiet_s, expected.still_quiet_s)
        self.assertEqual(sess._point_thr, expected.point_thr)
        self.assertAlmostEqual(sess._ratio_thr, expected.ratio_thr)

        # 中间值 1200 亦不被旧 600 上限截断
        cfg_mid = {"host": {"perf": {"still": {"probe_fps": 4, "still_frames": 1200}}}}
        sess_mid = ScreenShareSession(sock, threading.Lock(), cfg_mid, "peer-mid")
        self.assertAlmostEqual(sess_mid._quiet_s, 1200 / 4)

    def test_min_bitrate_capped_at_cfg_bitrate_and_inherits_min_max_swap(self) -> None:
        sock = _FakeSock()
        # min_bitrate_kbps 高于目标码率 bitrate_kbps 时，ABR 下限被目标码率封顶
        cfg_cap = {
            "host": {
                "codec": {
                    "bitrate_kbps": 300,
                    "min_bitrate_kbps": 800,
                    "max_bitrate_kbps": 6000,
                }
            }
        }
        sess_cap = ScreenShareSession(sock, threading.Lock(), cfg_cap, "peer-cap")
        self.assertEqual(sess_cap._cfg_bitrate, 300_000)
        self.assertEqual(sess_cap._min_bitrate, 300_000)

        # max_bitrate_kbps 低于 min_bitrate_kbps 时继承 PipelineParams 的高低互换逻辑
        cfg_swap = {
            "host": {
                "codec": {
                    "bitrate_kbps": 2500,
                    "min_bitrate_kbps": 5000,
                    "max_bitrate_kbps": 1000,
                }
            }
        }
        sess_swap = ScreenShareSession(sock, threading.Lock(), cfg_swap, "peer-swap")
        self.assertEqual(sess_swap._min_bitrate, 1_000_000)

    def test_share_metadata_properties_window_monitor_quality_and_demand(self) -> None:
        sock = _FakeSock()
        sess_win = ScreenShareSession(
            sock,
            threading.Lock(),
            {},
            "meta-win",
            share_config={
                "source_type": "window",
                "window_hwnd": 1001,
                "window_title": "Hollow Knight",
                "target_width": 1280,
                "fps": 60,
            },
        )
        self.assertEqual(sess_win.source_label, "Hollow Knight")
        self.assertEqual(sess_win.quality_label, "720p · 60 FPS")
        self.assertTrue(sess_win.demand_active)
        sess_win.set_demand(False)
        self.assertFalse(sess_win.demand_active)
        sess_win.set_demand(True)
        self.assertTrue(sess_win.demand_active)

        sess_untitled = ScreenShareSession(
            sock,
            threading.Lock(),
            {},
            "meta-untitled",
            share_config={
                "source_type": "window",
                "window_hwnd": 1002,
                "window_title": "   ",
                "target_width": 0,
                "fps": 30,
            },
        )
        self.assertEqual(sess_untitled.source_label, "应用窗口")
        self.assertEqual(sess_untitled.quality_label, "原始分辨率 · 30 FPS")

        sess_mon = ScreenShareSession(
            sock,
            threading.Lock(),
            {},
            "meta-mon",
            share_config={
                "source_type": "monitor",
                "monitor": 2,
                "target_width": 1920,
                "fps": 30,
            },
        )
        self.assertEqual(sess_mon.source_label, "显示器 2")
        self.assertEqual(sess_mon.quality_label, "1080p · 30 FPS")

        sess_all = ScreenShareSession(
            sock,
            threading.Lock(),
            {},
            "meta-all",
            share_config={
                "source_type": "monitor",
                "monitor": 0,
                "target_width": 1600,
                "fps": 15,
            },
        )
        self.assertEqual(sess_all.source_label, "全部屏幕")
        self.assertEqual(sess_all.quality_label, "1600px · 15 FPS")
