# -*- coding: utf-8 -*-
"""StageWindow 独立可缩放/全屏窗口、零拷贝帧共享、悬停 HUD 与同屏悬浮窗抑制测试。"""

from __future__ import annotations

import copy
import os
import re
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QAccessible, QAccessibleEvent, QColor, QCursor, QFocusEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from cooppeek.core.config import load_config
from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.ui import tokens as T
from cooppeek.ui.overlay import OverlayWindow
from cooppeek.ui.stage_window import STAGE_MIN_H, STAGE_MIN_W, StageWindow, clamp_stage_geometry
from cooppeek.ui.theme import apply_theme, build_qss
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.ui.widgets import get_announcer
from cooppeek.viewer.controller import WIDTH_MAX, ViewerController
from cooppeek.viewer.hotkeys import DEFAULT_HOTKEY_BINDINGS, HOTKEY_ACTION_LABELS, HOTKEY_SPECS


def setUpModule() -> None:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    apply_theme(app)


@contextmanager
def _capture_a11y_events() -> Iterator[list[tuple[object, QAccessible.Event]]]:
    events: list[tuple[object, QAccessible.Event]] = []

    def _record(ev: QAccessibleEvent) -> None:
        events.append((ev.object(), ev.type()))

    with patch.object(QAccessible, "updateAccessibility", side_effect=_record):
        yield events


class _FakeScreen:
    def __init__(self, rect: QRect) -> None:
        self._rect = rect

    def geometry(self) -> QRect:
        return self._rect

    def availableGeometry(self) -> QRect:
        return self._rect


class TestClampStageGeometry(unittest.TestCase):
    def test_preserves_large_sizes_beyond_960_and_clamps_disconnected_monitor(self) -> None:
        primary = (0, 0, 1920, 1080)
        secondary_4k = (1920, 0, 3840, 2160)

        # 副屏 4K 上大于 960px 的自由缩放尺寸原样保留
        self.assertEqual(
            clamp_stage_geometry((2100, 120, 2560, 1440), [primary, secondary_4k], primary),
            (2100, 120, 2560, 1440),
        )

        # 副屏断开后回落主屏并钳制到主屏可用范围（且仍允许 1920x1080）
        self.assertEqual(
            clamp_stage_geometry((2400, 120, 2560, 1440), [primary], primary),
            (0, 0, 1920, 1080),
        )

        # 越界负坐标钳制到主屏原点
        self.assertEqual(
            clamp_stage_geometry((-300, -100, 1280, 720), [primary], primary),
            (0, 0, 1280, 720),
        )

        # 过小尺寸按最小宽高兜底
        self.assertEqual(
            clamp_stage_geometry((100, 80, 120, 90), [primary], primary),
            (100, 80, STAGE_MIN_W, STAGE_MIN_H),
        )


