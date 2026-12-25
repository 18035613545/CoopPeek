# -*- coding: utf-8 -*-
"""测试 cooppeek.media.capture：尺寸、静止判定、几何漂移与区域夹紧。"""

from __future__ import annotations

import unittest
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np

from cooppeek.media import capture
from cooppeek.media.windows import WindowBoundsResult


class CaptureHelperTests(unittest.TestCase):
    def test_calc_output_size_even_and_minimum(self) -> None:
        self.assertEqual(capture.calc_output_size(1920, 1080, 1.0, 854), (854, 480))
        self.assertEqual(capture.calc_output_size(1920, 1080, 1.0, 1), (2, 2))
        self.assertEqual(capture.calc_output_size(101, 51, 0.5, 0), (50, 26))

    def test_motion_and_still_gate(self) -> None:
        a = np.zeros((64, 64, 3), dtype=np.uint8)
        b = np.zeros((64, 64, 3), dtype=np.uint8)
        changed, ref = capture.motion_changed(None, a)
        self.assertTrue(changed)
        changed2, ref2 = capture.motion_changed(ref, b)
        self.assertFalse(changed2)
        self.assertIs(ref2, ref)
        b[:10, :10] = 255
        changed3, _ = capture.motion_changed(ref2, b, point_thr=10, ratio_thr=0.005)
        self.assertTrue(changed3)

        in_still, since = capture.still_gate_update(False, None, False, 1.0, 0.6)
        self.assertFalse(in_still)
        self.assertEqual(since, 1.0)
        in_still, since = capture.still_gate_update(in_still, since, False, 1.7, 0.6)
        self.assertTrue(in_still)
        in_still, since = capture.still_gate_update(in_still, since, True, 2.0, 0.6)
        self.assertFalse(in_still)
        self.assertIsNone(since)

    def test_encode_bgr_caps_resolution(self) -> None:
        img = np.full((720, 1280, 3), 120, dtype=np.uint8)
        jpg, ms = capture.encode_bgr(img, scale=1.0, quality=75, target_width=640)
        self.assertGreater(len(jpg), 100)
        self.assertGreaterEqual(ms, 0.0)
        import cv2

        decoded = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
        self.assertIsNotNone(decoded)
        assert decoded is not None
        self.assertEqual((decoded.shape[1], decoded.shape[0]), (640, 360))

    def test_geometry_changed(self) -> None:
        m1 = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]
        m2 = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]
        m3 = [{"left": 0, "top": 0, "width": 1280, "height": 720}]
        self.assertFalse(capture.geometry_changed(m1, m2))
        self.assertTrue(capture.geometry_changed(m1, m3))
        self.assertFalse(capture.geometry_changed(None, m1))


