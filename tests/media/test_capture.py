# -*- coding: utf-8 -*-
"""测试 cooppeek.media.capture：尺寸、静止判定、几何漂移与区域夹紧。"""

from __future__ import annotations

import unittest
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np

from cooppeek.media import capture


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
