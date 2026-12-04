# -*- coding: utf-8 -*-
"""HotkeyManager 热键规格与安全启停生命周期测试。"""

import ctypes
import unittest
from unittest.mock import MagicMock, patch

from cooppeek.viewer.hotkeys import HOTKEY_SPECS, HotkeyManager


class TestHotkeyManager(unittest.TestCase):
    def test_hotkey_specs_unique_ids(self) -> None:
        ids = [spec[0] for spec in HOTKEY_SPECS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(ids), 6)

    def test_start_and_stop_lifecycle_without_real_win32(self) -> None:
        fake_user32 = MagicMock()
        fake_user32.RegisterHotKey.return_value = 1
        fake_user32.UnregisterHotKey.return_value = 1
        fake_user32.PostThreadMessageW.return_value = 1
        fake_user32.GetMessageW.return_value = 0

        fake_kernel32 = MagicMock()
        fake_kernel32.GetCurrentThreadId.return_value = 9999

        ready_events: list[tuple[set[str], list[str]]] = []
        with (
            patch.object(ctypes.windll, "user32", fake_user32),
            patch.object(ctypes.windll, "kernel32", fake_kernel32),
        ):
            mgr = HotkeyManager(
                dispatch=lambda _act: None,
                on_ready=lambda reg, fail: ready_events.append((reg, fail)),
            )
            mgr.start()
            mgr.stop()
            self.assertEqual(len(ready_events), 1)
            self.assertEqual(len(ready_events[0][0]), len(HOTKEY_SPECS))
            self.assertEqual(ready_events[0][1], [])


if __name__ == "__main__":
    unittest.main()
