# -*- coding: utf-8 -*-
"""点值排版、Windows 系统文本缩放读取、200% 缩放无裁剪与 640px 紧凑重排测试。"""

from __future__ import annotations

import re
import sys
import types
import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QBoxLayout, QLabel, QWidget

from cooppeek.protocol.messages import RoomMember
from cooppeek.ui import tokens as T
from cooppeek.ui.dpi import read_os_text_scale_factor
from cooppeek.ui.host_console import HostConsoleWindow
from cooppeek.ui.overlay import OverlayWindow
from cooppeek.ui.splash import SplashWindow
from cooppeek.ui.theme import apply_theme, build_qss, scaled_pt
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import ChannelRailButton, StatusBarMessage
from cooppeek.viewer.channel import ChannelSnapshot


def setUpModule() -> None:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    apply_theme(app, text_scale=1.0)


def _fake_snapshot(
    name: str = "周末开黑小队", addr: str = "frp.example.com:20001"
) -> ChannelSnapshot:
    return ChannelSnapshot(
        name=name,
        addr=addr,
        status="receiving",
        auth_msg="",
        fps=60.0,
        latency_ms=16.0,
        latency_p50=15.0,
        latency_p95=24.0,
        video_mode=True,
        codec_name="H.264",
        watch_source="peer:2",
        sharing=False,
        backlog_ms=0.0,
        drop_pct=0.0,
        room_name=name,
    )


def _fake_members() -> list[RoomMember]:
    return [
        RoomMember(
            id="peer:2",
            name="小明很长的队友名字",
            addr="10.0.0.7",
            sharing=True,
            watching="local",
            stale=False,
        ),
        RoomMember(
            id="viewer:3",
            name="小红二号位",
            addr="10.0.0.9",
            sharing=False,
            watching="peer:2",
            stale=False,
        ),
    ]


class TestPointTypographyAndOsScale(unittest.TestCase):
    def tearDown(self) -> None:
        app = QApplication.instance()
        if isinstance(app, QApplication):
            apply_theme(app, text_scale=1.0)

    def test_point_tokens_and_legacy_tokens_coexist(self) -> None:
        self.assertGreater(T.FS_DISPLAY_PT, T.FS_TITLE_PT)
        self.assertGreater(T.FS_TITLE_PT, T.FS_HEADING_PT)
        self.assertGreater(T.FS_HEADING_PT, T.FS_BODY_PT)
        self.assertGreater(T.FS_BODY_PT, T.FS_SMALL_PT)
        self.assertGreater(T.FS_SMALL_PT, T.FS_TINY_PT)
        # 保留既有像素阶梯常量兼容既有测试
        self.assertEqual(T.FS_BODY, 12)
        self.assertEqual(T.FS_DISPLAY, 18)

    def test_build_qss_uses_pt_only_and_scales_with_os_text_scale(self) -> None:
        for scale in (1.0, 1.5, 2.0):
            with patch("cooppeek.ui.dpi.read_os_text_scale_factor", return_value=scale):
                qss = build_qss()
            self.assertIsNone(
                re.search(r"font-size\s*:\s*[^;]*px", qss, flags=re.IGNORECASE),
                "scale=%.1f 时 QSS 仍包含 px 字号" % scale,
            )
            self.assertRegex(qss, r"font-size\s*:\s*\d+(?:\.\d+)?pt;")
            expected_body = f"{scaled_pt(T.FS_BODY_PT, scale):.2f}".rstrip("0").rstrip(".") + "pt"
            self.assertIn(f"font-size: {expected_body};", qss)

    def test_apply_theme_sets_point_size_font_from_os_scale(self) -> None:
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        with patch("cooppeek.ui.dpi.read_os_text_scale_factor", return_value=2.0):
            apply_theme(app)
        font = app.font()
        self.assertGreater(font.pointSizeF(), 0.0)
        self.assertAlmostEqual(font.pointSizeF(), scaled_pt(T.FS_BODY_PT, 2.0), places=2)
        self.assertIsNone(re.search(r"font-size\s*:\s*[^;]*px", app.styleSheet()))

    def test_read_os_text_scale_factor_non_windows_and_registry_clamping(self) -> None:
        with patch.object(sys, "platform", "linux"):
            self.assertEqual(read_os_text_scale_factor(), 1.0)

        def _make_fake_winreg(value: object | Exception) -> types.ModuleType:
            mod = types.ModuleType("winreg")
            mod.HKEY_CURRENT_USER = 0x80000001  # type: ignore[attr-defined]

            class _FakeKey:
                def __enter__(self) -> _FakeKey:
                    return self

                def __exit__(self, *_args: object) -> None:
                    return None

            def _open_key(_hive: object, _subkey: str) -> _FakeKey:
                if isinstance(value, FileNotFoundError):
                    raise value
                return _FakeKey()

            def _query_value(_key: object, _name: str) -> tuple[object, int]:
                if isinstance(value, Exception):
                    raise value
                return value, 4

            mod.OpenKey = _open_key  # type: ignore[attr-defined]
            mod.QueryValueEx = _query_value  # type: ignore[attr-defined]
            return mod

        cases: tuple[tuple[object | Exception, float], ...] = (
            (100, 1.0),
            (150, 1.5),
            (200, 2.0),
            (225, 2.0),
            (75, 1.0),
            (0, 1.0),
            (FileNotFoundError("missing"), 1.0),
            (OSError("denied"), 1.0),
        )
        for raw, expected in cases:
            with (
                self.subTest(raw=raw),
                patch.object(sys, "platform", "win32"),
                patch.dict(sys.modules, {"winreg": _make_fake_winreg(raw)}),
            ):
                self.assertAlmostEqual(read_os_text_scale_factor(), expected, places=3)


