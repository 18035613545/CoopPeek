# -*- coding: utf-8 -*-
"""测试 cooppeek.media.windows：Win32 窗口枚举过滤、实时矩形查询状态与缩略图缩放。"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np

from cooppeek.media import windows


class _FakeWin32Env:
    """模拟 Win32 user32/dwmapi/kernel32 API，用于在任意平台验证窗口过滤与状态机。"""

    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.entries = {int(e["hwnd"]): e for e in entries}
        self.user32 = MagicMock()
        self.dwmapi = MagicMock()
        self.kernel32 = MagicMock()
        self._wire()

    def _wire(self) -> None:
        def _enum_windows(cb: Any, _lparam: int) -> int:
            for hwnd in self.entries:
                if not cb(hwnd, 0):
                    break
            return 1

        def _is_window(hwnd_p: Any) -> int:
            hwnd = int(hwnd_p.value if hasattr(hwnd_p, "value") else hwnd_p)
            e = self.entries.get(hwnd)
            return 1 if (e is not None and not e.get("closed", False)) else 0

        def _is_visible(hwnd_p: Any) -> int:
            hwnd = int(hwnd_p.value if hasattr(hwnd_p, "value") else hwnd_p)
            e = self.entries.get(hwnd)
            return 1 if (e is not None and e.get("visible", True)) else 0

        def _is_iconic(hwnd_p: Any) -> int:
            hwnd = int(hwnd_p.value if hasattr(hwnd_p, "value") else hwnd_p)
            e = self.entries.get(hwnd)
            return 1 if (e is not None and e.get("minimized", False)) else 0

        def _get_text_len(hwnd_p: Any) -> int:
            hwnd = int(hwnd_p.value if hasattr(hwnd_p, "value") else hwnd_p)
            e = self.entries.get(hwnd)
            return len(str(e.get("title", ""))) if e is not None else 0

        def _get_text(hwnd_p: Any, buf: Any, max_len: int) -> int:
            hwnd = int(hwnd_p.value if hasattr(hwnd_p, "value") else hwnd_p)
            e = self.entries.get(hwnd)
            title = str(e.get("title", "")) if e is not None else ""
            text = title[: max(0, max_len - 1)]
            buf.value = text
            return len(text)

        def _get_class(hwnd_p: Any, buf: Any, max_len: int) -> int:
            hwnd = int(hwnd_p.value if hasattr(hwnd_p, "value") else hwnd_p)
            e = self.entries.get(hwnd)
            cls = str(e.get("class_name", "AppClass")) if e is not None else ""
            text = cls[: max(0, max_len - 1)]
            buf.value = text
            return len(text)

        def _get_window_long(hwnd_p: Any, _idx: int) -> int:
            hwnd = int(hwnd_p.value if hasattr(hwnd_p, "value") else hwnd_p)
            e = self.entries.get(hwnd)
            return int(e.get("ex_style", 0)) if e is not None else 0

        def _get_window(hwnd_p: Any, _cmd: int) -> int:
            hwnd = int(hwnd_p.value if hasattr(hwnd_p, "value") else hwnd_p)
            e = self.entries.get(hwnd)
            return int(e.get("owner", 0)) if e is not None else 0

        def _get_window_rect(hwnd_p: Any, rect_ptr: Any) -> int:
            hwnd = int(hwnd_p.value if hasattr(hwnd_p, "value") else hwnd_p)
            e = self.entries.get(hwnd)
            if e is None or "rect" not in e:
                return 0
            r = e["rect"]
            rect_obj = ctypes.cast(rect_ptr, ctypes.POINTER(wt.RECT)).contents
            rect_obj.left = int(r[0])
            rect_obj.top = int(r[1])
            rect_obj.right = int(r[2])
            rect_obj.bottom = int(r[3])
            return 1

        def _get_pid(hwnd_p: Any, pid_ptr: Any) -> int:
            hwnd = int(hwnd_p.value if hasattr(hwnd_p, "value") else hwnd_p)
            e = self.entries.get(hwnd)
            pid = int(e.get("pid", 1000)) if e is not None else 0
            ctypes.cast(pid_ptr, ctypes.POINTER(wt.DWORD)).contents.value = pid
            return 1

        def _dwm_get_attr(hwnd_p: Any, attr_p: Any, out_ptr: Any, _size: int) -> int:
            hwnd = int(hwnd_p.value if hasattr(hwnd_p, "value") else hwnd_p)
            attr = int(attr_p.value if hasattr(attr_p, "value") else attr_p)
            e = self.entries.get(hwnd)
            if e is None:
                return -1
            if attr == windows._DWMWA_CLOAKED:
                val = 1 if e.get("cloaked", False) else 0
                ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_int)).contents.value = val
                return 0
            if attr == windows._DWMWA_EXTENDED_FRAME_BOUNDS and "dwm_rect" in e:
                r = e["dwm_rect"]
                rect_obj = ctypes.cast(out_ptr, ctypes.POINTER(wt.RECT)).contents
                rect_obj.left = int(r[0])
                rect_obj.top = int(r[1])
                rect_obj.right = int(r[2])
                rect_obj.bottom = int(r[3])
                return 0
            return -1

        self.user32.EnumWindows.side_effect = _enum_windows
        self.user32.IsWindow.side_effect = _is_window
        self.user32.IsWindowVisible.side_effect = _is_visible
        self.user32.IsIconic.side_effect = _is_iconic
        self.user32.GetWindowTextLengthW.side_effect = _get_text_len
        self.user32.GetWindowTextW.side_effect = _get_text
        self.user32.GetClassNameW.side_effect = _get_class
        self.user32.GetWindowLongW.side_effect = _get_window_long
        self.user32.GetWindow.side_effect = _get_window
        self.user32.GetWindowRect.side_effect = _get_window_rect
        self.user32.GetWindowThreadProcessId.side_effect = _get_pid
        self.dwmapi.DwmGetWindowAttribute.side_effect = _dwm_get_attr


class WindowEnumAndBoundsTests(unittest.TestCase):
    def test_resize_thumbnail_aspect_ratio_and_empty_input(self) -> None:
        self.assertIsNone(windows.resize_thumbnail(None))
        empty = np.zeros((0, 0, 3), dtype=np.uint8)
        self.assertIsNone(windows.resize_thumbnail(empty))

        img = np.full((1080, 1920, 3), 100, dtype=np.uint8)
        thumb = windows.resize_thumbnail(img, max_w=320, max_h=180)
        self.assertIsNotNone(thumb)
        assert thumb is not None
        self.assertEqual((thumb.shape[1], thumb.shape[0]), (320, 180))

        small = np.full((80, 120, 3), 50, dtype=np.uint8)
        thumb_small = windows.resize_thumbnail(small, max_w=320, max_h=180)
        self.assertIsNotNone(thumb_small)
        assert thumb_small is not None
        self.assertEqual((thumb_small.shape[1], thumb_small.shape[0]), (120, 80))

    def test_list_capturable_windows_filters_cloaked_zero_size_and_system_classes(self) -> None:
        fake = _FakeWin32Env(
            [
                {
                    "hwnd": 101,
                    "title": "Apex Legends",
                    "pid": 2001,
                    "rect": (0, 0, 1920, 1080),
                    "dwm_rect": (10, 20, 1910, 1060),
                },
                {
                    "hwnd": 102,
                    "title": "Cloaked UWP",
                    "pid": 2002,
                    "cloaked": True,
                    "rect": (0, 0, 800, 600),
                },
                {
                    "hwnd": 103,
                    "title": "Zero Size",
                    "pid": 2003,
                    "rect": (100, 100, 100, 100),
                },
                {
                    "hwnd": 104,
                    "title": "Program Manager",
                    "class_name": "Progman",
                    "pid": 2004,
                    "rect": (0, 0, 1920, 1080),
                },
                {
                    "hwnd": 105,
                    "title": "Tool Overlay",
                    "ex_style": windows._WS_EX_TOOLWINDOW,
                    "pid": 2005,
                    "rect": (0, 0, 400, 300),
                },
                {
                    "hwnd": 106,
                    "title": "Self Window",
                    "pid": 9999,
                    "rect": (0, 0, 800, 600),
                },
                {
                    "hwnd": 107,
                    "title": "Minimized Game",
                    "pid": 2007,
                    "minimized": True,
                    "rect": (-32000, -32000, -31840, -31972),
                },
            ]
        )
        with (
            patch.object(windows.sys, "platform", "win32"),
            patch.object(
                ctypes,
                "WINFUNCTYPE",
                side_effect=lambda *_args: lambda fn: fn,
                create=True,
            ),
            patch.object(
                windows,
                "_get_win32_dlls",
                return_value=(fake.user32, fake.dwmapi, fake.kernel32),
            ),
            patch.object(windows.os, "getpid", return_value=9999),
            patch.object(
                windows,
                "_query_process_name_win32",
                side_effect=lambda _k, pid: {2001: "r5apex.exe"}.get(pid, ""),
            ),
        ):
            items = windows.list_capturable_windows(exclude_self=True)

        self.assertEqual([w.hwnd for w in items], [101])
        self.assertEqual(items[0].title, "Apex Legends")
        self.assertEqual(items[0].process_name, "r5apex.exe")
        self.assertEqual(items[0].rect, {"left": 10, "top": 20, "width": 1900, "height": 1040})
        self.assertFalse(items[0].minimized)

    def test_get_window_bounds_reports_ok_minimized_closed_and_invalid(self) -> None:
        fake = _FakeWin32Env(
            [
                {
                    "hwnd": 201,
                    "title": "OK Window",
                    "rect": (0, 0, 1280, 720),
                    "dwm_rect": (8, 0, 1272, 712),
                },
                {
                    "hwnd": 202,
                    "title": "Minimized Window",
                    "minimized": True,
                    "rect": (-32000, -32000, -31840, -31972),
                },
                {
                    "hwnd": 203,
                    "title": "Closed Window",
                    "closed": True,
                },
            ]
        )
        with (
            patch.object(windows.sys, "platform", "win32"),
            patch.object(
                windows,
                "_get_win32_dlls",
                return_value=(fake.user32, fake.dwmapi, fake.kernel32),
            ),
        ):
            ok_res = windows.get_window_bounds(201)
            self.assertEqual(ok_res.status, "ok")
            self.assertEqual(ok_res.rect, {"left": 8, "top": 0, "width": 1264, "height": 712})

            min_res = windows.get_window_bounds(202)
            self.assertEqual(min_res.status, "minimized")
            self.assertIsNone(min_res.rect)

            closed_res = windows.get_window_bounds(203)
            self.assertEqual(closed_res.status, "closed")
            self.assertIsNone(closed_res.rect)

            invalid_res = windows.get_window_bounds(0)
            self.assertEqual(invalid_res.status, "invalid")
            self.assertIsNone(invalid_res.rect)


if __name__ == "__main__":
    unittest.main()
