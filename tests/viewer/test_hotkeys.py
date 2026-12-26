# -*- coding: utf-8 -*-
"""HotkeyManager 热键规格与安全启停生命周期测试。"""

import ctypes
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from cooppeek.viewer.hotkeys import (
    DEFAULT_HOTKEY_BINDINGS,
    HOTKEY_ACTION_LABELS,
    HOTKEY_SPECS,
    HotkeyManager,
    parse_hotkey_string,
    resolve_hotkey_specs,
)


class TestHotkeyManager(unittest.TestCase):
    def test_hotkey_specs_unique_ids(self) -> None:
        ids = [spec[0] for spec in HOTKEY_SPECS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(ids), 9)
        by_action = {spec[4]: spec for spec in HOTKEY_SPECS}
        self.assertIn("toggle_overlay", by_action)
        self.assertIn("toggle_stage_fullscreen", by_action)
        self.assertEqual(by_action["toggle_stage_fullscreen"][0], 8)
        self.assertIn("toggle_share", by_action)
        self.assertEqual(by_action["toggle_share"][0], 9)
        self.assertEqual(by_action["toggle_share"][2], 0x53)
        self.assertEqual(by_action["toggle_share"][3], "Ctrl+Alt+S")
        self.assertIn("toggle_share", HOTKEY_ACTION_LABELS)

    def test_parse_hotkey_string_valid_and_invalid(self) -> None:
        mods, vk, label = parse_hotkey_string("alt + ctrl + x")
        self.assertEqual(label, "Ctrl+Alt+X")
        self.assertEqual(vk, ord("X"))
        self.assertTrue(mods & 0x4000)

        _m2, vk2, label2 = parse_hotkey_string("ctrl+shift+f9")
        self.assertEqual(label2, "Ctrl+Shift+F9")
        self.assertEqual(vk2, 0x78)

        _m3, vk3, label3 = parse_hotkey_string("Alt+Left")
        self.assertEqual(label3, "Alt+←")
        self.assertEqual(vk3, 0x25)

        for bad in ("", "X", "Ctrl+", "Ctrl+Alt", "Ctrl+Alt+UnknownKey", "Ctrl+A+B", "Ctrl+F13"):
            with self.assertRaises(ValueError, msg="expected ValueError for %r" % (bad,)):
                parse_hotkey_string(bad)

    def test_resolve_hotkey_specs_overrides_and_fallbacks(self) -> None:
        specs = resolve_hotkey_specs(
            {
                "toggle_overlay": "Ctrl+Shift+H",
                "toggle_panel": "invalid_key",
                "prev_channel": "Ctrl+Shift+H",  # duplicate with toggle_overlay if earlier
            }
        )
        by_action = {act: (mods, vk, label) for _id, mods, vk, label, act in specs}
        self.assertEqual(by_action["prev_channel"][2], "Ctrl+Shift+H")
        # toggle_overlay collides with prev_channel -> falls back to default Ctrl+Alt+O
        self.assertEqual(by_action["toggle_overlay"][2], DEFAULT_HOTKEY_BINDINGS["toggle_overlay"])
        # invalid toggle_panel -> falls back to default
        self.assertEqual(by_action["toggle_panel"][2], DEFAULT_HOTKEY_BINDINGS["toggle_panel"])

    def test_resolve_hotkey_specs_empty_string_skips_registration(self) -> None:
        specs = resolve_hotkey_specs(
            {
                "toggle_share": "",
                "toggle_overlay": "   ",
                # 已解绑动作的默认按键可被其他动作复用而不冲突
                "toggle_panel": "Ctrl+Alt+S",
            }
        )
        by_action = {act: label for _id, _m, _vk, label, act in specs}
        self.assertNotIn("toggle_share", by_action)
        self.assertNotIn("toggle_overlay", by_action)
        self.assertEqual(by_action["toggle_panel"], "Ctrl+Alt+S")
        # 未指定的动作仍保留默认值
        self.assertEqual(by_action["prev_channel"], DEFAULT_HOTKEY_BINDINGS["prev_channel"])

    def test_non_windows_start_and_reload_are_safe_noops(self) -> None:
        with patch.object(sys, "platform", "linux"):
            mgr = HotkeyManager(dispatch=lambda _act: None)
            mgr.start()
            self.assertIsNone(mgr._thread)
            mgr.reload({"toggle_overlay": "Ctrl+Shift+O"})
            self.assertIsNone(mgr._thread)
            by_action = {act: label for _id, _m, _vk, label, act in mgr.specs}
            self.assertEqual(by_action["toggle_overlay"], "Ctrl+Shift+O")

    def test_start_and_stop_lifecycle_without_real_win32(self) -> None:
        fake_user32 = MagicMock()
        fake_user32.RegisterHotKey.return_value = 1
        fake_user32.UnregisterHotKey.return_value = 1
        fake_user32.PostThreadMessageW.return_value = 1
        fake_user32.GetMessageW.return_value = 0

        fake_kernel32 = MagicMock()
        fake_kernel32.GetCurrentThreadId.return_value = 9999

        ready_events: list[tuple[set[str], list[str]]] = []
        fake_windll = SimpleNamespace(user32=fake_user32, kernel32=fake_kernel32)
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(ctypes, "windll", fake_windll, create=True),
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

    def test_reload_restarts_listener_and_reports_conflicts(self) -> None:
        import threading

        fake_user32 = MagicMock()
        # Simulate conflict on hotkey id 7 (toggle_overlay)
        fake_user32.RegisterHotKey.side_effect = lambda _hwnd, hk_id, _m, _vk: (
            0 if hk_id == 7 else 1
        )
        fake_user32.UnregisterHotKey.return_value = 1
        fake_user32.PostThreadMessageW.return_value = 1
        fake_user32.GetMessageW.return_value = 0

        fake_kernel32 = MagicMock()
        fake_kernel32.GetCurrentThreadId.return_value = 4321

        ready_events: list[tuple[set[str], list[str]]] = []
        first_ready = threading.Event()
        second_ready = threading.Event()

        def _on_ready(reg: set[str], fail: list[str]) -> None:
            ready_events.append((reg, fail))
            if len(ready_events) == 1:
                first_ready.set()
            elif len(ready_events) >= 2:
                second_ready.set()

        fake_windll = SimpleNamespace(user32=fake_user32, kernel32=fake_kernel32)
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(ctypes, "windll", fake_windll, create=True),
        ):
            mgr = HotkeyManager(
                dispatch=lambda _act: None,
                on_ready=_on_ready,
            )
            mgr.start()
            self.assertTrue(first_ready.wait(timeout=2.0))
            mgr.reload({"toggle_overlay": "Ctrl+Shift+O"})
            self.assertTrue(second_ready.wait(timeout=2.0))
            mgr.stop()

        self.assertEqual(len(ready_events), 2)
        self.assertEqual(ready_events[0][1], ["Ctrl+Alt+O"])
        self.assertEqual(ready_events[1][1], ["Ctrl+Shift+O"])


if __name__ == "__main__":
    unittest.main()