class TestScaledAndCompactLayouts(unittest.TestCase):
    def tearDown(self) -> None:
        app = QApplication.instance()
        if isinstance(app, QApplication):
            apply_theme(app, text_scale=1.0)

    def _assert_visible_labels_not_clipped(self, root: QWidget) -> None:
        checked = 0
        for lbl in root.findChildren(QLabel):
            if not lbl.isVisibleTo(root):
                continue
            if not lbl.text().strip():
                continue
            fm_h = lbl.fontMetrics().height()
            self.assertGreaterEqual(
                lbl.height(),
                fm_h,
                "标签 %r (role=%r) 高度 %d < fontMetrics.height() %d"
                % (lbl.text()[:24], lbl.property("role"), lbl.height(), fm_h),
            )
            checked += 1
        self.assertGreater(checked, 0)

    def test_200_percent_scale_across_windows_and_widgets(self) -> None:
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        with patch("cooppeek.ui.dpi.read_os_text_scale_factor", return_value=2.0):
            apply_theme(app)

            # 1. SplashWindow（无图矢量卡片回退 + 200% 文本缩放）
            with patch("cooppeek.ui.splash.find_splash_image", return_value=None):
                sp = SplashWindow("正在初始化高缩放界面…")
            sp.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            self.addCleanup(sp.close)
            sp.show()
            QApplication.processEvents()
            self.assertGreaterEqual(sp.width(), 420)
            self.assertGreaterEqual(sp.height(), 220)
            self._assert_visible_labels_not_clipped(sp)

            # 2. ChannelRailButton（布局驱动 + resizeEvent 锚定圆点/角标 + 保留无障碍名）
            rail_btn = ChannelRailButton(
                "周末开黑", tooltip="周末开黑", status="auth", active=True, auth_required=True
            )
            rail_btn.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            self.addCleanup(rail_btn.close)
            rail_btn.show()
            QApplication.processEvents()
            self.assertIsNotNone(rail_btn.layout())
            self.assertIn("周末开黑", rail_btn.accessibleName())
            self.assertIn("需要登录", rail_btn._btn.accessibleName())
            self.assertGreaterEqual(rail_btn._btn.height(), rail_btn._btn.fontMetrics().height())
            self.assertLessEqual(rail_btn._dot.geometry().right(), rail_btn.width())
            self.assertLessEqual(rail_btn._dot.geometry().bottom(), rail_btn.height())
            self.assertLessEqual(rail_btn._auth_badge.geometry().right(), rail_btn.width())
            self.assertLessEqual(rail_btn._auth_badge.geometry().bottom(), rail_btn.height())
            self._assert_visible_labels_not_clipped(rail_btn)

            # 3. OverlayWindow（HUD 条随 200% 文本扩展）
            ov = OverlayWindow(
                "等待画面…",
                on_toggle_panel=lambda: None,
                on_next_source=lambda: None,
                on_toggle_click_through=lambda: None,
            )
            ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            self.addCleanup(ov.close)
            ov.set_display_width(480)
            ov.show_frame(np.zeros((270, 480, 3), dtype=np.uint8))
            ov.update_status("周末开黑 · 小明 · 60fps · 16ms", "H.264")
            ov.show()
            QApplication.processEvents()
            self.assertGreaterEqual(ov.hud_bar.height(), ov.status_label.fontMetrics().height())
            self._assert_visible_labels_not_clipped(ov)

            # 4. HostConsoleWindow（200% 文本缩放 + 状态栏/日志框随字体扩展）
            host = HostConsoleWindow(runtime=None, monitors=["0: 全部屏幕 (1920x1080)"])
            host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            self.addCleanup(host.close)
            host.show()
            QApplication.processEvents()
            self.assertGreaterEqual(
                host._log_view.minimumHeight(), host._log_view.fontMetrics().lineSpacing() * 4
            )
            self.assertGreaterEqual(
                host._frp_paste_in.minimumHeight(),
                host._frp_paste_in.fontMetrics().lineSpacing() * 4,
            )
            self.assertIsInstance(host._status_lbl, StatusBarMessage)
            self.assertEqual(host._status_lbl.accessibleName(), "就绪")
            self._assert_visible_labels_not_clipped(host)

            # 5. ViewerPanelWindow（640x420 紧凑窗口 + 200% 文本缩放）
            panel = ViewerPanelWindow()
            panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            self.addCleanup(panel.close)
            panel.set_channels([_fake_snapshot()], 0)
            panel.set_room("周末开黑小队", _fake_members(), "peer:2")
            panel.show()
            panel.resize(640, 420)
            QApplication.processEvents()
            self.assertEqual(
                panel._sb_scroll.horizontalScrollBarPolicy(),
                Qt.ScrollBarPolicy.ScrollBarAsNeeded,
            )
            self.assertGreater(panel._sidebar.width(), T.SIDEBAR_W_COMPACT)
            self._assert_visible_labels_not_clipped(panel)

    def test_host_console_compact_640x480_reflow_and_nav_reachability(self) -> None:
        host = HostConsoleWindow(runtime=None, monitors=["0: 全部屏幕 (1920x1080)"])
        host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(host.close)

        self.assertEqual(host.minimumWidth(), 640)
        self.assertEqual(host.minimumHeight(), 480)

        host.show()
        host.resize(960, 680)
        QApplication.processEvents()
        self.assertEqual(host._body_lay.direction(), QBoxLayout.Direction.LeftToRight)
        self.assertEqual(host._nav_lay.direction(), QBoxLayout.Direction.TopToBottom)
        for row in host._responsive_rows:
            self.assertEqual(row.direction(), QBoxLayout.Direction.LeftToRight)

        host.resize(640, 480)
        QApplication.processEvents()
        self.assertEqual(host.width(), 640)
        self.assertEqual(host.height(), 480)
        self.assertEqual(host._body_lay.direction(), QBoxLayout.Direction.TopToBottom)
        self.assertEqual(host._nav_lay.direction(), QBoxLayout.Direction.LeftToRight)
        for row in host._responsive_rows:
            self.assertEqual(row.direction(), QBoxLayout.Direction.TopToBottom)

        # 五个导航页签与诊断/关于按钮均可见、可聚焦且可点击切换
        self.assertEqual(len(host._nav_buttons), 5)
        for idx, btn in enumerate(host._nav_buttons):
            self.assertTrue(btn.isVisibleTo(host))
            self.assertNotEqual(btn.focusPolicy(), Qt.FocusPolicy.NoFocus)
            btn.click()
            self.assertEqual(host._stack.currentIndex(), idx)
        self.assertTrue(host._diag_btn.isVisibleTo(host))
        self.assertTrue(host._about_btn.isVisibleTo(host))


if __name__ == "__main__":
    unittest.main()
