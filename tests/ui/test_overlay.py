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
from PySide6.QtGui import QGuiApplication, QMouseEvent
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton, QSystemTrayIcon

from cooppeek.core.config import load_config
from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.protocol.messages import RoomMember, RoomState
from cooppeek.ui import tokens as T
from cooppeek.ui.dialogs import QuickJoinDialog
from cooppeek.ui.overlay import EDGE_MARGIN, OverlayWindow, clamp_overlay_pos
from cooppeek.ui.theme import build_qss
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.ui.widgets import VideoCanvas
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
                "cooppeek.ui.viewer_app.QMessageBox.question",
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


if __name__ == "__main__":
    unittest.main()