class CaptureManagerTests(unittest.TestCase):
    def _make_stub_manager(
        self,
        *,
        monitor: int = 1,
        region: dict[str, int] | None = None,
    ) -> capture.CaptureManager:
        mgr = capture.CaptureManager.__new__(capture.CaptureManager)
        mgr.backend = "dxgi"
        mgr.monitor = monitor
        mgr.region = region
        mgr._mss = MagicMock()
        mgr._camera = None
        mgr._effective = "mss"
        mgr._errors = 0
        mgr._geometry = None
        return mgr

    def test_dxgi_region_relative_and_missing_monitor_fallback(self) -> None:
        mgr = self._make_stub_manager(
            monitor=2,
            region={"left": -1820, "top": 100, "width": 800, "height": 600},
        )
        with patch.object(mgr, "_monitor_rect", return_value=(-1920, 0, 1920, 1080)):
            reg, oob = mgr._dxgi_region()
            self.assertFalse(oob)
            self.assertEqual(reg, (100, 100, 900, 700))

        with patch.object(mgr, "_monitor_rect", return_value=None):
            reg2, oob2 = mgr._dxgi_region()
            self.assertTrue(oob2)
            self.assertIsNone(reg2)

    def test_fit_region_to_desktop_clamp_and_offscreen(self) -> None:
        mgr = self._make_stub_manager()
        desktop = [{"left": 0, "top": 0, "width": 1280, "height": 720}]
        with patch.object(capture, "probe_geometry", return_value=desktop):
            clamped = mgr._fit_region_to_desktop(
                {"left": 1000, "top": 500, "width": 600, "height": 400}
            )
            self.assertEqual(clamped, {"left": 1000, "top": 500, "width": 280, "height": 220})
            offscreen = mgr._fit_region_to_desktop(
                {"left": 2000, "top": 2000, "width": 300, "height": 200}
            )
            self.assertEqual(offscreen, {"left": 0, "top": 0, "width": 1280, "height": 720})

    def test_refresh_geometry_invalidates_mss_monitors(self) -> None:
        mgr = self._make_stub_manager()
        fake_mss: Any = MagicMock()
        fake_mss._monitors = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]
        mgr._mss = fake_mss
        mgr._geometry = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]
        new_geom = [{"left": 0, "top": 0, "width": 1280, "height": 720}]
        with patch.object(capture, "probe_geometry", return_value=new_geom):
            self.assertTrue(mgr._refresh_geometry())
            self.assertIsNone(fake_mss._monitors)

    def test_grab_propagates_error_and_tracks_consecutive_errors(self) -> None:
        mgr = self._make_stub_manager()
        with patch.object(mgr, "_grab_once", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                mgr.grab()
            self.assertEqual(mgr.consecutive_errors, 1)
        frame = np.zeros((16, 16, 3), dtype=np.uint8)
        with patch.object(mgr, "_grab_once", return_value=frame):
            out = mgr.grab()
            self.assertIs(out, frame)
            self.assertEqual(mgr.consecutive_errors, 0)

    def _make_window_manager(
        self,
        *,
        hwnd: int = 1234,
        bounds_fn: Any,
        poll_interval_s: float = 0.25,
        effective: str = "mss",
    ) -> capture.CaptureManager:
        mgr = self._make_stub_manager(monitor=1, region=None)
        mgr.window_hwnd = hwnd
        mgr._effective = effective
        mgr._window_poll_interval_s = poll_interval_s
        mgr._window_bounds_fn = bounds_fn
        mgr._window_last_poll = 0.0
        mgr._window_rect = None
        mgr._window_state = "ok"
        mgr._window_status_message = ""
        mgr._window_warned_state = ""
        return mgr

    def test_window_tracking_polls_throttled_and_updates_bounds_on_move_and_resize(self) -> None:
        rects = [
            WindowBoundsResult("ok", {"left": 100, "top": 100, "width": 800, "height": 600}),
            WindowBoundsResult("ok", {"left": 250, "top": 120, "width": 1024, "height": 576}),
        ]
        calls = 0

        def _bounds(_hwnd: int) -> WindowBoundsResult:
            nonlocal calls
            res = rects[min(calls, len(rects) - 1)]
            calls += 1
            return res

        mgr = self._make_window_manager(bounds_fn=_bounds, poll_interval_s=0.25)
        grabbed_regions: list[dict[str, int]] = []

        def _fake_mss_grab(mon: dict[str, int]) -> np.ndarray[Any, Any]:
            grabbed_regions.append(dict(mon))
            return np.zeros((mon["height"], mon["width"], 4), dtype=np.uint8)

        mgr._mss.grab.side_effect = _fake_mss_grab
        desktop = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]

        clock = [10.0]
        with (
            patch.object(capture, "probe_geometry", return_value=desktop),
            patch.object(capture.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            # 第 1 次抓取：立即查询窗口矩形
            f1 = mgr._grab_once()
            self.assertIsNotNone(f1)
            assert f1 is not None
            self.assertEqual((f1.shape[1], f1.shape[0]), (800, 600))
            self.assertEqual(calls, 1)

            # 0.1s 内再次抓取：走节流缓存，不重复调用 Win32 查询
            clock[0] = 10.1
            f2 = mgr._grab_once()
            self.assertIsNotNone(f2)
            self.assertEqual(calls, 1)

            # 超过 0.25s 后：重新查询并跟随移动与缩放后的新尺寸
            clock[0] = 10.3
            f3 = mgr._grab_once()
            self.assertIsNotNone(f3)
            assert f3 is not None
            self.assertEqual((f3.shape[1], f3.shape[0]), (1024, 576))
            self.assertEqual(calls, 2)
            self.assertEqual(
                grabbed_regions[-1], {"left": 250, "top": 120, "width": 1024, "height": 576}
            )

    def test_window_tracking_dxgi_falls_back_to_mss_when_moved_off_monitor(self) -> None:
        # 窗口移到副屏 (left=2000)，超出主屏 DXGI (0..1920) 范围，应平滑回退 mss 抓取
        mgr = self._make_window_manager(
            bounds_fn=lambda _h: WindowBoundsResult(
                "ok", {"left": 2000, "top": 100, "width": 640, "height": 360}
            ),
            effective="dxgi",
        )
        mgr._camera = MagicMock()
        mgr._mss.grab.return_value = np.zeros((360, 640, 4), dtype=np.uint8)
        desktop = [
            {"left": 0, "top": 0, "width": 3840, "height": 1080},
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
            {"left": 1920, "top": 0, "width": 1920, "height": 1080},
        ]
        with (
            patch.object(capture, "probe_geometry", return_value=desktop),
            patch.object(mgr, "_monitor_rect", return_value=(0, 0, 1920, 1080)),
        ):
            frame = mgr._grab_once()
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual((frame.shape[1], frame.shape[0]), (640, 360))
        mgr._camera.grab.assert_not_called()
        mgr._mss.grab.assert_called_once()

    def test_window_tracking_minimized_offscreen_and_closed_do_not_leak_desktop(self) -> None:
        desktop = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]
        # 1. 最小化：返回 None 且不抓整桌
        mgr_min = self._make_window_manager(
            bounds_fn=lambda _h: WindowBoundsResult("minimized", None),
        )
        with patch.object(capture, "probe_geometry", return_value=desktop):
            self.assertIsNone(mgr_min._grab_once())
        self.assertEqual(mgr_min.window_state, "minimized")
        self.assertIn("最小化", mgr_min.window_status_message)
        mgr_min._mss.grab.assert_not_called()

        # 2. 完全移出虚拟桌面：返回 None 且绝不回退抓整桌（防止隐私泄露）
        mgr_off = self._make_window_manager(
            bounds_fn=lambda _h: WindowBoundsResult(
                "ok", {"left": 5000, "top": 5000, "width": 800, "height": 600}
            ),
        )
        with patch.object(capture, "probe_geometry", return_value=desktop):
            self.assertIsNone(mgr_off._grab_once())
        self.assertEqual(mgr_off.window_state, "offscreen")
        self.assertIn("移出屏幕", mgr_off.window_status_message)
        mgr_off._mss.grab.assert_not_called()

        # 3. 窗口已关闭：返回 None 并标记 closed
        mgr_closed = self._make_window_manager(
            bounds_fn=lambda _h: WindowBoundsResult("closed", None),
        )
        with patch.object(capture, "probe_geometry", return_value=desktop):
            self.assertIsNone(mgr_closed._grab_once())
        self.assertEqual(mgr_closed.window_state, "closed")
        self.assertIn("关闭", mgr_closed.window_status_message)
        mgr_closed._mss.grab.assert_not_called()
