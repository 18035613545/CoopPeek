# -*- coding: utf-8 -*-
"""OverlayWindow 与 VideoCanvas 零分配复用缓冲、非对齐宽度像素正确性及 ui-043 限高测试。"""

import copy
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QApplication, QPushButton, QSystemTrayIcon

from cooppeek.core.config import load_config
from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.ui import tokens as T
from cooppeek.ui.dialogs import QuickJoinDialog
from cooppeek.ui.overlay import OverlayWindow
from cooppeek.ui.theme import build_qss
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.viewer.controller import compute_panel_geometry


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


class TestOverlayWindow(unittest.TestCase):
    def test_non_aligned_width_and_non_contiguous_view_pixel_accuracy(self) -> None:
        ov = OverlayWindow("等待")
        self.addCleanup(ov.close)
        # 854*3 = 2562 不是 4 字节对齐，再叠一个带行步长填充的非 C 连续视图
        padded = np.zeros((120, 864, 3), dtype=np.uint8)
        view = padded[:, :854, :]
        self.assertFalse(view.flags.c_contiguous)
        # 左上与右下写入独特 BGR 值：BGR=(10, 120, 240)
        view[0, 0] = (10, 120, 240)
        view[119, 853] = (200, 50, 30)

        self.assertTrue(ov.show_frame(view))
        self.assertTrue(ov.has_frame)
        img1 = ov.canvas.current_image()
        self.assertIsNotNone(img1)
        assert img1 is not None
        self.assertEqual((img1.width(), img1.height()), (854, 120))
        c0 = img1.pixelColor(0, 0)
        self.assertEqual((c0.red(), c0.green(), c0.blue()), (240, 120, 10))
        c1 = img1.pixelColor(853, 119)
        self.assertEqual((c1.red(), c1.green(), c1.blue()), (30, 50, 200))

        # 同尺寸第二帧必须原地复用同一个 QImage 对象（零堆分配抖动）
        self.assertTrue(ov.show_frame(view))
        img2 = ov.canvas.current_image()
        self.assertIs(img1, img2)

    def test_ui043_convergent_total_height_cap_on_extreme_portrait(self) -> None:
        ov = OverlayWindow("竖屏测试")
        self.addCleanup(ov.close)
        ov.set_display_width(480)
        # 模拟 1280x720 屏幕：float_max_height = 720 - 80 = 640
        fake_geo = QRect(0, 0, 1280, 720)
        portrait = np.zeros((2000, 100, 3), dtype=np.uint8)
        with patch.object(ov, "_screen_geometry", return_value=fake_geo):
            self.assertTrue(ov.show_frame(portrait))
            self.assertLessEqual(ov.height(), ov.float_max_height())

    def test_show_text_invalidates_position_cache_and_clears_frame(self) -> None:
        ov = OverlayWindow("初始")
        self.addCleanup(ov.close)
        frame = np.zeros((90, 160, 3), dtype=np.uint8)
        self.assertTrue(ov.show_frame(frame))
        self.assertIsNotNone(ov._last_pos_size)
        ov.show_text("已断开")
        self.assertFalse(ov.has_frame)
        self.assertIsNone(ov._last_pos_size)
        self.assertIsNone(ov.canvas.current_image())

    def test_click_through_preserves_window_position(self) -> None:
        ov = OverlayWindow("穿透测试")
        ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(ov.close)
        ov.move(QPoint(220, 140))
        ov.show()
        pos_before = ov.pos()
        ov.set_click_through(True)
        self.assertTrue(ov.click_through())
        self.assertEqual(ov.pos(), pos_before)

    def test_quick_buttons_meet_min_target_size_and_fit_narrow_overlay(self) -> None:
        ov = OverlayWindow(
            "目标尺寸测试",
            on_toggle_panel=lambda: None,
            on_next_source=lambda: None,
            on_toggle_click_through=lambda: None,
        )
        ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        ov.setStyleSheet(build_qss())
        self.addCleanup(ov.close)

        self.assertGreaterEqual(ov.hud_bar.height(), 32)
        qb_lay = ov._quick_box.layout()
        self.assertIsNotNone(qb_lay)
        assert qb_lay is not None
        self.assertGreaterEqual(qb_lay.spacing(), 6)

        # 窄悬浮窗（160px 最小宽度）悬停展示快捷按钮时不得裁剪或水平重叠
        ov.set_display_width(160)
        ov.show_frame(np.zeros((90, 160, 3), dtype=np.uint8))
        ov.update_status("很长的状态栏文本 · 60fps · 16ms P95:24", "H.264")
        ov._quick_box.setVisible(True)
        ov._sync_hud_compact_visibility()
        ov.show()
        QApplication.processEvents()

        btns = ov._quick_box.findChildren(QPushButton)
        self.assertEqual(len(btns), 3)
        prev_right = -1
        for btn in btns:
            self.assertGreaterEqual(btn.minimumWidth(), T.MIN_TARGET_SIZE)
            self.assertGreaterEqual(btn.minimumHeight(), T.MIN_TARGET_SIZE)
            self.assertGreaterEqual(btn.width(), T.MIN_TARGET_SIZE)
            self.assertGreaterEqual(btn.height(), T.MIN_TARGET_SIZE)
            geo = btn.geometry()
            self.assertGreater(geo.left(), prev_right, "窄悬浮窗下快捷按钮水平重叠: %r" % (geo,))
            self.assertLessEqual(geo.bottom() + 1, ov._quick_box.height())
            prev_right = geo.right()
        self.assertLessEqual(ov._quick_box.geometry().right() + 1, ov.hud_bar.width())


class _FakeScreen:
    def __init__(self, rect: QRect) -> None:
        self._rect = rect

    def availableGeometry(self) -> QRect:
        return self._rect


class TestViewerAppOverlayVisibility(unittest.TestCase):
    def _make_viewer_app(
        self,
        *,
        addr_override: str | None = None,
    ) -> ViewerApp:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg_path = os.path.join(tmp.name, "config.json")
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            vapp = ViewerApp(
                cfg,
                addr_override=addr_override,
                auto_start_channels=False,
                enable_hotkeys=False,
            )
        vapp.controller._config_path = cfg_path
        vapp.controller._saver._path = cfg_path
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)
        return vapp

    def test_first_run_empty_state_hides_overlay_and_centers_panel(self) -> None:
        vapp = self._make_viewer_app()
        fake_geo = QRect(0, 0, 1280, 720)
        fake_screen = _FakeScreen(fake_geo)
        with (
            patch("cooppeek.ui.viewer_app.QGuiApplication.primaryScreen", return_value=fake_screen),
            patch(
                "cooppeek.ui.viewer_app.compute_panel_geometry",
                wraps=compute_panel_geometry,
            ) as mock_geom,
            patch.object(vapp.overlay, "_screen_geometry", return_value=fake_geo),
            patch.object(
                vapp.overlay, "position_top_right", wraps=vapp.overlay.position_top_right
            ) as mock_pos,
        ):
            vapp._refresh_all_views()
            vapp._sync_overlay_visibility()
            vapp.panel.show()
            QApplication.processEvents()
            vapp._position_windows()
            QApplication.processEvents()

            self.assertFalse(vapp.overlay.isVisible())
            self.assertEqual(mock_pos.call_count, 0)
            self.assertEqual(vapp.panel._stage_stack.currentIndex(), 0)
            self.assertEqual(mock_geom.call_count, 1)
            # 悬浮窗隐藏时，传给 compute_panel_geometry 的 overlay_rect 应为 None（居中摆放）
            self.assertIsNone(mock_geom.call_args.args[1])

    def test_overlay_shows_on_channel_add_and_hides_on_last_channel_remove(self) -> None:
        vapp = self._make_viewer_app()
        fake_geo = QRect(0, 0, 1280, 720)
        with patch.object(vapp.overlay, "_screen_geometry", return_value=fake_geo):
            vapp.panel.show()
            vapp._refresh_all_views()
            vapp._sync_overlay_visibility()
            QApplication.processEvents()
            self.assertFalse(vapp.overlay.isVisible())
            self.assertEqual(vapp.panel._stage_stack.currentIndex(), 0)

            # 添加首个频道后悬浮窗显示并定位到右上角，控制台切到活跃频道页
            fake_dlg = MagicMock()
            fake_dlg.exec.return_value = QuickJoinDialog.DialogCode.Accepted
            fake_dlg.result_channel = ("开黑房", "10.0.0.8:5700")
            fake_dlg.result_cert_fp = ""
            fake_dlg_cls = MagicMock(return_value=fake_dlg)
            fake_dlg_cls.DialogCode = QuickJoinDialog.DialogCode
            orig_add = vapp.controller.add_channel
            with (
                patch("cooppeek.ui.viewer_app.QuickJoinDialog", fake_dlg_cls),
                patch.object(
                    vapp.controller,
                    "add_channel",
                    side_effect=lambda name, addr, cert_fp="": orig_add(
                        name, addr, cert_fp=cert_fp, auto_start=False
                    ),
                ),
                patch.object(
                    vapp.overlay, "position_top_right", wraps=vapp.overlay.position_top_right
                ) as mock_pos,
            ):
                vapp._on_add_channel()
                QApplication.processEvents()
                self.assertTrue(vapp.overlay.isVisible())
                self.assertEqual(mock_pos.call_count, 1)
                self.assertEqual(vapp.panel._stage_stack.currentIndex(), 1)

            # 移除最后一个频道后悬浮窗自动隐藏，控制台回到空态引导页
            vapp._on_remove_channel(0)
            QApplication.processEvents()
            self.assertFalse(vapp.overlay.isVisible())
            self.assertEqual(vapp.panel._stage_stack.currentIndex(), 0)

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                QApplication.processEvents()
                if not vapp._in_flight_actions:
                    break
                time.sleep(0.005)
            self.assertEqual(vapp._in_flight_actions, set())
            disk_cfg = load_config(vapp.controller._config_path)
            self.assertEqual(disk_cfg["viewer"]["channels"], [])
            self.assertEqual(disk_cfg["viewer"]["server_addr"], "")

    def test_addr_override_shows_overlay_on_startup(self) -> None:
        vapp = self._make_viewer_app(addr_override="127.0.0.1:5799")
        fake_geo = QRect(0, 0, 1920, 1080)
        with patch.object(vapp.overlay, "_screen_geometry", return_value=fake_geo):
            vapp._refresh_all_views()
            vapp._sync_overlay_visibility()
            QApplication.processEvents()
            self.assertTrue(vapp.overlay.isVisible())


if __name__ == "__main__":
    unittest.main()
