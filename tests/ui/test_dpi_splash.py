# -*- coding: utf-8 -*-
"""DPI 交接（ctypes.c_int.value 取值与上下文复查）与 PySide6 启动屏测试。"""

import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from cooppeek.ui.dpi import hand_over_to_qt, process_dpi_awareness
from cooppeek.ui.splash import SplashWindow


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

    def test_splash_window_lifecycle(self) -> None:
        sp = SplashWindow("测试启动中…")
        sp.set_status("加载完成")
        self.assertEqual(sp._status.text(), "加载完成")
        sp.finish()


if __name__ == "__main__":
    unittest.main()
