# -*- coding: utf-8 -*-
"""ViewerController 频道去重、布局预设、防重叠定位与去抖落盘测试。"""

import copy
import os
import tempfile
import unittest

from cooppeek.core.config import load_config
from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.viewer.controller import (
    ALPHA_MAX,
    ALPHA_MIN,
    ViewerController,
    compute_panel_geometry,
    fit_display_width,
)


class TestViewerController(unittest.TestCase):
    def _make_controller(self) -> tuple[ViewerController, str]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg_path = os.path.join(tmp.name, "config.json")
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [{"name": "主房", "addr": "127.0.0.1:5700"}]
        ctrl = ViewerController(cfg, auto_start_channels=False, config_path=cfg_path)
        self.addCleanup(ctrl.shutdown)
        return ctrl, cfg_path

    def test_fit_display_width_and_compute_panel_geometry(self) -> None:
        self.assertEqual(fit_display_width(800, 1200, margin=24), 776)
        self.assertEqual(fit_display_width(1920, 1200), 960)
        x, y, w, h = compute_panel_geometry(
            (0, 0, 1366, 728),
            overlay_rect=(20, 20, 480, 270),
            panel_size=(960, 620),
        )
        self.assertGreaterEqual(w, 320)
        self.assertLessEqual(w, 1366)
        self.assertGreaterEqual(x, 0)
        self.assertGreaterEqual(y, 0)
        self.assertLessEqual(x + w, 1366)
        self.assertLessEqual(y + h, 728)

    def test_add_dedup_switch_and_remove_channel(self) -> None:
        ctrl, cfg_path = self._make_controller()
        with self.assertRaises(ValueError):
            ctrl.add_channel("重复", "127.0.0.1:5700", auto_start=False)

        idx = ctrl.add_channel("二号房", "192.168.1.20:5700", auto_start=False)
        self.assertEqual(idx, 1)
        self.assertEqual(ctrl.active_idx, 1)
        self.assertIsNotNone(ctrl.active_channel)
        assert ctrl.active_channel is not None
        self.assertEqual(ctrl.active_channel.name, "二号房")

        ctrl.step_channel(1)
        self.assertEqual(ctrl.active_idx, 0)
        removed = ctrl.remove_channel(1)
        self.assertIsNotNone(removed)
        self.assertEqual(len(ctrl.channels), 1)
        saved = load_config(cfg_path)
        self.assertEqual(len(saved["viewer"]["channels"]), 1)

    def test_layout_presets_and_debounced_flush_on_shutdown(self) -> None:
        ctrl, cfg_path = self._make_controller()
        res = ctrl.apply_layout_preset("minimap", screen_w=1920)
        self.assertIsNotNone(res)
        assert res is not None
        w, a = res
        self.assertEqual(ctrl.display_width, w)
        self.assertEqual(ctrl.alpha, a)

        self.assertEqual(ctrl.set_alpha(9.9), ALPHA_MAX)
        self.assertEqual(ctrl.set_alpha(0.01), ALPHA_MIN)
        ctrl.set_click_through(False)
        ctrl.set_panel_topmost(False)

        ctrl.shutdown()
        disk = load_config(cfg_path)
        self.assertEqual(disk["viewer"]["display_width"], w)
        self.assertAlmostEqual(disk["viewer"]["alpha"], ALPHA_MIN, places=2)
        self.assertFalse(disk["viewer"]["click_through"])
        self.assertFalse(disk["viewer"]["panel_topmost"])

    def test_post_ui_and_drain(self) -> None:
        ctrl, _ = self._make_controller()
        wakes = 0

        def _wake() -> None:
            nonlocal wakes
            wakes += 1

        ctrl.on_ui_wake = _wake
        ran: list[int] = []
        ctrl.post_ui(lambda: ran.append(42))
        self.assertEqual(wakes, 1)
        self.assertEqual(ctrl.drain_ui_queue(), 1)
        self.assertEqual(ran, [42])


if __name__ == "__main__":
    unittest.main()
