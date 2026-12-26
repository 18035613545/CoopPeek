# -*- coding: utf-8 -*-
"""Windows DPI 感知交接：在创建 QApplication 前尽量提升至 PerMonitorV2 并复查真实上下文。"""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable

from cooppeek.core.logging import get_logger
from cooppeek.core.win32 import enable_dpi_awareness
from cooppeek.ui import tokens as T

_CTX_PER_MONITOR_V2 = -4
_TEXT_SCALE_REG_PATH = r"Software\Microsoft\Accessibility"
_TEXT_SCALE_REG_VALUE = "TextScaleFactor"


def read_os_text_scale_factor() -> float:
    """读取 Windows「文本大小」缩放倍率（HKCU\\Software\\Microsoft\\Accessibility\\TextScaleFactor）。

    非 Windows 平台、注册表键缺失或值非法时返回 1.0；结果夹紧在 [1.0, 2.0]。
    """
    if sys.platform != "win32":
        return T.TEXT_SCALE_MIN
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _TEXT_SCALE_REG_PATH) as key:
            raw, _reg_type = winreg.QueryValueEx(key, _TEXT_SCALE_REG_VALUE)
        pct = float(raw)
        if pct <= 0.0:
            return T.TEXT_SCALE_MIN
        scale = pct / 100.0
        return max(T.TEXT_SCALE_MIN, min(T.TEXT_SCALE_MAX, scale))
    except FileNotFoundError:
        return T.TEXT_SCALE_MIN
    except Exception:
        get_logger().debug("读取系统文本缩放倍率失败，回退 1.0", exc_info=True)
        return T.TEXT_SCALE_MIN


def process_dpi_awareness() -> str | None:
    """读取进程级 DPI 感知名；非 Windows 或读取失败返回 None。"""
    if sys.platform != "win32":
        return None
    try:
        value = ctypes.c_int()
        hr = ctypes.windll.shcore.GetProcessDpiAwareness(None, ctypes.byref(value))
        if hr != 0:
            return None
        # ctypes.c_int 不可哈希，必须取 int(value.value) 查表。
        return {0: "UNAWARE", 1: "SYSTEM_AWARE", 2: "PER_MONITOR"}.get(
            int(value.value), str(value.value)
        )
    except Exception:
        get_logger().debug("读取进程 DPI 感知等级失败", exc_info=True)
        return None


def declared_per_monitor_v2() -> bool:
    """复查当前线程 DPI 感知上下文是否已为 PerMonitorV2。"""
    if sys.platform != "win32":
        return False
    try:
        u = ctypes.windll.user32
        ctx = u.GetThreadDpiAwarenessContext()
        return bool(u.AreDpiAwarenessContextsEqual(ctx, ctypes.c_void_p(_CTX_PER_MONITOR_V2)))
    except Exception:
        get_logger().debug("读取 DPI 上下文失败", exc_info=True)
        return False


def hand_over_to_qt(warn_log: Callable[[str], None] | None = None) -> bool:
    """在创建 QApplication 之前尽量提升至 PerMonitorV2；以真实上下文复查为准。"""
    if declared_per_monitor_v2():
        return True
    try:
        declared = bool(enable_dpi_awareness())
    except Exception:
        get_logger().debug("DPI 声明抛异常", exc_info=True)
        declared = False
    if declared and declared_per_monitor_v2():
        return True
    level = process_dpi_awareness() or "未知"
    msg = (
        "DPI 感知未能抬到 PerMonitorV2（当前进程级=%s）。若系统缩放≠100%%，"
        "界面文字可能发虚或命令行采集坐标口径不一致；常见于宿主终端预先锁定 DPI 等级。" % level
    )
    if warn_log is not None:
        try:
            warn_log(msg)
        except Exception:
            pass
    else:
        get_logger().debug("%s", msg)
    return False
