# -*- coding: utf-8 -*-
"""Win32 顶层应用窗口枚举、边界追踪与缩略图采集（零新增第三方依赖）。"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Any, Literal

import cv2
import mss
import numpy as np
from numpy.typing import NDArray

from cooppeek.core.logging import get_logger

FrameBGR = NDArray[np.uint8]
MonitorRect = dict[str, int]
WindowStatus = Literal["ok", "minimized", "closed", "invalid"]

# Win32 常量：仅使用标准 user32 / dwmapi / kernel32 ABI
_GW_OWNER = 4
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_APPWINDOW = 0x00040000
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PW_RENDERFULLCONTENT = 0x00000002
_DIB_RGB_COLORS = 0
_BI_RGB = 0

#: 需要排除的系统壳层窗口类名，避免共享选择器中混入桌面/任务栏占位窗口。
_EXCLUDED_WINDOW_CLASSES = frozenset(
    {
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "NotifyIconOverflowWindow",
        "TaskListThumbnailWnd",
        "Windows.UI.Core.CoreWindow",
    }
)


@dataclass(frozen=True, slots=True)
class WindowInfo:
    """可采集顶层应用窗口的元数据快照。"""

    hwnd: int
    title: str
    process_name: str
    pid: int
    rect: MonitorRect
    minimized: bool = False


@dataclass(frozen=True, slots=True)
class WindowBoundsResult:
    """单次窗口边界追踪结果：区分正常、最小化、已关闭与无效句柄。"""

    status: WindowStatus
    rect: MonitorRect | None = None


def resize_thumbnail(
    bgr: FrameBGR | None,
    *,
    max_w: int = 320,
    max_h: int = 180,
) -> FrameBGR | None:
    """按比例缩放 BGR 图像至缩略图上限内，保证返回连续 uint8 数组。"""
    if bgr is None or bgr.ndim != 3 or bgr.shape[0] <= 0 or bgr.shape[1] <= 0:
        return None
    src_h, src_w = int(bgr.shape[0]), int(bgr.shape[1])
    lim_w = max(2, int(max_w))
    lim_h = max(2, int(max_h))
    scale = min(lim_w / src_w, lim_h / src_h, 1.0)
    dst_w = max(2, int(round(src_w * scale)))
    dst_h = max(2, int(round(src_h * scale)))
    if (dst_w, dst_h) == (src_w, src_h):
        return np.ascontiguousarray(bgr)
    resized = cv2.resize(bgr, (dst_w, dst_h), interpolation=cv2.INTER_AREA)
    return np.ascontiguousarray(resized)


def _query_process_name_win32(kernel32: Any, pid: int) -> str:
    """通过 QueryFullProcessImageNameW 解析进程可执行文件名；失败时返回空串。"""
    if pid <= 0:
        return ""
    import ctypes

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        buf_len = ctypes.c_uint(512)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return os.path.basename(buf.value)
        return ""
    except Exception:
        return ""
    finally:
        try:
            kernel32.CloseHandle(handle)
        except Exception:
            pass


def _is_window_cloaked_win32(dwmapi: Any, hwnd: int) -> bool:
    """检查 UWP / 虚拟桌面窗口是否被 DWM 隐藏（cloaked）。"""
    if dwmapi is None:
        return False
    import ctypes

    try:
        cloaked = ctypes.c_int(0)
        hr = dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(_DWMWA_CLOAKED),
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def _query_window_rect_win32(user32: Any, dwmapi: Any, hwnd: int) -> MonitorRect | None:
    """优先读取 DWM 扩展可见框（去除透明阴影边框），不可用时回退 GetWindowRect。"""
    import ctypes
    import ctypes.wintypes as wt

    rect = wt.RECT()
    got = False
    if dwmapi is not None:
        try:
            hr = dwmapi.DwmGetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(_DWMWA_EXTENDED_FRAME_BOUNDS),
                ctypes.byref(rect),
                ctypes.sizeof(rect),
            )
            got = hr == 0
        except Exception:
            got = False
    if not got:
        try:
            got = bool(user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)))
        except Exception:
            return None
    if not got:
        return None
    width = int(rect.right) - int(rect.left)
    height = int(rect.bottom) - int(rect.top)
    return {
        "left": int(rect.left),
        "top": int(rect.top),
        "width": width,
        "height": height,
    }


def _get_win32_dlls() -> tuple[Any, Any, Any]:
    """懒加载 Win32 DLL 句柄，便于单测注入与非 Windows 平台安全跳过。"""
    import ctypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    dwmapi: Any = None
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    except Exception:
        dwmapi = None
    return user32, dwmapi, kernel32


def list_capturable_windows(
    *,
    exclude_self: bool = True,
    exclude_pids: set[int] | None = None,
) -> list[WindowInfo]:
    """枚举当前可见的顶层应用窗口，过滤隐藏/系统壳层/零尺寸窗口。"""
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32, dwmapi, kernel32 = _get_win32_dlls()
        skip_pids: set[int] = set(exclude_pids) if exclude_pids else set()
        if exclude_self:
            skip_pids.add(os.getpid())

        found: list[WindowInfo] = []
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

        @enum_proc
        def _cb(hwnd_val: Any, _lparam: Any) -> bool:
            hwnd = int(hwnd_val)
            if not hwnd or not user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
                return True
            if user32.IsIconic(ctypes.c_void_p(hwnd)):
                return True
            ex_style = int(user32.GetWindowLongW(ctypes.c_void_p(hwnd), _GWL_EXSTYLE))
            is_app = bool(ex_style & _WS_EX_APPWINDOW)
            if (ex_style & _WS_EX_TOOLWINDOW) and not is_app:
                return True
            if user32.GetWindow(ctypes.c_void_p(hwnd), _GW_OWNER) and not is_app:
                return True
            if _is_window_cloaked_win32(dwmapi, hwnd):
                return True

            title_len = int(user32.GetWindowTextLengthW(ctypes.c_void_p(hwnd)))
            if title_len <= 0:
                return True
            title_buf = ctypes.create_unicode_buffer(title_len + 1)
            user32.GetWindowTextW(ctypes.c_void_p(hwnd), title_buf, title_len + 1)
            title = title_buf.value.strip()
            if not title:
                return True

            cls_buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(ctypes.c_void_p(hwnd), cls_buf, 128)
            if cls_buf.value in _EXCLUDED_WINDOW_CLASSES:
                return True

            pid_val = wt.DWORD(0)
            user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid_val))
            pid = int(pid_val.value)
            if pid in skip_pids:
                return True

            rect = _query_window_rect_win32(user32, dwmapi, hwnd)
            if rect is None or rect["width"] <= 0 or rect["height"] <= 0:
                return True

            proc_name = _query_process_name_win32(kernel32, pid)
            found.append(
                WindowInfo(
                    hwnd=hwnd,
                    title=title,
                    process_name=proc_name,
                    pid=pid,
                    rect=rect,
                    minimized=False,
                )
            )
            return True

        user32.EnumWindows(_cb, 0)
        return found
    except Exception as exc:
        get_logger().debug("枚举应用窗口失败: %s", exc)
        return []


def get_window_bounds(hwnd: int) -> WindowBoundsResult:
    """查询指定 Win32 窗口句柄的当前状态与屏幕矩形。"""
    try:
        handle = int(hwnd)
    except (TypeError, ValueError):
        return WindowBoundsResult("invalid", None)
    if handle <= 0:
        return WindowBoundsResult("invalid", None)
    if sys.platform != "win32":
        return WindowBoundsResult("invalid", None)
    try:
        import ctypes

        user32, dwmapi, _kernel32 = _get_win32_dlls()
        if not user32.IsWindow(ctypes.c_void_p(handle)):
            return WindowBoundsResult("closed", None)
        if user32.IsIconic(ctypes.c_void_p(handle)):
            return WindowBoundsResult("minimized", None)
        if not user32.IsWindowVisible(ctypes.c_void_p(handle)):
            return WindowBoundsResult("minimized", None)
        rect = _query_window_rect_win32(user32, dwmapi, handle)
        if rect is None or rect["width"] <= 0 or rect["height"] <= 0:
            return WindowBoundsResult("minimized", None)
        return WindowBoundsResult("ok", rect)
    except Exception as exc:
        get_logger().debug("查询窗口 %d 边界失败: %s", handle, exc)
        return WindowBoundsResult("invalid", None)


def _grab_print_window_bgr(hwnd: int, width: int, height: int) -> FrameBGR | None:
    """使用 Win32 PrintWindow 抓取单个窗口缩略图（失败时返回 None，由调用方回退 mss）。"""
    if sys.platform != "win32" or hwnd <= 0 or width <= 0 or height <= 0:
        return None
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

        class _BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", ctypes.c_uint32),
                ("biWidth", ctypes.c_int32),
                ("biHeight", ctypes.c_int32),
                ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16),
                ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32),
                ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32),
                ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32),
            ]

        hwnd_dc = user32.GetWindowDC(ctypes.c_void_p(hwnd))
        if not hwnd_dc:
            return None
        mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
        bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
        old_obj = gdi32.SelectObject(mem_dc, bmp) if (mem_dc and bmp) else None
        try:
            if not mem_dc or not bmp:
                return None
            ok = bool(
                user32.PrintWindow(
                    ctypes.c_void_p(hwnd),
                    ctypes.c_void_p(mem_dc),
                    _PW_RENDERFULLCONTENT,
                )
            )
            if not ok:
                ok = bool(user32.PrintWindow(ctypes.c_void_p(hwnd), ctypes.c_void_p(mem_dc), 0))
            if not ok:
                return None

            bmi = _BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.biWidth = width
            bmi.biHeight = -height  # 自顶向下 DIB
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = _BI_RGB
            buf = (ctypes.c_ubyte * (width * height * 4))()
            lines = gdi32.GetDIBits(
                mem_dc,
                bmp,
                0,
                height,
                buf,
                ctypes.byref(bmi),
                _DIB_RGB_COLORS,
            )
            if lines <= 0:
                return None
            bgra = np.frombuffer(memoryview(buf).cast("B"), dtype=np.uint8).reshape(
                (height, width, 4)
            )
            return cv2.cvtColor(bgra, cv2.COLOR_BGRA2BGR)  # type: ignore[return-value]
        finally:
            if mem_dc and old_obj:
                gdi32.SelectObject(mem_dc, old_obj)
            if bmp:
                gdi32.DeleteObject(bmp)
            if mem_dc:
                gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(ctypes.c_void_p(hwnd), hwnd_dc)
    except Exception:
        return None


def capture_monitor_thumbnail(
    rect: MonitorRect,
    *,
    max_w: int = 320,
    max_h: int = 180,
) -> FrameBGR | None:
    """抓取指定显示器区域的缩略图预览（失败时静默返回 None）。"""
    try:
        w = int(rect.get("width", 0))
        h = int(rect.get("height", 0))
        if w <= 0 or h <= 0:
            return None
        mon: MonitorRect = {
            "left": int(rect.get("left", 0)),
            "top": int(rect.get("top", 0)),
            "width": w,
            "height": h,
        }
        with mss.mss() as sct:
            raw = np.asarray(sct.grab(mon))
        bgr: FrameBGR = np.asarray(cv2.cvtColor(raw, cv2.COLOR_BGRA2BGR), dtype=np.uint8)
        return resize_thumbnail(bgr, max_w=max_w, max_h=max_h)
    except Exception:
        return None


def capture_window_thumbnail(
    hwnd: int,
    rect: MonitorRect | None = None,
    *,
    max_w: int = 320,
    max_h: int = 180,
) -> FrameBGR | None:
    """抓取单个应用窗口的预览缩略图：优先 PrintWindow，失败时回退桌面区域裁剪。"""
    target_rect = rect
    if target_rect is None:
        bounds = get_window_bounds(hwnd)
        if bounds.status == "ok":
            target_rect = bounds.rect
    if target_rect is None:
        return None
    w = int(target_rect.get("width", 0))
    h = int(target_rect.get("height", 0))
    if w <= 0 or h <= 0:
        return None
    bgr = _grab_print_window_bgr(hwnd, w, h)
    if bgr is not None:
        return resize_thumbnail(bgr, max_w=max_w, max_h=max_h)
    return capture_monitor_thumbnail(target_rect, max_w=max_w, max_h=max_h)