class TestStageWindowWidget(unittest.TestCase):
    def test_free_resize_beyond_960_and_aspect_video_canvas(self) -> None:
        stage = StageWindow("测试画面")
        stage.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(self._cleanup_stage, stage)

        self.assertTrue(stage.canvas._keep_aspect)
        self.assertFalse(stage.canvas._rounded)
        self.assertTrue(bool(stage.windowFlags() & Qt.WindowType.Window))

        stage.show()
        stage.resize(1600, 900)
        QApplication.processEvents()
        self.assertGreater(stage.width(), WIDTH_MAX)
        self.assertEqual((stage.width(), stage.height()), (1600, 900))

    def test_fullscreen_toggle_esc_f11_and_double_click(self) -> None:
        fs_events: list[bool] = []
        stage = StageWindow("全屏测试", on_fullscreen_changed=fs_events.append)
        stage.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(self._cleanup_stage, stage)

        stage.setGeometry(QRect(80, 60, 1280, 720))
        stage.show()
        QApplication.processEvents()

        # F11 进入全屏
        QTest.keyClick(stage, Qt.Key.Key_F11)
        QApplication.processEvents()
        self.assertTrue(stage.is_fullscreen())
        self.assertEqual(stage.btn_fullscreen.text(), "退出全屏")
        self.assertEqual(fs_events, [True])

        # Esc 退出全屏并恢复之前窗口几何
        QTest.keyClick(stage, Qt.Key.Key_Escape)
        QApplication.processEvents()
        self.assertFalse(stage.is_fullscreen())
        self.assertEqual(stage.btn_fullscreen.text(), "全屏")
        self.assertEqual(fs_events, [True, False])
        self.assertEqual((stage.width(), stage.height()), (1280, 720))

        # 双击画布进入全屏，再次双击退出
        dbl = QMouseEvent(
            QEvent.Type.MouseButtonDblClick,
            QPointF(100, 100),
            QPointF(100, 100),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(stage.canvas, dbl)
        QApplication.processEvents()
        self.assertTrue(stage.is_fullscreen())

        dbl2 = QMouseEvent(
            QEvent.Type.MouseButtonDblClick,
            QPointF(100, 100),
            QPointF(100, 100),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(stage.canvas, dbl2)
        QApplication.processEvents()
        self.assertFalse(stage.is_fullscreen())

    def test_hover_hud_controls_and_auto_hide(self) -> None:
        next_calls: list[bool] = []
        closed_calls: list[bool] = []
        stage = StageWindow(
            "HUD 测试",
            on_next_source=lambda: next_calls.append(True),
            on_closed=lambda: closed_calls.append(True),
            hud_idle_ms=100,
        )
        stage.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(self._cleanup_stage, stage)

        stage.show()
        QApplication.processEvents()
        self.assertFalse(stage.hud_bar.isVisible())

        stage.show_hud(auto_hide=True)
        QApplication.processEvents()
        self.assertTrue(stage.hud_bar.isVisible())

        # 切源按钮
        stage.btn_next_source.click()
        self.assertEqual(len(next_calls), 1)

        # 置顶切换
        stage.btn_topmost.click()
        QApplication.processEvents()
        self.assertTrue(stage.is_topmost())
        self.assertTrue(bool(stage.windowFlags() & Qt.WindowType.WindowStaysOnTopHint))
        stage.btn_topmost.click()
        QApplication.processEvents()
        self.assertFalse(stage.is_topmost())

        # 自动隐藏定时触发
        stage._on_hud_hide_timeout()
        self.assertFalse(stage.hud_bar.isVisible())

        # 关闭按钮仅隐藏舞台窗口
        stage.btn_close.click()
        QApplication.processEvents()
        self.assertFalse(stage.isVisible())
        self.assertEqual(len(closed_calls), 1)

    def test_window_focus_ring_visibility_and_contrast(self) -> None:
        self.assertGreaterEqual(
            T.ui_contrast_ratio(T.FOCUS_RING_COLOR, T.BG_DEEP),
            T.FOCUS_CONTRAST_MIN,
        )

        stage = StageWindow("焦点环测试")
        stage.move(200, 200)
        other = QWidget()
        other.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.addCleanup(self._cleanup_stage, stage)
        self.addCleanup(other.close)

        stage.show()
        stage.activateWindow()
        stage.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
        QApplication.processEvents()

        self.assertFalse(stage.hud_bar.isVisible())
        self.assertTrue(stage.is_focus_ring_visible())

        # 确认焦点环实际绘制在画布外缘之上（未被 VideoCanvas 遮挡）
        img = stage.grab().toImage()
        ring_color = QColor(T.FOCUS_RING_COLOR)
        found_ring_pixel = False
        for y in range(6):
            c = img.pixelColor(stage.width() // 2, y)
            if (
                abs(c.red() - ring_color.red()) <= 16
                and abs(c.green() - ring_color.green()) <= 16
                and abs(c.blue() - ring_color.blue()) <= 16
            ):
                found_ring_pixel = True
                break
        self.assertTrue(found_ring_pixel, "StageWindow 顶部边缘未渲染焦点环像素")

        # 显示 HUD 后隐藏窗口级焦点环；隐藏 HUD 后恢复
        stage.show_hud(auto_hide=False)
        QApplication.processEvents()
        self.assertFalse(stage.is_focus_ring_visible())

        stage.hide_hud()
        QApplication.processEvents()
        self.assertTrue(stage.is_focus_ring_visible())

        # 焦点移出窗口后焦点环消失
        other.show()
        other.activateWindow()
        other.setFocus(Qt.FocusReason.OtherFocusReason)
        QApplication.processEvents()
        self.assertFalse(stage.is_focus_ring_visible())

    def test_keyboard_hud_reveal_tab_order_and_shortcuts(self) -> None:
        stage = StageWindow("键盘 HUD 测试", hud_idle_ms=100)
        stage.move(200, 200)
        self.addCleanup(self._cleanup_stage, stage)

        stage.show()
        stage.activateWindow()
        stage.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
        QApplication.processEvents()
        self.assertFalse(stage.hud_bar.isVisible())

        # Tab 键呼出 HUD 并聚焦首按钮 btn_next_source，随后按从左到右逻辑顺序遍历
        QTest.keyClick(stage, Qt.Key.Key_Tab)
        QApplication.processEvents()
        self.assertTrue(stage.hud_bar.isVisible())
        self.assertIs(QApplication.focusWidget(), stage.btn_next_source)

        expected_order = (
            stage.btn_topmost,
            stage.btn_fullscreen,
            stage.btn_close,
        )
        for expected_btn in expected_order:
            current = QApplication.focusWidget()
            self.assertIsNotNone(current)
            assert current is not None
            QTest.keyClick(current, Qt.Key.Key_Tab)
            QApplication.processEvents()
            self.assertIs(QApplication.focusWidget(), expected_btn)

        # 窗口模式下按 Escape 隐藏 HUD 并将焦点归还 StageWindow，不关闭窗口
        QTest.keyClick(stage.btn_close, Qt.Key.Key_Escape)
        QApplication.processEvents()
        self.assertFalse(stage.hud_bar.isVisible())
        self.assertTrue(stage.isVisible())
        self.assertIs(QApplication.focusWidget(), stage)
        self.assertTrue(stage.is_focus_ring_visible())

        # H 快捷键呼出与收起 HUD
        QTest.keyClick(stage, Qt.Key.Key_H)
        QApplication.processEvents()
        self.assertTrue(stage.hud_bar.isVisible())
        self.assertIs(QApplication.focusWidget(), stage.btn_next_source)

        QTest.keyClick(stage.btn_next_source, Qt.Key.Key_H)
        QApplication.processEvents()
        self.assertFalse(stage.hud_bar.isVisible())
        self.assertIs(QApplication.focusWidget(), stage)

        # TabFocusReason 进入 focusInEvent 同样呼出 HUD
        QApplication.sendEvent(
            stage,
            QFocusEvent(QEvent.Type.FocusIn, Qt.FocusReason.TabFocusReason),
        )
        QApplication.processEvents()
        self.assertTrue(stage.hud_bar.isVisible())
        self.assertIs(QApplication.focusWidget(), stage.btn_next_source)

    def test_hud_focus_persistence_on_timeout_and_leave_event(self) -> None:
        stage = StageWindow("焦点保持测试", hud_idle_ms=100)
        stage.move(200, 200)
        self.addCleanup(self._cleanup_stage, stage)

        stage.show()
        stage.activateWindow()
        stage.reveal_hud_for_keyboard()
        QApplication.processEvents()
        self.assertTrue(stage.hud_bar.isVisible())
        self.assertIs(QApplication.focusWidget(), stage.btn_next_source)

        # HUD 内按钮持焦时，空闲超时与指针离开均不得隐藏 HUD
        stage._on_hud_hide_timeout()
        self.assertTrue(stage.hud_bar.isVisible())

        QApplication.sendEvent(stage, QEvent(QEvent.Type.Leave))
        QApplication.processEvents()
        self.assertTrue(stage.hud_bar.isVisible())

        # 在 HUD 内部切换焦点到 btn_topmost 时，自动隐藏计时器保持停止
        QTest.keyClick(stage.btn_next_source, Qt.Key.Key_Tab)
        QApplication.processEvents()
        self.assertIs(QApplication.focusWidget(), stage.btn_topmost)
        self.assertFalse(stage._hud_hide_timer.isActive())

        # 焦点离开 HUD 回到 StageWindow 后，重新启动自动隐藏计时器并允许超时隐藏
        stage.setFocus(Qt.FocusReason.OtherFocusReason)
        QApplication.processEvents()
        self.assertTrue(stage._hud_hide_timer.isActive())

        stage._on_hud_hide_timeout()
        self.assertFalse(stage.hud_bar.isVisible())

    def test_topmost_shortcut_and_focus_preservation(self) -> None:
        stage = StageWindow("置顶快捷键测试")
        stage.move(200, 200)
        self.addCleanup(self._cleanup_stage, stage)

        stage.show()
        stage.activateWindow()
        stage.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
        QApplication.processEvents()
        self.assertFalse(stage.is_topmost())

        # StageWindow 持焦时按 T 切换置顶，保持焦点在 StageWindow 且不强行展开 HUD
        QTest.keyClick(stage, Qt.Key.Key_T)
        QApplication.processEvents()
        self.assertTrue(stage.is_topmost())
        self.assertTrue(stage.btn_topmost.isChecked())
        self.assertFalse(stage.hud_bar.isVisible())
        self.assertIs(stage.focusWidget(), stage)

        # Windows 置顶重建 HWND 后若系统向静止指针投递合成 Leave/Enter/MouseMove，不得误展开 HUD
        stationary_pos = QCursor.pos()
        QApplication.sendEvent(stage, QEvent(QEvent.Type.Leave))
        QApplication.sendEvent(stage, QEvent(QEvent.Type.Enter))
        QApplication.sendEvent(stage.canvas, QEvent(QEvent.Type.Enter))
        QApplication.processEvents()
        self.assertFalse(stage.hud_bar.isVisible())

        # 指针实际移动后，悬停自动呼出 HUD 恢复正常
        moved_pos = QPoint(stationary_pos.x() + 12, stationary_pos.y() + 8)
        with patch.object(QCursor, "pos", return_value=moved_pos):
            QApplication.sendEvent(stage.canvas, QEvent(QEvent.Type.Enter))
            QApplication.processEvents()
        self.assertTrue(stage.hud_bar.isVisible())
        stage.hide_hud()
        QApplication.processEvents()

        # HUD 中 btn_topmost 持焦时按 Space 切换置顶，保持焦点仍在 btn_topmost
        stage.reveal_hud_for_keyboard()
        stage.btn_topmost.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(stage.focusWidget(), stage.btn_topmost)

        QTest.keyClick(stage.btn_topmost, Qt.Key.Key_Space)
        QApplication.processEvents()
        self.assertFalse(stage.is_topmost())
        self.assertFalse(stage.btn_topmost.isChecked())
        self.assertTrue(stage.hud_bar.isVisible())
        self.assertIs(stage.focusWidget(), stage.btn_topmost)

    def test_escape_exits_fullscreen_before_hiding_hud(self) -> None:
        stage = StageWindow("全屏 Esc 优先级测试")
        stage.move(200, 200)
        self.addCleanup(self._cleanup_stage, stage)

        stage.show()
        stage.activateWindow()
        stage.enter_fullscreen()
        stage.reveal_hud_for_keyboard()
        QApplication.processEvents()
        self.assertTrue(stage.is_fullscreen())
        self.assertTrue(stage.hud_bar.isVisible())

        # 全屏态下首次按 Escape 优先退出全屏
        QTest.keyClick(stage.btn_next_source, Qt.Key.Key_Escape)
        QApplication.processEvents()
        self.assertFalse(stage.is_fullscreen())
        self.assertTrue(stage.hud_bar.isVisible())

        # 退回窗口态后再次按 Escape 隐藏 HUD 并归还焦点
        QTest.keyClick(stage.btn_next_source, Qt.Key.Key_Escape)
        QApplication.processEvents()
        self.assertFalse(stage.hud_bar.isVisible())
        self.assertTrue(stage.isVisible())

    def test_overlay_quick_checked_and_checked_focus_styling(self) -> None:
        qss = build_qss()
        checked_m = re.search(
            r'QPushButton\[variant="overlay-quick"\]:checked\s*\{([^}]*)\}',
            qss,
        )
        self.assertIsNotNone(checked_m)
        assert checked_m is not None
        checked_block = checked_m.group(1)
        self.assertIn(T.ACCENT_MUTED, checked_block)
        self.assertIn(T.ACCENT_TEXT, checked_block)
        self.assertIn(T.BORDER_FOCUS, checked_block)

        checked_focus_m = re.search(
            r'QPushButton\[variant="overlay-quick"\]:checked:focus\s*\{([^}]*)\}',
            qss,
        )
        self.assertIsNotNone(checked_focus_m)
        assert checked_focus_m is not None
        self.assertIn(T.FOCUS_RING_ON_FILL, checked_focus_m.group(1))

        # 验证 StageWindow.btn_topmost 在未选中、选中、选中+聚焦三种状态下视觉有明显区分
        stage = StageWindow("样式测试")
        stage.move(200, 200)
        self.addCleanup(self._cleanup_stage, stage)
        stage.show()
        stage.activateWindow()
        stage.show_hud(auto_hide=False)
        stage.setFocus(Qt.FocusReason.OtherFocusReason)
        QApplication.processEvents()
        img_unchecked = stage.btn_topmost.grab().toImage()

        stage.btn_topmost.blockSignals(True)
        stage.btn_topmost.setChecked(True)
        stage.btn_topmost.blockSignals(False)
        stage.setFocus(Qt.FocusReason.OtherFocusReason)
        QApplication.processEvents()
        img_checked = stage.btn_topmost.grab().toImage()

        stage.btn_topmost.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        img_checked_focus = stage.btn_topmost.grab().toImage()

        self.assertNotEqual(img_unchecked, img_checked)
        self.assertNotEqual(img_checked, img_checked_focus)

        # 验证共享规则同样生效于 OverlayWindow._mute_btn
        ov = OverlayWindow("静音样式测试", on_toggle_mute=lambda: None)
        self.addCleanup(ov.close)
        ov.show()
        ov._quick_box.setVisible(True)
        QApplication.processEvents()
        self.assertIsNotNone(ov._mute_btn)
        assert ov._mute_btn is not None

        ov._mute_btn.setChecked(False)
        QApplication.processEvents()
        mute_unchecked = ov._mute_btn.grab().toImage()

        ov._mute_btn.setChecked(True)
        QApplication.processEvents()
        mute_checked = ov._mute_btn.grab().toImage()
        self.assertNotEqual(mute_unchecked, mute_checked)

    def test_hud_accessible_names_and_fullscreen_name_sync(self) -> None:
        stage = StageWindow("无障碍名称测试")
        stage.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(self._cleanup_stage, stage)

        # WCAG 2.5.3 Label in Name：所有 HUD 按钮的无障碍名称均包含其可见文本
        for btn in (
            stage.btn_next_source,
            stage.btn_topmost,
            stage.btn_fullscreen,
            stage.btn_close,
        ):
            self.assertIn(btn.text(), btn.accessibleName())
        self.assertIn("切源", stage.btn_next_source.accessibleName())

        stage.show()
        QApplication.processEvents()

        with _capture_a11y_events() as events:
            stage.enter_fullscreen()
            self.assertEqual(stage.btn_fullscreen.text(), "退出全屏")
            self.assertIn("退出全屏", stage.btn_fullscreen.accessibleName())
            self.assertIn((stage.btn_fullscreen, QAccessible.Event.NameChanged), events)

            events.clear()
            stage.exit_fullscreen()
            self.assertEqual(stage.btn_fullscreen.text(), "全屏")
            self.assertIn("全屏", stage.btn_fullscreen.accessibleName())
            self.assertNotIn("退出全屏", stage.btn_fullscreen.accessibleName())
            self.assertIn((stage.btn_fullscreen, QAccessible.Event.NameChanged), events)

            # closeEvent 从全屏态复位时同样同步 accessibleName 并通知 NameChanged
            stage.enter_fullscreen()
            events.clear()
            stage.close()
            self.assertEqual(stage.btn_fullscreen.text(), "全屏")
            self.assertIn("全屏", stage.btn_fullscreen.accessibleName())
            self.assertNotIn("退出全屏", stage.btn_fullscreen.accessibleName())
            self.assertIn((stage.btn_fullscreen, QAccessible.Event.NameChanged), events)

    def test_accessibility_announcements_without_stealing_focus(self) -> None:
        get_announcer().reset()
        stage = StageWindow("播报测试")
        stage.move(200, 200)
        self.addCleanup(self._cleanup_stage, stage)

        stage.show()
        stage.activateWindow()
        stage.reveal_hud_for_keyboard()
        QApplication.processEvents()
        self.assertIs(QApplication.focusWidget(), stage.btn_next_source)

        with _capture_a11y_events() as events:
            stage.update_status("一号房 · 60fps", "H.264")
            self.assertIn((stage.status_label, QAccessible.Event.DescriptionChanged), events)
            self.assertEqual(stage.status_label.accessibleDescription(), "一号房 · 60fps")
            self.assertIs(QApplication.focusWidget(), stage.btn_next_source)

            events.clear()
            stage.show_text("等待队友重新共享")
            self.assertIn((stage, QAccessible.Event.DescriptionChanged), events)
            self.assertEqual(stage.accessibleDescription(), "等待队友重新共享")
            self.assertIs(QApplication.focusWidget(), stage.btn_next_source)

            events.clear()
            stage.set_topmost(True)
            QApplication.processEvents()
            self.assertIn((stage.btn_topmost, QAccessible.Event.DescriptionChanged), events)
            self.assertIn("置顶", stage.btn_topmost.accessibleDescription())
            self.assertIs(stage.focusWidget(), stage.btn_next_source)

            events.clear()
            stage.enter_fullscreen()
            QApplication.processEvents()
            self.assertIn((stage, QAccessible.Event.DescriptionChanged), events)
            self.assertIn("全屏", stage.accessibleDescription())

            events.clear()
            stage.exit_fullscreen()
            QApplication.processEvents()
            self.assertIn((stage, QAccessible.Event.DescriptionChanged), events)
            self.assertIn("退出", stage.accessibleDescription())

            # 全部播报均为 polite（无 assertive Alert 抢断）
            self.assertNotIn(QAccessible.Event.Alert, [ev_type for _, ev_type in events])

    @staticmethod
    def _cleanup_stage(stage: StageWindow) -> None:
        stage.allow_close()
        stage.close()


class TestStageViewerAppIntegration(unittest.TestCase):
    def _make_app(
        self,
        *,
        channels: list[dict[str, str]] | None = None,
        stage_geometry: list[int] | None = None,
        config_path: str | None = None,
    ) -> ViewerApp:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = channels if channels is not None else []
        cfg["viewer"]["stage_geometry"] = stage_geometry
        app = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        if config_path is not None:
            app.controller._config_path = config_path
            app.controller._saver._path = config_path
        for win in (app.overlay, app.panel, app.stage):
            win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(self._cleanup_app, app)
        return app

    @staticmethod
    def _cleanup_app(app: ViewerApp) -> None:
        app.shutdown()
        app.stage.close()
        app.overlay.close()
        app.panel.close()

    def test_zero_copy_frame_sharing_idle_skip_fallback_and_placeholder(self) -> None:
        app = self._make_app(channels=[{"name": "一号房", "addr": "127.0.0.1:5700"}])
        ch = app.controller.active_channel
        self.assertIsNotNone(ch)
        assert ch is not None

        frame1 = np.full((180, 320, 3), 64, dtype=np.uint8)
        frame2 = np.full((180, 320, 3), 128, dtype=np.uint8)

        # 1. StageWindow 隐藏时，_render_active_frame 跳过舞台更新（零渲染开销）
        with patch.object(ch, "get_frame", return_value=(1, frame1)):
            app._render_active_frame(ch)
        self.assertIsNotNone(app.overlay.canvas.current_image())
        self.assertIsNone(app.stage.canvas.current_image())

        # 2. 打开 StageWindow 后，立即零拷贝复用 OverlayWindow.canvas.current_image()
        with patch.object(ch, "get_frame", return_value=(1, frame1)):
            app.open_stage_window()
        QApplication.processEvents()
        self.assertTrue(app.stage.isVisible())
        self.assertIs(app.stage.canvas.current_image(), app.overlay.canvas.current_image())

        # 3. 最小化 StageWindow 后，新帧同样跳过更新
        app.stage.showMinimized()
        QApplication.processEvents()
        with (
            patch.object(ch, "get_frame", return_value=(2, frame2)),
            patch.object(app.stage, "set_image") as mock_set_image,
            patch.object(app.stage, "show_frame") as mock_show_frame,
        ):
            app._render_active_frame(ch)
            mock_set_image.assert_not_called()
            mock_show_frame.assert_not_called()

        # 4. 恢复可见后，若 OverlayWindow.show_frame 失败则回退到 StageWindow.show_frame
        app.stage.showNormal()
        QApplication.processEvents()
        with (
            patch.object(ch, "get_frame", return_value=(3, frame2)),
            patch.object(app.overlay, "show_frame", return_value=False),
            patch.object(app.stage, "show_frame", wraps=app.stage.show_frame) as spy_fallback,
        ):
            app._render_active_frame(ch)
            spy_fallback.assert_called_once()
        self.assertTrue(app.stage.has_frame)

        # 5. frame is None 时镜像占位提示文案
        with patch.object(ch, "get_frame", return_value=(4, None)):
            app._render_active_frame(ch)
        self.assertFalse(app.stage.has_frame)
        self.assertIn("一号房", app.stage.canvas._placeholder)

    def test_entry_points_panel_overlay_double_click_and_hotkey(self) -> None:
        # 热键注册校验
        actions = {spec[4] for spec in HOTKEY_SPECS}
        self.assertIn("toggle_stage_fullscreen", actions)
        self.assertEqual(DEFAULT_HOTKEY_BINDINGS["toggle_stage_fullscreen"], "Ctrl+Alt+F")
        self.assertIn("toggle_stage_fullscreen", HOTKEY_ACTION_LABELS)

        app = self._make_app(channels=[{"name": "一号房", "addr": "127.0.0.1:5700"}])
        app.panel.show()
        app.overlay.show()
        QApplication.processEvents()

        # 面板头部的弹出按钮打开非全屏 StageWindow
        app.panel._popout_stage_btn.click()
        QApplication.processEvents()
        self.assertTrue(app.stage.isVisible())
        self.assertFalse(app.stage.is_fullscreen())

        # 双击 preview_canvas 进入全屏
        dbl_panel = QMouseEvent(
            QEvent.Type.MouseButtonDblClick,
            QPointF(60, 60),
            QPointF(60, 60),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(app.panel.preview_canvas, dbl_panel)
        QApplication.processEvents()
        self.assertTrue(app.stage.is_fullscreen())

        # 全局热键 toggle_stage_fullscreen 退出全屏
        app._dispatch_hotkey("toggle_stage_fullscreen")
        QApplication.processEvents()
        self.assertFalse(app.stage.is_fullscreen())

        # 悬浮窗在穿透开启时忽略双击
        app.overlay.set_click_through(True)
        dbl_ov_ct = QMouseEvent(
            QEvent.Type.MouseButtonDblClick,
            QPointF(50, 50),
            QPointF(50, 50),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(app.overlay.canvas, dbl_ov_ct)
        QApplication.processEvents()
        self.assertFalse(app.stage.is_fullscreen())

        # 悬浮窗在穿透关闭时双击进入全屏，且快捷工具栏包含「弹出」「全屏」按钮
        app.overlay.set_click_through(False)
        quick_texts = [b.text() for b in app.overlay._quick_box.findChildren(QPushButton)]
        self.assertIn("弹出", quick_texts)
        self.assertIn("全屏", quick_texts)

        dbl_ov = QMouseEvent(
            QEvent.Type.MouseButtonDblClick,
            QPointF(50, 50),
            QPointF(50, 50),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(app.overlay.canvas, dbl_ov)
        QApplication.processEvents()
        self.assertTrue(app.stage.is_fullscreen())

    def test_same_monitor_overlay_suppression_and_different_monitor_preservation(self) -> None:
        app = self._make_app(channels=[{"name": "一号房", "addr": "127.0.0.1:5700"}])
        app._sync_overlay_visibility()
        QApplication.processEvents()
        self.assertTrue(app.overlay.isVisible())

        scr1 = _FakeScreen(QRect(0, 0, 1920, 1080))
        scr2 = _FakeScreen(QRect(1920, 0, 1920, 1080))

        # 同屏全屏时自动隐藏 OverlayWindow，退出全屏后恢复
        with (
            patch.object(app.stage, "screen", return_value=scr1),
            patch.object(app.overlay, "screen", return_value=scr1),
        ):
            app.open_stage_fullscreen()
            QApplication.processEvents()
            self.assertTrue(app.stage.is_fullscreen())
            self.assertFalse(app.overlay.isVisible())
            self.assertTrue(app._overlay_suppressed_by_stage)

            # 期间调用 _sync_overlay_visibility 不得重新弹出悬浮窗
            app._sync_overlay_visibility()
            self.assertFalse(app.overlay.isVisible())

            # 退出全屏后恢复悬浮窗
            app.stage.exit_fullscreen()
            QApplication.processEvents()
            self.assertFalse(app._overlay_suppressed_by_stage)
            self.assertTrue(app.overlay.isVisible())

        # 不同显示器全屏时保持 OverlayWindow 可见
        with (
            patch.object(app.stage, "screen", return_value=scr2),
            patch.object(app.overlay, "screen", return_value=scr1),
        ):
            app.open_stage_fullscreen()
            QApplication.processEvents()
            self.assertTrue(app.stage.is_fullscreen())
            self.assertFalse(app._overlay_suppressed_by_stage)
            self.assertTrue(app.overlay.isVisible())

    def test_stage_close_keeps_app_running_and_shutdown_persists_geometry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            app = self._make_app(
                channels=[{"name": "一号房", "addr": "127.0.0.1:5700"}],
                config_path=cfg_path,
            )
            app.open_stage_window()
            app.stage.setGeometry(QRect(140, 90, 1280, 720))
            QApplication.processEvents()

            # 用户关闭 StageWindow 只隐藏舞台，不退出 ViewerApp 或断开频道
            app.stage.close()
            QApplication.processEvents()
            self.assertFalse(app.stage.isVisible())
            self.assertFalse(app._shutting_down)
            self.assertTrue(app.controller.running)
            self.assertEqual(len(app.controller.channels), 1)

            # ViewerApp 退出时落盘 stage_geometry 并干净关闭 StageWindow
            app.shutdown()
            self.assertEqual(app.controller.stage_geometry, (140, 90, 1280, 720))

            reloaded_cfg = load_config(cfg_path)
            ctrl2 = ViewerController(reloaded_cfg, auto_start_channels=False, config_path=cfg_path)
            self.addCleanup(ctrl2.shutdown)
            self.assertEqual(ctrl2.stage_geometry, (140, 90, 1280, 720))

    def test_overlay_win32_flags_unchanged_by_stage_integration(self) -> None:
        ov = OverlayWindow(
            "Win32 标志测试",
            on_open_stage=lambda: None,
            on_toggle_stage_fullscreen=lambda: None,
        )
        self.addCleanup(ov.close)
        flags = ov.windowFlags()
        self.assertTrue(bool(flags & Qt.WindowType.FramelessWindowHint))
        self.assertTrue(bool(flags & Qt.WindowType.WindowStaysOnTopHint))
        self.assertTrue(bool(flags & Qt.WindowType.Tool))
        self.assertTrue(bool(flags & Qt.WindowType.WindowDoesNotAcceptFocus))
        self.assertTrue(ov.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))

        # 确保未引入不必要的窗口位置偏移
        self.assertEqual(ov.pos(), QPoint(0, 0))
        _ = SimpleNamespace(ok=True)


if __name__ == "__main__":
    unittest.main()
