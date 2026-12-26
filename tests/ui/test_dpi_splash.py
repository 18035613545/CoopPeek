# -*- coding: utf-8 -*-
"""DPI 交接（ctypes.c_int.value 取值与上下文复查）与 PySide6 启动屏测试。"""

import sys
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from cooppeek.ui.bootstrap import notify_gui_crash, splash_session
from cooppeek.ui.dpi import hand_over_to_qt, process_dpi_awareness
from cooppeek.ui.splash import SplashWindow
from cooppeek.ui.viewer_app import ensure_qt_app, find_app_icon


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


class TestDpiAndSplash(unittest.TestCase):
    def test_process_dpi_awareness_returns_known_label_or_none(self) -> None:
        val = process_dpi_awareness()
        self.assertIn(val, (None, "UNAWARE", "SYSTEM_AWARE", "PER_MONITOR"))

    def test_hand_over_checks_context_not_just_return_bool(self) -> None:
        warns: list[str] = []
        with (
            patch("cooppeek.ui.dpi.declared_per_monitor_v2", return_value=False),
            patch("cooppeek.ui.dpi.enable_dpi_awareness", return_value=True),
            patch("cooppeek.ui.dpi.process_dpi_awareness", return_value="PER_MONITOR"),
        ):
            ok = hand_over_to_qt(warn_log=warns.append)
        self.assertFalse(ok)
        self.assertEqual(len(warns), 1)
        self.assertIn("PER_MONITOR", warns[0])

    def test_splash_window_lifecycle_scoped_style_and_brand_card(self) -> None:
        sp = SplashWindow("测试启动中…")
        self.addCleanup(sp.finish)
        self.assertEqual(sp.objectName(), "splash-window")
        self.assertIn("QWidget#splash-window", sp.styleSheet())
        img = QImage(sp.size(), QImage.Format.Format_ARGB32)
        sp.render(img)
        self.assertFalse(img.isNull())
        sp.set_status("加载完成")
        self.assertEqual(sp._status.text(), "加载完成")

    def test_ensure_qt_app_sets_app_window_icon(self) -> None:
        self.assertIsNotNone(find_app_icon())
        app = ensure_qt_app([])
        self.assertFalse(app.windowIcon().isNull())

    def test_notify_gui_crash_with_qapplication(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QMessageBox

        captured: list[QMessageBox] = []

        def _fake_exec(box: QMessageBox) -> int:
            captured.append(box)
            return int(QMessageBox.StandardButton.Ok)

        with patch.object(QMessageBox, "exec", new=_fake_exec):
            notify_gui_crash("崩溃标题", "崩溃详情 <b>raw</b>")
        self.assertEqual(len(captured), 1)
        box = captured[0]
        self.assertEqual(box.icon(), QMessageBox.Icon.Critical)
        self.assertEqual(box.windowTitle(), "崩溃标题")
        self.assertEqual(box.textFormat(), Qt.TextFormat.PlainText)
        self.assertEqual(box.text(), "崩溃详情 <b>raw</b>")

    def test_notify_gui_crash_without_qapplication(self) -> None:
        from PySide6.QtWidgets import QMessageBox

        with (
            patch("PySide6.QtWidgets.QApplication.instance", return_value=None),
            patch.object(QMessageBox, "exec", autospec=True) as mock_exec,
        ):
            notify_gui_crash("崩溃标题", "崩溃详情")
        mock_exec.assert_not_called()

    def test_splash_session_disabled_skips_qt_imports(self) -> None:
        # 将两个 Qt 模块置为 None，任何惰性导入都会立即触发 ModuleNotFoundError
        with (
            patch.dict(
                sys.modules,
                {"cooppeek.ui.splash": None, "cooppeek.ui.viewer_app": None},
            ),
            splash_session(["cooppeek-host"], "测试", enabled=False) as sp,
        ):
            self.assertIsNone(sp)

    def test_splash_session_ignore_init_error_logs_debug_and_yields_none(self) -> None:
        fake_logger = MagicMock()
        fake_viewer_app = MagicMock()
        fake_viewer_app.ensure_qt_app.side_effect = RuntimeError("init boom")
        with (
            patch.dict(sys.modules, {"cooppeek.ui.viewer_app": fake_viewer_app}),
            patch("cooppeek.ui.bootstrap.get_logger", return_value=fake_logger),
            splash_session(
                ["cooppeek-host"], "启动中…", enabled=True, ignore_init_error=True
            ) as sp,
        ):
            self.assertIsNone(sp)
        fake_logger.debug.assert_called_once()
        self.assertTrue(fake_logger.debug.call_args.kwargs.get("exc_info"))

    def test_splash_session_propagates_init_error_by_default(self) -> None:
        fake_viewer_app = MagicMock()
        fake_viewer_app.ensure_qt_app.side_effect = RuntimeError("init boom")
        with (
            patch.dict(sys.modules, {"cooppeek.ui.viewer_app": fake_viewer_app}),
            self.assertRaisesRegex(RuntimeError, "init boom"),
            splash_session(["cooppeek-viewer"], "启动中…"),
        ):
            pass

    def test_splash_session_finishes_on_base_exception_only(self) -> None:
        fake_splash = MagicMock()
        fake_splash_mod = MagicMock(SplashWindow=MagicMock(return_value=fake_splash))
        fake_viewer_app = MagicMock()
        with (
            patch.dict(
                sys.modules,
                {
                    "cooppeek.ui.splash": fake_splash_mod,
                    "cooppeek.ui.viewer_app": fake_viewer_app,
                },
            ),
            self.assertRaises(KeyboardInterrupt),
            splash_session(["cooppeek-viewer"], "加载中…") as sp,
        ):
            self.assertIs(sp, fake_splash)
            fake_splash.show.assert_called_once_with()
            fake_splash.set_status.assert_called_once_with("加载中…")
            raise KeyboardInterrupt
        fake_splash.finish.assert_called_once_with()

        # 正常退出不应重复调用 finish()（由 run_host_gui / ViewerApp.run 负责）
        fake_splash.reset_mock()
        with (
            patch.dict(
                sys.modules,
                {
                    "cooppeek.ui.splash": fake_splash_mod,
                    "cooppeek.ui.viewer_app": fake_viewer_app,
                },
            ),
            splash_session(["cooppeek-viewer"], "加载中…") as sp,
        ):
            self.assertIs(sp, fake_splash)
        fake_splash.finish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
