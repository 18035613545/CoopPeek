# -*- coding: utf-8 -*-
"""Windows 全局热键监听线程：注册结果可观测，退出可靠唤醒释放。"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from typing import Any

from cooppeek.core.logging import get_logger

_MOD_ALT = 0x0001
_MOD_CONTROL = 0x0002
_MOD_NOREPEAT = 0x4000
_WM_HOTKEY = 0x0312
_WM_QUIT = 0x0012

_VK_LEFT = 0x25
_VK_UP = 0x26
_VK_RIGHT = 0x27
_VK_DOWN = 0x28
_VK_P = 0x50
_VK_X = 0x58

#: 热键定义：(id, modifiers, vk, 可读键名, 动作名)
HOTKEY_SPECS: tuple[tuple[int, int, int, str, str], ...] = (
    (1, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_LEFT, "Ctrl+Alt+←", "prev_channel"),
    (2, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_RIGHT, "Ctrl+Alt+→", "next_channel"),
    (3, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_UP, "Ctrl+Alt+↑", "prev_source"),
    (4, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_DOWN, "Ctrl+Alt+↓", "next_source"),
    (5, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_X, "Ctrl+Alt+X", "toggle_click_through"),
    (6, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_P, "Ctrl+Alt+P", "toggle_panel"),
)


class HotkeyManager:
    """在专用 Win32 消息线程中管理全局热键，并将回调投递回 UI 主线程。"""

    def __init__(
        self,
        dispatch: Callable[[str], None],
        on_ready: Callable[[set[str], list[str]], None] | None = None,
    ) -> None:
        self._dispatch = dispatch
        self._on_ready = on_ready
        self._thread: threading.Thread | None = None
        self._tid: int | None = None
        self._stop = threading.Event()
        self.registered: set[str] = set()
        self.failed: list[str] = []

    def start(self) -> None:
        if sys.platform != "win32":
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="viewer-hotkeys", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        tid = self._tid
        if sys.platform == "win32" and tid is not None:
            try:
                import ctypes

                ctypes.windll.user32.PostThreadMessageW(tid, _WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        self._tid = None

    def _run(self) -> None:
        import ctypes
        from ctypes import wintypes

        log = get_logger()
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._tid = int(kernel32.GetCurrentThreadId())

        id_to_action: dict[int, str] = {}
        reg_ids: list[int] = []
        reg_names: set[str] = set()
        failed_names: list[str] = []

        for hk_id, mods, vk, label, action in HOTKEY_SPECS:
            if user32.RegisterHotKey(None, hk_id, mods, vk):
                reg_ids.append(hk_id)
                id_to_action[hk_id] = action
                reg_names.add(label)
            else:
                failed_names.append(label)

        self.registered = reg_names
        self.failed = failed_names
        if failed_names:
            log.warning("部分全局热键注册失败（可能与其他软件冲突）: %s", ", ".join(failed_names))
        if self._on_ready is not None:
            try:
                self._on_ready(set(reg_names), list(failed_names))
            except Exception:
                pass

        msg: Any = wintypes.MSG()
        try:
            while not self._stop.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == _WM_HOTKEY:
                    act = id_to_action.get(int(msg.wParam))
                    if act:
                        try:
                            self._dispatch(act)
                        except Exception:
                            log.debug("热键动作 %s 分发异常", act, exc_info=True)
        finally:
            for hk_id in reg_ids:
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass
