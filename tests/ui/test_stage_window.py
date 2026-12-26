# -*- coding: utf-8 -*-
"""StageWindow 独立可缩放/全屏窗口、零拷贝帧共享、悬停 HUD 与同屏悬浮窗抑制测试。"""

from __future__ import annotations

import copy
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from cooppeek.core.config import load_config
from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.ui.overlay import OverlayWindow
from cooppeek.ui.stage_window import STAGE_MIN_H, STAGE_MIN_W, StageWindow, clamp_stage_geometry
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.viewer.controller import WIDTH_MAX, ViewerController
from cooppeek.viewer.hotkeys import DEFAULT_HOTKEY_BINDINGS, HOTKEY_ACTION_LABELS, HOTKEY_SPECS


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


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
