# -*- coding: utf-8 -*-
"""Windows DPI 感知交接：在创建 QApplication 前尽量提升至 PerMonitorV2 并复查真实上下文。"""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable

from cooppeek.core.logging import get_logger
from cooppeek.core.win32 import enable_dpi_awareness

_CTX_PER_MONITOR_V2 = -4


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
        "界面文字可能发虚或命令行采集坐标口径不一致；常见于宿主终端预先锁定 DPI 等级。"
        % level
    )
    if warn_log is not None:
        try:
            warn_log(msg)
        except Exception:
            pass
    else:
        get_logger().debug("%s", msg)
    return False
