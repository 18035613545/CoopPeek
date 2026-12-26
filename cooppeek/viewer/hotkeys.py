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
_MOD_SHIFT = 0x0004
_MOD_WIN = 0x0008
_MOD_NOREPEAT = 0x4000
_WM_HOTKEY = 0x0312
_WM_QUIT = 0x0012

_VK_LEFT = 0x25
_VK_UP = 0x26
_VK_RIGHT = 0x27
_VK_DOWN = 0x28
_VK_F = 0x46
_VK_O = 0x4F
_VK_P = 0x50
_VK_S = 0x53
_VK_X = 0x58

#: 热键定义：(id, modifiers, vk, 可读键名, 动作名)
HOTKEY_SPECS: tuple[tuple[int, int, int, str, str], ...] = (
    (1, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_LEFT, "Ctrl+Alt+←", "prev_channel"),
    (2, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_RIGHT, "Ctrl+Alt+→", "next_channel"),
    (3, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_UP, "Ctrl+Alt+↑", "prev_source"),
    (4, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_DOWN, "Ctrl+Alt+↓", "next_source"),
    (5, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_X, "Ctrl+Alt+X", "toggle_click_through"),
    (6, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_P, "Ctrl+Alt+P", "toggle_panel"),
    (7, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_O, "Ctrl+Alt+O", "toggle_overlay"),
    (
        8,
        _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT,
        _VK_F,
        "Ctrl+Alt+F",
        "toggle_stage_fullscreen",
    ),
    (9, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_S, "Ctrl+Alt+S", "toggle_share"),
)

#: 动作名 -> 界面可读标签
HOTKEY_ACTION_LABELS: dict[str, str] = {
    "prev_channel": "上一频道",
    "next_channel": "下一频道",
    "prev_source": "上一画面源",
    "next_source": "下一画面源",
    "toggle_click_through": "切换鼠标穿透",
    "toggle_panel": "显隐控制面板",
    "toggle_overlay": "显隐悬浮窗",
    "toggle_stage_fullscreen": "独立舞台全屏",
    "toggle_share": "启停屏幕共享",
}

#: 动作名 -> 默认快捷键字符串
DEFAULT_HOTKEY_BINDINGS: dict[str, str] = {
    action: label for _hk_id, _mods, _vk, label, action in HOTKEY_SPECS
}

_MOD_ALIASES: dict[str, tuple[int, str]] = {
    "ctrl": (_MOD_CONTROL, "Ctrl"),
    "control": (_MOD_CONTROL, "Ctrl"),
    "alt": (_MOD_ALT, "Alt"),
    "shift": (_MOD_SHIFT, "Shift"),
    "win": (_MOD_WIN, "Win"),
    "meta": (_MOD_WIN, "Win"),
    "super": (_MOD_WIN, "Win"),
}

_MOD_CANONICAL_ORDER: tuple[tuple[int, str], ...] = (
    (_MOD_CONTROL, "Ctrl"),
    (_MOD_ALT, "Alt"),
    (_MOD_SHIFT, "Shift"),
    (_MOD_WIN, "Win"),
)

_KEY_ALIASES: dict[str, tuple[int, str]] = {
    "left": (_VK_LEFT, "←"),
    "←": (_VK_LEFT, "←"),
    "up": (_VK_UP, "↑"),
    "↑": (_VK_UP, "↑"),
    "right": (_VK_RIGHT, "→"),
    "→": (_VK_RIGHT, "→"),
    "down": (_VK_DOWN, "↓"),
    "↓": (_VK_DOWN, "↓"),
    "home": (0x24, "Home"),
    "end": (0x23, "End"),
    "pgup": (0x21, "PgUp"),
    "pageup": (0x21, "PgUp"),
    "pgdn": (0x22, "PgDn"),
    "pagedown": (0x22, "PgDn"),
    "ins": (0x2D, "Ins"),
    "insert": (0x2D, "Ins"),
    "del": (0x2E, "Del"),
    "delete": (0x2E, "Del"),
    "space": (0x20, "Space"),
    "tab": (0x09, "Tab"),
    "esc": (0x1B, "Esc"),
    "escape": (0x1B, "Esc"),
    "`": (0xC0, "`"),
    "~": (0xC0, "`"),
    "-": (0xBD, "-"),
    "=": (0xBB, "="),
    "[": (0xDB, "["),
    "]": (0xDD, "]"),
}


