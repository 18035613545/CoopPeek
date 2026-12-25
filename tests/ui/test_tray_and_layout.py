# -*- coding: utf-8 -*-
"""系统托盘恢复、热键冲突常驻提示、float_rect 坐标契约与多分辨率零重叠布局测试。"""

from __future__ import annotations

import copy
import unittest
from unittest.mock import patch

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.ui import tokens as T
from cooppeek.ui.overlay import OverlayWindow
from cooppeek.ui.theme import apply_theme
from cooppeek.ui.viewer_app import ViewerApp, find_app_icon, load_app_icon
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.viewer.controller import compute_panel_geometry


def setUpModule() -> None:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    apply_theme(app)


class _FakeScreen:
    def __init__(self, rect: QRect) -> None:
        self._rect = rect

    def availableGeometry(self) -> QRect:
        return self._rect


class TestTrayRecoveryAndPanelLayout(unittest.TestCase):
    def _make_app(
        self,
        *,
        tray_available: bool,
        display_width: int = 480,
        click_through: bool = True,
    ) -> ViewerApp:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [{"name": "主房", "addr": "127.0.0.1:5700"}]
        cfg["viewer"]["display_width"] = display_width
        cfg["viewer"]["click_through"] = click_through
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=tray_available):
            vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)
        return vapp

    def test_app_icon_loads_asset_and_falls_back_when_missing(self) -> None:
        icon_path = find_app_icon()
        self.assertIsNotNone(icon_path)
        icon = load_app_icon()
        self.assertFalse(icon.isNull())

        with patch("cooppeek.ui.viewer_app.find_app_icon", return_value=None):
            fallback = load_app_icon()
            self.assertFalse(fallback.isNull())

    def test_hide_and_close_to_tray_with_one_time_notice_and_restore(self) -> None:
        vapp = self._make_app(tray_available=True)
        self.assertIsNotNone(vapp._tray)
        self.assertIsNotNone(vapp._tray_menu)
        assert vapp._tray is not None

        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            vapp.overlay.show()
            vapp.panel.show()
            QApplication.processEvents()

            with patch.object(vapp._tray, "showMessage") as mock_msg:
                # 1. 点击关闭按钮拦截并隐藏到托盘，悬浮窗保持可见，弹出一次性提示
                vapp.panel.close()
                QApplication.processEvents()
                self.assertFalse(vapp.panel.isVisible())
                self.assertTrue(vapp.overlay.isVisible())
                self.assertEqual(mock_msg.call_count, 1)

                # 2. 单击托盘图标恢复控制面板
                vapp._on_tray_activated(QSystemTrayIcon.ActivationReason.Trigger)
                QApplication.processEvents()
                self.assertTrue(vapp.panel.isVisible())

                # 3. 通过隐藏按钮再次隐藏到托盘，不再重复弹气泡提示
                vapp.toggle_panel()
                QApplication.processEvents()
                self.assertFalse(vapp.panel.isVisible())
                self.assertTrue(vapp.overlay.isVisible())
                self.assertEqual(mock_msg.call_count, 1)

                # 4. 双击托盘图标再次恢复控制面板
                vapp._on_tray_activated(QSystemTrayIcon.ActivationReason.DoubleClick)
                QApplication.processEvents()
                self.assertTrue(vapp.panel.isVisible())

    def test_tray_menu_actions_toggle_panel_click_through_reset_and_quit(self) -> None:
        vapp = self._make_app(tray_available=True, click_through=True)
        assert vapp._tray is not None
        assert vapp._act_toggle_panel is not None
        assert vapp._act_click_through is not None
        assert vapp._act_reset_overlay is not None
        assert vapp._act_quit is not None

        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            vapp.overlay.show()
            vapp.panel.show()
            vapp._sync_tray_menu()
            QApplication.processEvents()

            # 1. 显隐控制面板菜单项
            self.assertEqual(vapp._act_toggle_panel.text(), "隐藏控制面板")
            with patch.object(vapp._tray, "showMessage"):
                vapp._act_toggle_panel.trigger()
            QApplication.processEvents()
            self.assertFalse(vapp.panel.isVisible())
            self.assertEqual(vapp._act_toggle_panel.text(), "显示控制面板")

            vapp._act_toggle_panel.trigger()
            QApplication.processEvents()
            self.assertTrue(vapp.panel.isVisible())
            self.assertEqual(vapp._act_toggle_panel.text(), "隐藏控制面板")

            # 2. 切换鼠标穿透菜单项
            self.assertTrue(vapp.controller.click_through)
            self.assertTrue(vapp._act_click_through.isChecked())
            vapp._act_click_through.trigger()
            QApplication.processEvents()
            self.assertFalse(vapp.controller.click_through)
            self.assertFalse(vapp.overlay.click_through())
            self.assertFalse(vapp._act_click_through.isChecked())

            # 3. 重置悬浮窗位置菜单项
            fake_geo = QRect(0, 0, 1280, 720)
            with patch.object(vapp.overlay, "_screen_geometry", return_value=fake_geo):
                vapp.overlay.nudge_position(-48, 48)
                self.assertTrue(vapp.overlay._user_moved)
                vapp._act_reset_overlay.trigger()
                QApplication.processEvents()
                self.assertFalse(vapp.overlay._user_moved)

            # 4. 退出菜单项干净关闭应用
            app = QApplication.instance()
            assert app is not None
            with patch.object(app, "quit") as mock_quit:
                vapp._act_quit.trigger()
                QApplication.processEvents()
                self.assertTrue(vapp._shutting_down)
                self.assertFalse(vapp.overlay.isVisible())
                self.assertFalse(vapp.panel.isVisible())
                mock_quit.assert_called_once()

    def test_no_tray_fallback_minimizes_on_toggle_and_exits_on_close(self) -> None:
        vapp = self._make_app(tray_available=False)
        self.assertIsNone(vapp._tray)

        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            vapp.overlay.show()
            vapp.panel.show()
            QApplication.processEvents()

            # 无系统托盘时 toggle_panel 最小化而非隐藏，避免锁死用户
            vapp.toggle_panel()
            QApplication.processEvents()
            self.assertTrue(vapp.panel.isMinimized())

            # 再次调用可恢复
            vapp.toggle_panel()
            QApplication.processEvents()
            self.assertFalse(vapp.panel.isMinimized())
            self.assertTrue(vapp.panel.isVisible())

            # 关闭面板时干净退出应用
            app = QApplication.instance()
            assert app is not None
            with patch.object(app, "quit") as mock_quit:
                vapp.panel.close()
                QApplication.processEvents()
                self.assertTrue(vapp._shutting_down)
                self.assertFalse(vapp.overlay.isVisible())
                mock_quit.assert_called_once()

    def test_persistent_hotkey_conflict_banner_survives_status_updates(self) -> None:
        vapp = self._make_app(tray_available=True)
        vapp.panel.show()
        QApplication.processEvents()

        vapp._on_hotkeys_ready({"Ctrl+Alt+←"}, ["Ctrl+Alt+P", "Ctrl+Alt+X"])
        vapp.controller.drain_ui_queue()
        QApplication.processEvents()

        self.assertTrue(vapp.panel.hotkey_banner.isVisible())
        self.assertEqual(vapp.panel.hotkey_banner.failed_hotkeys(), ["Ctrl+Alt+P", "Ctrl+Alt+X"])
        banner_msg = vapp.panel.hotkey_banner.message_text()
        self.assertIn("Ctrl+Alt+P", banner_msg)
        self.assertIn("Ctrl+Alt+X", banner_msg)
        self.assertIn("托盘", banner_msg)

        # 后续状态栏更新不得清除常驻热键冲突提示
        vapp.panel.set_status("已切换到频道「主房」")
        vapp.panel.set_status("已将悬浮窗重置到屏幕右上角")
        QApplication.processEvents()
        self.assertTrue(vapp.panel.hotkey_banner.isVisible())
        self.assertEqual(vapp.panel.hotkey_banner.message_text(), banner_msg)

    def test_float_rect_returns_xywh_and_vertical_fallback_below_y(self) -> None:
        ov = OverlayWindow("几何测试")
        ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(ov.close)
        ov.setGeometry(QRect(600, 99, 480, 181))
        self.assertEqual(ov.float_rect(), (600, 99, 480, 181))

        # 验证纵向回退 below_y = oy + oh + gap = 99 + 181 + 12 = 292（不重复累加 oy）
        _x, y, _w, _h = compute_panel_geometry(
            (0, 0, 1092, 900),
            ov.float_rect(),
            (940, 500),
            min_panel_w=640,
            min_panel_h=420,
        )
        self.assertEqual(y, 99 + 181 + 12)

    def test_zero_overlap_on_common_scaled_displays(self) -> None:
        cases = (
            (1280, 720, 480),
            (1366, 768, 480),
            (1366, 768, 720),
            (1092, 614, 480),
        )
        for sw, sh, ov_w in cases:
            with self.subTest(screen="%dx%d" % (sw, sh), overlay_w=ov_w):
                vapp = self._make_app(tray_available=True, display_width=ov_w)
                fake_geo = QRect(0, 0, sw, sh)
                fake_screen = _FakeScreen(fake_geo)
                with (
                    patch(
                        "cooppeek.ui.viewer_app.QGuiApplication.primaryScreen",
                        return_value=fake_screen,
                    ),
                    patch.object(vapp.overlay, "_screen_geometry", return_value=fake_geo),
                ):
                    vapp.overlay.show()
                    vapp.panel.show()
                    QApplication.processEvents()
                    vapp._position_windows()
                    QApplication.processEvents()

                    ov_geo = vapp.overlay.geometry()
                    panel_geo = vapp.panel.geometry()
                    inter = ov_geo.intersected(panel_geo)
                    overlap_area = 0 if inter.isEmpty() else inter.width() * inter.height()
                    self.assertEqual(
                        overlap_area,
                        0,
                        "screen=%dx%d ov_w=%d overlay=%r panel=%r 发生重叠"
                        % (sw, sh, ov_w, ov_geo.getRect(), panel_geo.getRect()),
                    )
                    self.assertGreaterEqual(panel_geo.left(), 0)
                    self.assertGreaterEqual(panel_geo.top(), 0)
                    self.assertLessEqual(panel_geo.right(), sw)
                    self.assertLessEqual(panel_geo.bottom(), sh)

    def test_viewer_panel_responsive_compact_width_and_overlay_flags_preserved(self) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(panel.close)

        self.assertEqual(panel.minimumWidth(), T.VIEWER_PANEL_MIN_W)
        self.assertEqual(panel.minimumWidth(), 640)
        panel.show()
        panel.resize(640, 420)
        QApplication.processEvents()
        self.assertEqual(panel.width(), 640)
        self.assertEqual(panel._sidebar.width(), T.SIDEBAR_W_COMPACT)

        panel.resize(940, 610)
        QApplication.processEvents()
        self.assertEqual(panel._sidebar.width(), T.SIDEBAR_W)

        ov = OverlayWindow("标志测试")
        self.addCleanup(ov.close)
        flags = ov.windowFlags()
        self.assertTrue(bool(flags & Qt.WindowType.Tool))
        self.assertTrue(bool(flags & Qt.WindowType.WindowDoesNotAcceptFocus))
        self.assertTrue(ov.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        ov.move(QPoint(100, 100))
        self.assertEqual(ov.pos(), QPoint(100, 100))


if __name__ == "__main__":
    unittest.main()
