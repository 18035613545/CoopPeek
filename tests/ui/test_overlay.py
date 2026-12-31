# -*- coding: utf-8 -*-
"""OverlayWindow 与 VideoCanvas 零分配复用缓冲、非对齐宽度像素正确性及 ui-043 限高测试。"""

import copy
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QAccessible, QEnterEvent, QGuiApplication, QMouseEvent
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton, QSystemTrayIcon

from cooppeek.core.config import load_config
from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.protocol.messages import RoomMember, RoomState
from cooppeek.ui import tokens as T
from cooppeek.ui.dialogs import QuickJoinDialog
from cooppeek.ui.overlay import EDGE_MARGIN, OverlayWindow, clamp_overlay_pos
from cooppeek.ui.theme import build_qss
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.ui.widgets import VideoCanvas, get_announcer
from cooppeek.viewer.controller import WIDTH_MAX, WIDTH_MIN, compute_panel_geometry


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

        # 240px 及以上悬停展示内联快捷按钮时不得裁剪或水平重叠
        ov.set_display_width(240)
        ov.show_frame(np.zeros((135, 240, 3), dtype=np.uint8))
        ov.update_status("很长的状态栏文本 · 60fps · 16ms P95:24", "H.264")
        ov._quick_box.setVisible(True)
        ov._sync_hud_compact_visibility()
        ov.show()
        QApplication.processEvents()

        self.assertFalse(ov._quick_box.isHidden())
        self.assertTrue(ov._overflow_btn.isHidden())
        btns = ov._quick_box.findChildren(QPushButton)
        self.assertEqual(len(btns), 3)
        prev_right = -1
        for btn in btns:
            self.assertGreaterEqual(btn.minimumWidth(), T.MIN_TARGET_SIZE)
            self.assertGreaterEqual(btn.minimumHeight(), T.MIN_TARGET_SIZE)
            self.assertGreaterEqual(btn.width(), T.MIN_TARGET_SIZE)
            self.assertGreaterEqual(btn.height(), T.MIN_TARGET_SIZE)
            geo = btn.geometry()
            self.assertGreater(geo.left(), prev_right, "快捷按钮水平重叠: %r" % (geo,))
            self.assertLessEqual(geo.bottom() + 1, ov._quick_box.height())
            prev_right = geo.right()
        self.assertLessEqual(ov._quick_box.geometry().right() + 1, ov.hud_bar.width())

        # 窄悬浮窗（160px 最小宽度）悬停时折叠为单个「更多」按钮且保留状态文本可读宽度
        ov.set_display_width(160)
        ov.show_frame(np.zeros((90, 160, 3), dtype=np.uint8))
        ov._sync_hud_compact_visibility()
        QApplication.processEvents()

        self.assertEqual(ov.hud_bar.height(), 37)
        self.assertTrue(ov._quick_box.isHidden())
        self.assertTrue(ov.codec_badge.isHidden())
        self.assertFalse(ov._overflow_btn.isHidden())
        self.assertGreaterEqual(ov._overflow_btn.width(), T.MIN_TARGET_SIZE)
        self.assertGreaterEqual(ov._overflow_btn.height(), T.MIN_TARGET_SIZE)
        self.assertLessEqual(ov._overflow_btn.geometry().right() + 1, ov.hud_bar.width())
        self.assertGreater(ov.status_label.width(), 0)

    def test_screen_at_cached_in_steady_state_and_invalidated_on_move_and_width_change(
        self,
    ) -> None:
        ov = OverlayWindow("缓存测试")
        ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(ov.close)
        ov.show()
        QApplication.processEvents()

        fake_screen = _FakeScreen(QRect(0, 0, 1920, 1080))
        frame = np.zeros((180, 320, 3), dtype=np.uint8)
        with patch.object(QGuiApplication, "screenAt", return_value=fake_screen) as mock_screen_at:
            # 首帧查询 1 次 screenAt
            self.assertTrue(ov.show_frame(frame))
            self.assertEqual(mock_screen_at.call_count, 1)

            # 稳态连续帧 0 次 screenAt 查询
            for _ in range(10):
                self.assertTrue(ov.show_frame(frame))
            self.assertEqual(mock_screen_at.call_count, 1)

            # 窗口移动后缓存失效，下一帧重新查询 1 次，之后再次进入稳态
            ov.move(QPoint(120, 90))
            QApplication.processEvents()
            self.assertTrue(ov.show_frame(frame))
            self.assertEqual(mock_screen_at.call_count, 2)
            self.assertTrue(ov.show_frame(frame))
            self.assertEqual(mock_screen_at.call_count, 2)

            # 修改显示宽度后缓存失效，下一帧重新查询 1 次，之后再次进入稳态
            ov.set_display_width(640)
            self.assertTrue(ov.show_frame(frame))
            self.assertEqual(mock_screen_at.call_count, 3)
            self.assertTrue(ov.show_frame(frame))
            self.assertEqual(mock_screen_at.call_count, 3)

            # reset_position 立即失效并重新定位
            ov.reset_position()
            self.assertEqual(mock_screen_at.call_count, 4)
            self.assertTrue(ov.show_frame(frame))
            self.assertEqual(mock_screen_at.call_count, 4)

    def test_clamp_overlay_pos_active_and_disconnected_monitor(self) -> None:
        primary = (0, 0, 1920, 1080)
        secondary = (1920, 0, 1920, 1080)
        # Saved on secondary monitor while connected -> stays clamped on secondary
        self.assertEqual(
            clamp_overlay_pos((2100, 120), (480, 300), [primary, secondary], primary),
            (2100, 120),
        )
        # Saved on secondary monitor after disconnect -> clamped onto primary screen
        self.assertEqual(
            clamp_overlay_pos((2500, 120), (480, 300), [primary], primary),
            (1440, 120),
        )
        # Negative off-screen coords -> clamped to primary origin
        self.assertEqual(
            clamp_overlay_pos((-400, -200), (480, 300), [primary], primary),
            (0, 0),
        )

    def test_lock_badge_visibility_and_quick_hide_callback(self) -> None:
        hidden_calls: list[bool] = []
        ov = OverlayWindow(
            "锁定测试",
            on_toggle_visible=lambda: hidden_calls.append(True),
        )
        ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(ov.close)
        ov.show()
        QApplication.processEvents()

        self.assertFalse(ov.click_through())
        self.assertTrue(ov.lock_badge.isHidden())
        ov.set_click_through(True)
        self.assertFalse(ov.lock_badge.isHidden())
        ov.set_click_through(False)
        self.assertTrue(ov.lock_badge.isHidden())

        hide_btns = [b for b in ov._quick_box.findChildren(QPushButton) if b.text() == "隐藏"]
        self.assertEqual(len(hide_btns), 1)
        hide_btns[0].click()
        self.assertEqual(hidden_calls, [True])

    def test_position_corner_and_edge_drag_resize_bounds(self) -> None:
        pos_events: list[tuple[int, int]] = []
        width_events: list[int] = []
        ov = OverlayWindow(
            "缩放测试",
            on_position_changed=lambda x, y: pos_events.append((x, y)),
            on_width_resized=width_events.append,
        )
        ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(ov.close)
        fake_geo = QRect(0, 0, 1920, 1080)
        with patch.object(ov, "_screen_geometry", return_value=fake_geo):
            ov.set_display_width(480)
            ov.resize(480, 307)
            ov.show()
            QApplication.processEvents()

            tl = ov.position_corner("top_left")
            self.assertEqual(tl, QPoint(EDGE_MARGIN, EDGE_MARGIN))
            self.assertTrue(ov._user_moved)
            self.assertEqual(pos_events[-1], (EDGE_MARGIN, EDGE_MARGIN))

            br = ov.position_corner("bottom_right")
            self.assertIsNotNone(br)
            assert br is not None
            self.assertGreater(br.x(), 1000)
            self.assertGreater(br.y(), 500)

            # Right-edge drag beyond WIDTH_MAX clamps to WIDTH_MAX
            ov.move(QPoint(100, 100))
            press = QMouseEvent(
                QEvent.Type.MouseButtonPress,
                QPointF(ov.width() - 2, 40),
                QPointF(100 + ov.width() - 2, 140),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ov.mousePressEvent(press)
            move_big = QMouseEvent(
                QEvent.Type.MouseMove,
                QPointF(ov.width() + 900, 40),
                QPointF(100 + ov.width() + 900, 140),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ov.mouseMoveEvent(move_big)
            release = QMouseEvent(
                QEvent.Type.MouseButtonRelease,
                QPointF(ov.width(), 40),
                QPointF(100 + ov.width() + 900, 140),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ov.mouseReleaseEvent(release)
            self.assertEqual(ov.display_width(), WIDTH_MAX)
            self.assertEqual(width_events[-1], WIDTH_MAX)

            # Right-edge drag below WIDTH_MIN clamps to WIDTH_MIN
            press2 = QMouseEvent(
                QEvent.Type.MouseButtonPress,
                QPointF(ov.width() - 2, 40),
                QPointF(100 + ov.width() - 2, 140),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ov.mousePressEvent(press2)
            move_small = QMouseEvent(
                QEvent.Type.MouseMove,
                QPointF(10, 40),
                QPointF(100 - 1200, 140),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ov.mouseMoveEvent(move_small)
            ov.mouseReleaseEvent(release)
            self.assertEqual(ov.display_width(), WIDTH_MIN)
            self.assertEqual(width_events[-1], WIDTH_MIN)

    def test_pre_frame_bottom_corner_snap_and_restore_clamp_after_show_frame(self) -> None:
        pos_events: list[tuple[int, int]] = []
        ov = OverlayWindow(
            "底角贴靠测试",
            on_position_changed=lambda x, y: pos_events.append((x, y)),
        )
        ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(ov.close)
        # 1920x1040 可用区（模拟底部 40px 任务栏）
        fake_geo = QRect(0, 0, 1920, 1040)
        fake_screen = _FakeScreen(fake_geo)
        frame_16_9 = np.zeros((720, 1280, 3), dtype=np.uint8)

        with (
            patch.object(ov, "_screen_geometry", return_value=fake_geo),
            patch("cooppeek.ui.overlay.QGuiApplication.screens", return_value=[fake_screen]),
            patch("cooppeek.ui.overlay.QGuiApplication.primaryScreen", return_value=fake_screen),
        ):
            ov.set_display_width(480)
            ov.resize(480, ov.hud_bar.height() + 90)
            ov.show()
            QApplication.processEvents()

            for corner in ("bottom_left", "bottom_right"):
                ov.resize(480, ov.hud_bar.height() + 90)
                snapped = ov.position_corner(corner)
                self.assertIsNotNone(snapped)
                assert snapped is not None
                pos_events.clear()

                self.assertTrue(ov.show_frame(frame_16_9))
                self.assertGreaterEqual(ov.x(), fake_geo.left())
                self.assertGreaterEqual(ov.y(), fake_geo.top())
                self.assertLessEqual(ov.x() + ov.width() - 1, fake_geo.right())
                self.assertLessEqual(ov.y() + ov.height() - 1, fake_geo.bottom())
                self.assertLess(ov.y(), snapped.y())
                self.assertEqual(pos_events[-1], (ov.x(), ov.y()))

            # 恢复保存的贴底坐标后收到首帧，同样应上移保持完整可见并更新保存坐标
            ov.resize(480, ov.hud_bar.height() + 90)
            restored = ov.restore_position(1420, 900)
            self.assertIsNotNone(restored)
            pos_events.clear()
            self.assertTrue(ov.show_frame(frame_16_9))
            self.assertLessEqual(ov.x() + ov.width() - 1, fake_geo.right())
            self.assertLessEqual(ov.y() + ov.height() - 1, fake_geo.bottom())
            self.assertEqual(pos_events[-1], (ov.x(), ov.y()))

    def test_edge_drag_resize_clamps_vertical_and_horizontal_bounds(self) -> None:
        pos_events: list[tuple[int, int]] = []
        ov = OverlayWindow(
            "边缘缩放钳制测试",
            on_position_changed=lambda x, y: pos_events.append((x, y)),
        )
        ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(ov.close)
        fake_geo = QRect(0, 0, 1280, 720)
        frame_16_9 = np.zeros((720, 1280, 3), dtype=np.uint8)

        with patch.object(ov, "_screen_geometry", return_value=fake_geo):
            ov.set_display_width(320)
            ov.show()
            QApplication.processEvents()
            self.assertTrue(ov.show_frame(frame_16_9))
            ov.position_corner("bottom_right")
            pos_events.clear()

            # 拖拽右边缘放大：窗口向右与向下均不得越过 hosting monitor 边界，松手同步保存坐标
            press_r = QMouseEvent(
                QEvent.Type.MouseButtonPress,
                QPointF(ov.width() - 2, 40),
                QPointF(ov.x() + ov.width() - 2, ov.y() + 40),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ov.mousePressEvent(press_r)
            move_r = QMouseEvent(
                QEvent.Type.MouseMove,
                QPointF(ov.width() + 400, 40),
                QPointF(ov.x() + ov.width() + 400, ov.y() + 40),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ov.mouseMoveEvent(move_r)
            release_r = QMouseEvent(
                QEvent.Type.MouseButtonRelease,
                QPointF(ov.width(), 40),
                QPointF(ov.x() + ov.width() + 400, ov.y() + 40),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ov.mouseReleaseEvent(release_r)

            self.assertGreaterEqual(ov.x(), fake_geo.left())
            self.assertGreaterEqual(ov.y(), fake_geo.top())
            self.assertLessEqual(ov.x() + ov.width() - 1, fake_geo.right())
            self.assertLessEqual(ov.y() + ov.height() - 1, fake_geo.bottom())
            self.assertEqual(pos_events[-1], (ov.x(), ov.y()))

            # 贴靠左下角后拖拽左边缘放大：左边界与底边界均应钳制在屏幕内
            ov.set_display_width(320)
            self.assertTrue(ov.show_frame(frame_16_9))
            ov.position_corner("bottom_left")
            pos_events.clear()

            press_l = QMouseEvent(
                QEvent.Type.MouseButtonPress,
                QPointF(2, 40),
                QPointF(ov.x() + 2, ov.y() + 40),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ov.mousePressEvent(press_l)
            move_l = QMouseEvent(
                QEvent.Type.MouseMove,
                QPointF(-300, 40),
                QPointF(ov.x() - 300, ov.y() + 40),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ov.mouseMoveEvent(move_l)
            release_l = QMouseEvent(
                QEvent.Type.MouseButtonRelease,
                QPointF(0, 40),
                QPointF(ov.x() - 300, ov.y() + 40),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ov.mouseReleaseEvent(release_l)

            self.assertGreaterEqual(ov.x(), fake_geo.left())
            self.assertGreaterEqual(ov.y(), fake_geo.top())
            self.assertLessEqual(ov.x() + ov.width() - 1, fake_geo.right())
            self.assertLessEqual(ov.y() + ov.height() - 1, fake_geo.bottom())
            self.assertEqual(pos_events[-1], (ov.x(), ov.y()))

    def test_narrow_hover_overflow_menu_actions_and_click_through_guard(self) -> None:
        triggered: list[str] = []
        ov = OverlayWindow(
            "窄悬停测试",
            on_next_source=lambda: triggered.append("切源"),
            on_toggle_panel=lambda: triggered.append("面板"),
            on_toggle_click_through=lambda: triggered.append("穿透"),
            on_toggle_visible=lambda: triggered.append("隐藏"),
        )
        ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        ov.setStyleSheet(build_qss())
        self.addCleanup(ov.close)

        ov.update_status("Alex · 60fps · 12ms P95:18", "HEVC")
        ov.set_display_width(200)
        ov.show_frame(np.zeros((112, 200, 3), dtype=np.uint8))
        ov.show()
        QApplication.processEvents()

        # 非悬停态：编码徽章可见，快捷区与「更多」均隐藏
        self.assertFalse(ov.codec_badge.isHidden())
        self.assertTrue(ov._quick_box.isHidden())
        self.assertTrue(ov._overflow_btn.isHidden())

        # 悬停在 160..239px：隐藏 codec_badge 与 _quick_box，显示「更多」且 status_label 保持可读宽度
        for w in (160, 200, 239):
            ov.set_display_width(w)
            ov.show_frame(np.zeros((int(round(w * 9 / 16)), w, 3), dtype=np.uint8))
            ov.enterEvent(QEnterEvent(QPointF(20, 20), QPointF(20, 20), QPointF(20, 20)))
            QApplication.processEvents()
            self.assertEqual(ov.hud_bar.height(), 37)
            self.assertTrue(ov.codec_badge.isHidden())
            self.assertTrue(ov._quick_box.isHidden())
            self.assertFalse(ov._overflow_btn.isHidden())
            self.assertEqual(ov._overflow_btn.text(), "更多")
            self.assertGreaterEqual(ov._overflow_btn.width(), T.MIN_TARGET_SIZE)
            self.assertGreaterEqual(ov._overflow_btn.height(), T.MIN_TARGET_SIZE)
            self.assertFalse(ov.status_label.isHidden())
            self.assertGreater(ov.status_label.width(), 40)

        # 菜单包含全部四项操作，每项高度 >= MIN_TARGET_SIZE 且可触发回调
        actions = ov._overflow_menu.actions()
        self.assertEqual([a.text() for a in actions], ["切源", "面板", "穿透", "隐藏"])
        ov._open_overflow_menu()
        QApplication.processEvents()
        for act in actions:
            self.assertGreaterEqual(
                ov._overflow_menu.actionGeometry(act).height(), T.MIN_TARGET_SIZE
            )
            act.trigger()
        self.assertEqual(triggered, ["切源", "面板", "穿透", "隐藏"])
        ov._overflow_menu.hide()

        # 宽度 >= 240px 悬停时保持四个内联快捷按钮并隐藏「更多」
        ov.set_display_width(240)
        ov.show_frame(np.zeros((135, 240, 3), dtype=np.uint8))
        ov.enterEvent(QEnterEvent(QPointF(20, 20), QPointF(20, 20), QPointF(20, 20)))
        QApplication.processEvents()
        self.assertTrue(ov._overflow_btn.isHidden())
        self.assertFalse(ov._quick_box.isHidden())
        self.assertFalse(ov.codec_badge.isHidden())
        self.assertEqual(
            [b.text() for b in ov._quick_box.findChildren(QPushButton)],
            ["切源", "面板", "穿透", "隐藏"],
        )

        # 鼠标穿透开启时不得展示悬停按钮或溢出菜单
        ov.set_display_width(200)
        ov.show_frame(np.zeros((112, 200, 3), dtype=np.uint8))
        ov.set_click_through(True)
        ov.enterEvent(QEnterEvent(QPointF(20, 20), QPointF(20, 20), QPointF(20, 20)))
        ov._open_overflow_menu()
        QApplication.processEvents()
        self.assertTrue(ov._quick_box.isHidden())
        self.assertTrue(ov._overflow_btn.isHidden())
        self.assertFalse(ov._overflow_menu.isVisible())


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
                    side_effect=lambda name, addr, cert_fp="", persist=True: orig_add(
                        name, addr, cert_fp=cert_fp, auto_start=False, persist=persist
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
            with patch(
                "cooppeek.ui.viewer_app.confirm_plain_question",
                return_value=QMessageBox.StandardButton.Yes,
            ):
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

    def test_viewer_app_shares_qimage_and_skips_minimized_panel_preview(self) -> None:
        vapp = self._make_viewer_app(addr_override="127.0.0.1:5799")
        vapp.overlay.show()
        vapp.panel.show()
        QApplication.processEvents()

        active = vapp.controller.active_channel
        self.assertIsNotNone(active)
        assert active is not None

        frame1 = np.zeros((180, 320, 3), dtype=np.uint8)
        frame1[0, 0] = (10, 80, 200)
        frame2 = np.zeros((180, 320, 3), dtype=np.uint8)
        frame2[0, 0] = (30, 140, 250)
        frame3 = np.zeros((180, 320, 3), dtype=np.uint8)
        frame3[0, 0] = (50, 200, 100)

        orig_set_frame = VideoCanvas.set_frame
        set_frame_targets: list[VideoCanvas] = []

        def _spy_set_frame(canvas_self: VideoCanvas, frame: np.ndarray) -> bool:
            set_frame_targets.append(canvas_self)
            return orig_set_frame(canvas_self, frame)

        with (
            patch.object(VideoCanvas, "set_frame", new=_spy_set_frame),
            patch.object(
                vapp.panel.preview_canvas,
                "set_image",
                wraps=vapp.panel.preview_canvas.set_image,
            ) as mock_preview_set_image,
        ):
            # 1. 首帧仅对 overlay.canvas 调用 1 次 set_frame，preview_canvas 复用同一 QImage 实例
            active.get_frame = MagicMock(return_value=(1, frame1))  # type: ignore[method-assign]
            vapp._render_active_frame(active)
            self.assertEqual(set_frame_targets, [vapp.overlay.canvas])
            self.assertEqual(mock_preview_set_image.call_count, 1)
            img1 = vapp.overlay.canvas.current_image()
            self.assertIsNotNone(img1)
            self.assertIs(vapp.panel.preview_canvas.current_image(), img1)

            # 2. 第二帧原地写入复用 QImage（不发生 detach，且两者像素同步更新）
            set_frame_targets.clear()
            active.get_frame = MagicMock(return_value=(2, frame2))  # type: ignore[method-assign]
            vapp._render_active_frame(active)
            self.assertEqual(set_frame_targets, [vapp.overlay.canvas])
            self.assertEqual(mock_preview_set_image.call_count, 2)
            img2 = vapp.overlay.canvas.current_image()
            self.assertIs(img1, img2)
            preview_img = vapp.panel.preview_canvas.current_image()
            self.assertIs(preview_img, img2)
            assert preview_img is not None
            c = preview_img.pixelColor(0, 0)
            self.assertEqual((c.red(), c.green(), c.blue()), (250, 140, 30))

            # 3. 面板最小化时跳过 preview_canvas 更新，仅更新 overlay.canvas
            set_frame_targets.clear()
            mock_preview_set_image.reset_mock()
            active.get_frame = MagicMock(return_value=(3, frame3))  # type: ignore[method-assign]
            with patch.object(vapp.panel, "isMinimized", return_value=True):
                vapp._render_active_frame(active)
            self.assertEqual(set_frame_targets, [vapp.overlay.canvas])
            self.assertEqual(mock_preview_set_image.call_count, 0)

            # 4. 恢复面板（toggle_panel -> show_panel）作废 _last_drawn_serial 并立即刷新预览
            vapp.panel.hide()
            vapp.toggle_panel()
            self.assertEqual(mock_preview_set_image.call_count, 1)
            self.assertIs(
                vapp.panel.preview_canvas.current_image(), vapp.overlay.canvas.current_image()
            )

    def test_saved_overlay_position_restored_and_clamped_on_startup(self) -> None:
        vapp = self._make_viewer_app(addr_override="127.0.0.1:5799")
        vapp.controller.set_overlay_pos((260, 150))
        fake_geo = QRect(0, 0, 1920, 1080)
        fake_screen = _FakeScreen(fake_geo)
        with (
            patch(
                "cooppeek.ui.overlay.QGuiApplication.screens",
                return_value=[fake_screen],
            ),
            patch(
                "cooppeek.ui.overlay.QGuiApplication.primaryScreen",
                return_value=fake_screen,
            ),
            patch(
                "cooppeek.ui.viewer_app.QGuiApplication.primaryScreen",
                return_value=fake_screen,
            ),
            patch.object(vapp.overlay, "_screen_geometry", return_value=fake_geo),
        ):
            vapp._sync_overlay_visibility()
            vapp.panel.show()
            QApplication.processEvents()
            vapp._position_windows()
            QApplication.processEvents()
            self.assertEqual(vapp.overlay.pos(), QPoint(260, 150))
            self.assertTrue(vapp.overlay._user_moved)

    def test_peer_name_resolved_in_overlay_hud_and_panel_status(self) -> None:
        vapp = self._make_viewer_app(addr_override="127.0.0.1:5799")
        active = vapp.controller.active_channel
        self.assertIsNotNone(active)
        assert active is not None
        active.room_state = RoomState(
            room_name="小队",
            self_id="viewer:1",
            members=[
                RoomMember(
                    id="peer:2",
                    name="小明",
                    addr="10.0.0.2",
                    sharing=True,
                    watching="local",
                    stale=False,
                )
            ],
        )
        active.watch_source = "peer:2"
        active.fps = 60.0
        active.latency_ms = 14.0
        active.video_mode = True

        vapp._refresh_channels_and_overlay_text()
        self.assertIn("小明", vapp.overlay.status_label.text())
        self.assertNotIn("peer:2", vapp.overlay.status_label.text())

        vapp._source_gen[id(active)] = 1
        vapp._on_source_switched(active, 1, "peer:2", True, "已切换画面源：", "")
        self.assertIn("小明", vapp.panel._status_bar_label.text())
        self.assertNotIn("peer:2", vapp.panel._status_bar_label.text())

    def test_telemetry_ticks_gate_overlay_announcements_and_preserve_state_transitions(
        self,
    ) -> None:
        get_announcer().reset()
        vapp = self._make_viewer_app(addr_override="127.0.0.1:5799")
        active = vapp.controller.active_channel
        self.assertIsNotNone(active)
        assert active is not None
        active.room_state = RoomState(
            room_name="小队",
            self_id="viewer:1",
            members=[
                RoomMember(
                    id="peer:2",
                    name="小明",
                    addr="10.0.0.2",
                    sharing=True,
                    watching="local",
                    stale=False,
                )
            ],
        )
        active.watch_source = "local"
        active.status = "receiving"
        active.video_mode = True
        active.fps = 60.0
        active.latency_ms = 14.0
        active.latency_p95 = 20.0
        active._fb_backlog_ms = 20.0

        status_events: list[tuple[object, object]] = []

        def _record(ev: object) -> None:
            obj = getattr(ev, "object", lambda: None)()
            ev_type = getattr(ev, "type", lambda: None)()
            if obj is vapp.overlay.status_label:
                status_events.append((obj, ev_type))

        with patch.object(QAccessible, "updateAccessibility", side_effect=_record):
            # 1. 进入播放态：温和播报一次
            vapp._refresh_channels_and_overlay_text()
            self.assertEqual(len(status_events), 1)
            self.assertEqual(status_events[0][1], QAccessible.Event.DescriptionChanged)

            # 2. 稳态 500ms 遥测抖动（FPS / 延迟 / P95 连续变化）：0 次播报，但文案与描述同步更新
            status_events.clear()
            for fps, lat, p95 in ((59.0, 16.0, 22.0), (58.0, 19.0, 25.0), (60.0, 13.0, 18.0)):
                active.fps = fps
                active.latency_ms = lat
                active.latency_p95 = p95
                vapp._refresh_channels_and_overlay_text()
            self.assertEqual(status_events, [])
            self.assertIn("60fps", vapp.overlay.status_label.text())
            self.assertEqual(
                vapp.overlay.status_label.accessibleDescription(),
                vapp.overlay.status_label.text(),
            )

            # 3. 积压告警（warn）触发与恢复：即使 FPS/延迟不变也应播报
            status_events.clear()
            active._fb_backlog_ms = 260.0
            vapp._refresh_channels_and_overlay_text()
            self.assertEqual(len(status_events), 1)
            self.assertIn("积压", vapp.overlay.status_label.accessibleDescription())

            status_events.clear()
            active._fb_backlog_ms = 40.0
            vapp._refresh_channels_and_overlay_text()
            self.assertEqual(len(status_events), 1)

            # 4. 切换画面源：播报一次
            status_events.clear()
            active.watch_source = "peer:2"
            vapp._refresh_channels_and_overlay_text()
            self.assertEqual(len(status_events), 1)
            self.assertIn("小明", vapp.overlay.status_label.accessibleDescription())

            # 5. 进入非播放态（断线）继续温和播报，并重置播放追踪态；恢复播放后再次播报一次
            status_events.clear()
            active.fps = 0.0
            active.status = "disconnected"
            active.disconnect_reason = "网络断开"
            vapp._refresh_channels_and_overlay_text()
            self.assertEqual(len(status_events), 1)
            self.assertIn("网络断开", vapp.overlay.status_label.text())

            status_events.clear()
            active.fps = 60.0
            active.status = "receiving"
            active.disconnect_reason = ""
            vapp._refresh_channels_and_overlay_text()
            self.assertEqual(len(status_events), 1)

            # 6. 无活跃频道（未加入房间）：继续温和播报并重置播放追踪态
            status_events.clear()
            vapp.controller.channels.clear()
            vapp.controller.active_idx = -1
            vapp._refresh_channels_and_overlay_text()
            self.assertEqual(len(status_events), 1)
            self.assertEqual(vapp.overlay.status_label.text(), "未加入房间")
            self.assertIsNone(vapp._last_playback_announce_key)

    def test_hotkey_rebind_validation_and_conflict_badge(self) -> None:
        vapp = self._make_viewer_app(addr_override="127.0.0.1:5799")
        # Invalid hotkey string -> rejected, input reverts to previous default
        vapp._on_hotkey_changed("toggle_overlay", "JustAKey")
        self.assertEqual(vapp.panel._hotkey_inputs["toggle_overlay"].text(), "Ctrl+Alt+O")
        self.assertIn("无效", vapp.panel._status_bar_label.text())

        # Valid hotkey string -> accepted and updated in panel & controller
        vapp._on_hotkey_changed("toggle_overlay", "ctrl+shift+o")
        self.assertEqual(vapp.panel._hotkey_inputs["toggle_overlay"].text(), "Ctrl+Shift+O")
        self.assertEqual(vapp.controller.hotkey_bindings.get("toggle_overlay"), "Ctrl+Shift+O")

        # Conflict reporting shows conflict badge only for the conflicting action
        vapp.panel.set_hotkey_conflicts(["Ctrl+Shift+O"])
        self.assertFalse(vapp.panel._hotkey_conflict_badges["toggle_overlay"].isHidden())
        self.assertTrue(vapp.panel._hotkey_conflict_badges["toggle_panel"].isHidden())

        # Reset restores default binding
        vapp._on_hotkeys_reset()
        self.assertEqual(vapp.panel._hotkey_inputs["toggle_overlay"].text(), "Ctrl+Alt+O")
        self.assertEqual(vapp.controller.hotkey_bindings, {})

    def test_multi_monitor_width_controls_clamp_to_active_screen(self) -> None:
        vapp = self._make_viewer_app(addr_override="127.0.0.1:5799")
        primary_narrow = _FakeScreen(QRect(0, 0, 640, 480))
        secondary_wide = QRect(640, 0, 1920, 1080)
        secondary_narrow = QRect(1920, 0, 500, 900)

        # 悬浮窗位于更宽的副屏（1920px）而主屏仅 640px：滑块、预设、边缘拖拽同步均应按副屏宽度钳制
        with (
            patch(
                "cooppeek.ui.viewer_app.QGuiApplication.primaryScreen",
                return_value=primary_narrow,
            ),
            patch.object(vapp.overlay, "_screen_geometry", return_value=secondary_wide),
        ):
            vapp._on_width_changed(800)
            self.assertEqual(vapp.overlay.display_width(), 800)

            vapp._on_preset_clicked("wide")
            self.assertEqual(vapp.overlay.display_width(), 720)

            vapp.overlay.set_display_width(880)
            vapp._on_overlay_width_resized(880)
            self.assertEqual(vapp.overlay.display_width(), 880)

        # 悬浮窗位于更窄的副屏（500px，可用上限 500 - 24 = 476）而主屏为 1920px
        primary_wide = _FakeScreen(QRect(0, 0, 1920, 1080))
        with (
            patch(
                "cooppeek.ui.viewer_app.QGuiApplication.primaryScreen",
                return_value=primary_wide,
            ),
            patch.object(vapp.overlay, "_screen_geometry", return_value=secondary_narrow),
        ):
            vapp._on_width_changed(800)
            self.assertEqual(vapp.overlay.display_width(), 476)

            vapp._on_preset_clicked("wide")
            self.assertEqual(vapp.overlay.display_width(), 476)

            vapp._on_overlay_width_resized(600)
            self.assertEqual(vapp.overlay.display_width(), 476)


if __name__ == "__main__":
    unittest.main()