def parse_hotkey_string(text: str) -> tuple[int, int, str]:
    """将快捷键字符串解析为 (win32_modifiers, vk, 规范可读标签)。

    至少需要一个修饰键（Ctrl/Alt/Shift/Win）和一个主键；格式无效时抛出 ValueError。
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("快捷键不能为空")

    parts = [part.strip() for part in raw.split("+") if part.strip()]
    if len(parts) < 2:
        raise ValueError("快捷键需包含修饰键与主键，如 Ctrl+Alt+X")

    mods = 0
    vk: int | None = None
    key_label = ""
    for token in parts:
        low = token.lower()
        mod_entry = _MOD_ALIASES.get(low)
        if mod_entry is not None:
            mods |= mod_entry[0]
            continue
        if vk is not None:
            raise ValueError("快捷键只能包含一个主键：%s" % raw)
        if low in _KEY_ALIASES:
            vk, key_label = _KEY_ALIASES[low]
        elif len(token) == 1 and "a" <= low <= "z":
            ch = low.upper()
            vk, key_label = ord(ch), ch
        elif len(token) == 1 and "0" <= token <= "9":
            vk, key_label = ord(token), token
        elif low.startswith("f") and low[1:].isdigit():
            num = int(low[1:])
            if 1 <= num <= 12:
                vk, key_label = 0x70 + (num - 1), "F%d" % num
            else:
                raise ValueError("不支持的功能键：%s" % token)
        else:
            raise ValueError("不支持的按键：%s" % token)

    if mods == 0:
        raise ValueError("快捷键必须包含至少一个修饰键（Ctrl/Alt/Shift/Win）")
    if vk is None:
        raise ValueError("快捷键缺少主键：%s" % raw)

    mod_names = [name for bit, name in _MOD_CANONICAL_ORDER if mods & bit]
    canonical = "+".join([*mod_names, key_label])
    return mods | _MOD_NOREPEAT, vk, canonical


def resolve_hotkey_specs(
    bindings: dict[str, str] | None = None,
) -> tuple[tuple[int, int, int, str, str], ...]:
    """结合用户自定义热键映射生成最终注册规格；显式空串跳过注册，非法或重复项自动回退默认规格。"""
    if not bindings:
        return HOTKEY_SPECS

    log = get_logger()
    resolved: list[tuple[int, int, int, str, str]] = []
    used_combos: set[tuple[int, int]] = set()
    for hk_id, default_mods, default_vk, default_label, action in HOTKEY_SPECS:
        has_custom = action in bindings
        custom_raw = bindings.get(action) if has_custom else None
        if has_custom and isinstance(custom_raw, str) and not custom_raw.strip():
            # 显式空字符串表示用户清除该热键：跳过注册且不占用按键组合
            continue
        mods, vk, label = default_mods, default_vk, default_label
        if isinstance(custom_raw, str) and custom_raw.strip():
            try:
                p_mods, p_vk, p_label = parse_hotkey_string(custom_raw)
                if (p_mods, p_vk) in used_combos:
                    log.warning("自定义热键 %s (%s) 与其他动作冲突，回退默认", action, p_label)
                else:
                    mods, vk, label = p_mods, p_vk, p_label
            except ValueError as exc:
                log.warning("自定义热键 %s 无效（%s），回退默认", action, exc)
        if (mods, vk) in used_combos:
            mods, vk, label = default_mods, default_vk, default_label
        used_combos.add((mods, vk))
        resolved.append((hk_id, mods, vk, label, action))
    return tuple(resolved)


class HotkeyManager:
    """在专用 Win32 消息线程中管理全局热键，并将回调投递回 UI 主线程。"""

    def __init__(
        self,
        dispatch: Callable[[str], None],
        on_ready: Callable[[set[str], list[str]], None] | None = None,
        bindings: dict[str, str] | None = None,
    ) -> None:
        self._dispatch = dispatch
        self._on_ready = on_ready
        self._bindings: dict[str, str] = dict(bindings or {})
        self._specs: tuple[tuple[int, int, int, str, str], ...] = resolve_hotkey_specs(
            self._bindings
        )
        self._thread: threading.Thread | None = None
        self._tid: int | None = None
        self._stop = threading.Event()

    @property
    def specs(self) -> tuple[tuple[int, int, int, str, str], ...]:
        return self._specs

    def start(self) -> None:
        if sys.platform != "win32":
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        specs = self._specs
        self._thread = threading.Thread(
            target=self._run,
            args=(specs,),
            name="viewer-hotkeys",
            daemon=True,
        )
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

    def reload(self, bindings: dict[str, str] | None = None) -> None:
        """更新热键映射并在 Windows 上重启监听线程，通过 on_ready 汇报注册冲突。"""
        if sys.platform == "win32":
            self.stop()
        self._bindings = dict(bindings or {})
        self._specs = resolve_hotkey_specs(self._bindings)
        if sys.platform != "win32":
            return
        self.start()

    def _run(self, specs: tuple[tuple[int, int, int, str, str], ...]) -> None:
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

        for hk_id, mods, vk, label, action in specs:
            if user32.RegisterHotKey(None, hk_id, mods, vk):
                reg_ids.append(hk_id)
                id_to_action[hk_id] = action
                reg_names.add(label)
            else:
                failed_names.append(label)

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
